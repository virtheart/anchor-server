import base64
import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import status

from app.api import app_oauth
from app.core.db import get_session
from app.main import app
from app.models.app_user import AppUser, AppUserIdentity
from app.services import alipay_oauth
from app.services.alipay_oauth import (
    AlipayIdentity,
    AlipayOAuthRejected,
    build_auth_info,
    fetch_identity,
)
from app.services.alipay_settings import AlipayOAuthSettings
from app.services.douyin_settings import DouyinOAuthSettings
from app.services.oauth_settings import XiaomiOAuthSettings
from app.services.oauth_tickets import OAuthTicketInvalid, PendingOAuthAccount
from app.services.wechat_settings import WeChatOAuthSettings

PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = PRIVATE_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode("ascii")
PUBLIC_PEM = (
    PRIVATE_KEY.public_key()
    .public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    .decode("ascii")
)

CONFIGURED = AlipayOAuthSettings(
    enabled=True,
    sandbox=False,
    app_id="2021000000000000",
    pid="2088000000000000",
    alipay_public_key=PUBLIC_PEM,
    app_private_key=PRIVATE_PEM,
)


def sign_text(text: str) -> str:
    signature = PRIVATE_KEY.sign(text.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def make_identity(**overrides: Any) -> AlipayIdentity:
    values: dict[str, Any] = {
        "provider_user_id": "open-1",
        "open_id": "open-1",
        "user_id": "2088000000000001",
        "claims": {"open_id": "open-1", "user_id": "2088000000000001"},
    }
    values.update(overrides)
    return AlipayIdentity(**values)


def make_response(
    node: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    *,
    node_key: str = "alipay_system_oauth_token_response",
):
    if error is not None:
        raw = json.dumps({"error_response": error}, ensure_ascii=False)
        return FakeResponse(200, raw, json.loads(raw))
    assert node is not None
    node_text = json.dumps(node, separators=(",", ":"), ensure_ascii=False)
    raw = (
        f'{{"{node_key}":'
        + node_text
        + ',"sign":"'
        + sign_text(node_text)
        + '"}'
    )
    return FakeResponse(200, raw, json.loads(raw))


class FakeResponse:
    def __init__(self, status_code: int, text: str, body: Any = None) -> None:
        self.status_code = status_code
        self.text = text
        self._body = body

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeAsyncClient:
    requests: list[dict[str, Any]] = []
    response: FakeResponse | None = None
    responses: list[FakeResponse] = []
    error: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def post(self, url: str, data: Any = None, headers: Any = None) -> FakeResponse:
        type(self).requests.append({"url": url, "data": data, "headers": headers})
        if type(self).error is not None:
            raise type(self).error
        if type(self).responses:
            return type(self).responses.pop(0)
        assert type(self).response is not None
        return type(self).response


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeAsyncClient]:
    FakeAsyncClient.requests = []
    FakeAsyncClient.response = None
    FakeAsyncClient.responses = []
    FakeAsyncClient.error = None
    monkeypatch.setattr(alipay_oauth.httpx, "AsyncClient", FakeAsyncClient)
    return FakeAsyncClient


def test_build_auth_info_signs_all_parameters():
    auth_info = build_auth_info(CONFIGURED, target_id="target-1")
    parsed = parse_qs(auth_info)

    assert parsed["apiname"] == ["com.alipay.account.auth"]
    assert parsed["app_id"] == [CONFIGURED.app_id]
    assert parsed["pid"] == [CONFIGURED.pid]
    assert parsed["method"] == ["alipay.open.auth.sdk.code.get"]
    assert parsed["product_id"] == ["APP_FAST_LOGIN"]
    assert parsed["target_id"] == ["target-1"]
    assert parsed["sign_type"] == ["RSA2"]

    content = auth_info.split("&sign=")[0]
    signature = base64.b64decode(parsed["sign"][0])
    PRIVATE_KEY.public_key().verify(
        signature, content.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256()
    )


def test_build_auth_info_generates_target_id():
    parsed = parse_qs(build_auth_info(CONFIGURED))
    assert len(parsed["target_id"][0]) == 32


async def test_fetch_identity_exchanges_code(fake_client: type[FakeAsyncClient]):
    node = {
        "access_token": "token-1",
        "user_id": "2088000000000001",
        "open_id": "open-1",
        "expires_in": 3600,
        "refresh_token": "refresh-1",
    }
    fake_client.response = make_response(node)

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    assert fake_client.requests[0]["url"] == alipay_oauth.ALIPAY_GATEWAY
    data = fake_client.requests[0]["data"]
    assert data["method"] == "alipay.system.oauth.token"
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == "auth-code-123456"
    assert "sign" in data
    assert identity.provider_user_id == "open-1"
    assert identity.open_id == "open-1"
    assert identity.user_id == "2088000000000001"
    assert "access_token" not in identity.claims


async def test_fetch_identity_reads_userinfo_profile(fake_client: type[FakeAsyncClient]):
    token_node = {
        "access_token": "token-1",
        "user_id": "2088000000000001",
        "open_id": "open-1",
    }
    profile_node = {
        "code": "10000",
        "nick_name": "支付宝小二",
        "avatar": "https://tfsimg.alipay.com/avatar.png",
    }
    fake_client.responses = [
        make_response(token_node),
        make_response(profile_node, node_key="alipay_user_info_share_response"),
    ]

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    assert len(fake_client.requests) == 2
    userinfo_request = fake_client.requests[1]["data"]
    assert userinfo_request["method"] == "alipay.user.info.share"
    assert userinfo_request["auth_token"] == "token-1"
    assert "sign" in userinfo_request
    assert identity.claims["profile"]["nick_name"] == "支付宝小二"
    assert identity.claims["profile"]["avatar"] == "https://tfsimg.alipay.com/avatar.png"


async def test_fetch_identity_userinfo_failure_does_not_block_login(
    fake_client: type[FakeAsyncClient],
):
    fake_client.responses = [
        make_response({"access_token": "token-1", "open_id": "open-1"}),
        make_response(error={"code": "40002", "sub_code": "isv.permission-denied"}),
    ]

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    assert identity.provider_user_id == "open-1"
    assert "profile" not in identity.claims


async def test_fetch_identity_uses_sandbox_gateway(fake_client: type[FakeAsyncClient]):
    fake_client.response = make_response(
        {"access_token": "token-1", "user_id": "2088000000000001", "open_id": "open-1"}
    )

    await fetch_identity(
        CONFIGURED.model_copy(update={"sandbox": True}), code="auth-code-123456"
    )

    assert fake_client.requests[0]["url"] == alipay_oauth.ALIPAY_SANDBOX_GATEWAY


async def test_fetch_identity_falls_back_to_user_id(fake_client: type[FakeAsyncClient]):
    fake_client.response = make_response(
        {"access_token": "token-1", "user_id": "2088000000000001"}
    )

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    assert identity.provider_user_id == "2088000000000001"
    assert identity.open_id is None


async def test_fetch_identity_maps_error_response(fake_client: type[FakeAsyncClient]):
    fake_client.response = make_response(
        error={"code": "40002", "msg": "Invalid Arguments", "sub_code": "isv.code-invalid"}
    )

    with pytest.raises(AlipayOAuthRejected, match="授权码无效"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_rejects_bad_signature(fake_client: type[FakeAsyncClient]):
    node = {"access_token": "token-1", "user_id": "2088000000000001"}
    node_text = json.dumps(node, separators=(",", ":"))
    raw = (
        '{"alipay_system_oauth_token_response":'
        + node_text
        + ',"sign":"'
        + sign_text(node_text + " ")
        + '"}'
    )
    fake_client.response = FakeResponse(200, raw, json.loads(raw))

    with pytest.raises(AlipayOAuthRejected, match="签名校验失败"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_requires_user_identifier(fake_client: type[FakeAsyncClient]):
    fake_client.response = make_response({"access_token": "token-1"})

    with pytest.raises(alipay_oauth.AlipayOAuthUnavailable, match="用户标识"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_handles_transport_errors(fake_client: type[FakeAsyncClient]):
    fake_client.error = httpx.ConnectError("boom")

    with pytest.raises(alipay_oauth.AlipayOAuthUnavailable):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


class StubResult:
    def __init__(self, row: Any = None) -> None:
        self._row = row

    def first(self) -> Any:
        return self._row

    def scalar_one_or_none(self) -> Any:
        return self._row


class StubSession:
    def __init__(self, results: list[StubResult]) -> None:
        self._results = list(results)
        self.added: list[Any] = []

    async def execute(self, statement: Any) -> StubResult:
        return self._results.pop(0)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, AppUser) and obj.id is None:
                obj.id = uuid4()


async def test_find_identity_scopes_by_provider():
    user = AppUser(id=uuid4(), display_name="Anchor 用户")
    stored = AppUserIdentity(
        app_user_id=user.id, provider="alipay", provider_user_id="open-1"
    )
    db = StubSession([StubResult((stored, user))])

    row = await app_oauth._find_identity(db, "alipay", "open-1")

    assert row == (stored, user)


async def test_find_identity_returns_none_when_unbound():
    db = StubSession([StubResult(None)])

    row = await app_oauth._find_identity(db, "alipay", "open-1")

    assert row is None
    assert db.added == []


class FakeIssuedSession:
    access_token = "access-token"
    expires_in = 1800
    refresh_token = "refresh-token"
    refresh_expires_in = 2592000


def make_user(status: str = "active") -> AppUser:
    return AppUser(
        id=uuid4(),
        display_name="Anchor 用户",
        status=status,
        created_at=datetime.now(UTC),
    )


class StubDb:
    def __init__(self, results: list[StubResult] | None = None) -> None:
        self._results = list(results or [])
        self.added: list[Any] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement: Any) -> StubResult:
        return self._results.pop(0)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, AppUser):
                if obj.id is None:
                    obj.id = uuid4()
                if obj.status is None:
                    obj.status = "active"
                if obj.created_at is None:
                    obj.created_at = datetime.now(UTC)

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


def make_ticket() -> PendingOAuthAccount:
    return PendingOAuthAccount(
        provider="alipay",
        provider_user_id="open-1",
        open_id="open-1",
        user_id="2088000000000001",
        claims={"open_id": "open-1"},
    )


@pytest.fixture
async def api_client(monkeypatch: pytest.MonkeyPatch):
    async def fake_issue_session(*args: Any, **kwargs: Any) -> FakeIssuedSession:
        return FakeIssuedSession()

    monkeypatch.setattr(app_oauth, "issue_app_session", fake_issue_session)
    app.dependency_overrides[get_session] = lambda: StubDb()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()


async def test_auth_info_requires_configuration(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def unconfigured(session: Any) -> AlipayOAuthSettings:
        return AlipayOAuthSettings()

    monkeypatch.setattr(app_oauth, "get_alipay_settings", unconfigured)

    response = await api_client.post("/api/auth/oauth/alipay/auth-info")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "尚未启用" in response.json()["detail"]


async def test_auth_info_returns_signed_payload(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED

    monkeypatch.setattr(app_oauth, "get_alipay_settings", configured)

    response = await api_client.post("/api/auth/oauth/alipay/auth-info")

    assert response.status_code == status.HTTP_200_OK
    auth_info = response.json()["auth_info"]
    assert "sign=" in auth_info
    assert f"app_id={CONFIGURED.app_id}" in auth_info


async def test_auth_info_rejects_invalid_private_key(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED.model_copy(update={"app_private_key": "not-a-key"})

    monkeypatch.setattr(app_oauth, "get_alipay_settings", configured)

    response = await api_client.post("/api/auth/oauth/alipay/auth-info")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "私钥" in response.json()["detail"]


def configure_alipay(monkeypatch: pytest.MonkeyPatch) -> None:
    async def configured(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED

    monkeypatch.setattr(app_oauth, "get_alipay_settings", configured)


def stub_ticket(
    monkeypatch: pytest.MonkeyPatch, account: PendingOAuthAccount | None = None
) -> None:
    pending = account or make_ticket()

    async def read(ticket: str) -> PendingOAuthAccount:
        assert ticket == TICKET
        return pending

    async def consume(ticket: str) -> None:
        assert ticket == TICKET

    monkeypatch.setattr(app_oauth, "read_ticket", read)
    monkeypatch.setattr(app_oauth, "consume_ticket", consume)


def use_db(db: StubDb) -> None:
    app.dependency_overrides[get_session] = lambda: db


def stub_otp_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify(*args: Any, **kwargs: Any) -> None:
        assert kwargs["channel"] == "email"
        assert kwargs["target"] == "e2e.anchor@virtheart.com"
        assert kwargs["code"] == "123456"

    monkeypatch.setattr(app_oauth, "verify_code", verify)


TICKET = "t" * 40


async def test_alipay_login_issues_tokens_for_known_identity(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    stored = AppUserIdentity(
        app_user_id=user.id, provider="alipay", provider_user_id="open-1"
    )

    async def fetch(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
        assert config is CONFIGURED
        assert code == "auth-code-123456"
        return make_identity()

    configure_alipay(monkeypatch)
    monkeypatch.setattr(app_oauth, "fetch_identity", fetch)
    use_db(StubDb([StubResult((stored, user))]))

    response = await api_client.post(
        "/api/auth/oauth/alipay/login",
        json={"auth_code": "auth-code-123456", "device_name": "Xiaomi"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["status"] == "ok"
    assert body["ticket"] is None
    assert body["tokens"]["access_token"] == "access-token"
    assert body["tokens"]["refresh_token"] == "refresh-token"
    assert body["tokens"]["is_new_user"] is False
    assert body["tokens"]["user"]["phone"] is None
    assert stored.last_login_at is not None


async def test_alipay_login_requires_account_when_identity_unbound(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def fetch(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
        return make_identity()

    async def issue(account: PendingOAuthAccount) -> str:
        assert account.provider == "alipay"
        assert account.provider_user_id == "open-1"
        return TICKET

    configure_alipay(monkeypatch)
    monkeypatch.setattr(app_oauth, "fetch_identity", fetch)
    monkeypatch.setattr(app_oauth, "issue_ticket", issue)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/alipay/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"status": "account_required", "tokens": None, "ticket": TICKET}
    assert db.added == []
    assert db.committed is False


async def test_alipay_login_rejects_disabled_user(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user(status="disabled")
    stored = AppUserIdentity(
        app_user_id=user.id, provider="alipay", provider_user_id="open-1"
    )

    async def fetch(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
        return make_identity()

    configure_alipay(monkeypatch)
    monkeypatch.setattr(app_oauth, "fetch_identity", fetch)
    use_db(StubDb([StubResult((stored, user))]))

    response = await api_client.post(
        "/api/auth/oauth/alipay/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN


async def test_alipay_register_creates_user_and_identity(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    account = make_ticket()
    account.claims["profile"] = {"nick_name": "支付宝小二"}
    stub_ticket(monkeypatch, account)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/alipay/register",
        json={"ticket": TICKET},
        headers={"x-real-ip": "203.0.113.9"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["access_token"] == "access-token"
    assert body["is_new_user"] is True
    users = [obj for obj in db.added if isinstance(obj, AppUser)]
    identities = [obj for obj in db.added if isinstance(obj, AppUserIdentity)]
    assert len(users) == 1
    assert users[0].display_name == "支付宝小二"
    assert users[0].registration_ip == "203.0.113.9"
    assert len(identities) == 1
    identity = identities[0]
    assert identity.provider == "alipay"
    assert identity.provider_user_id == "open-1"
    assert identity.app_user_id == users[0].id
    assert db.committed is True


async def test_alipay_register_reuses_identity_when_already_bound(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    stored = AppUserIdentity(
        app_user_id=user.id, provider="alipay", provider_user_id="open-1"
    )
    stub_ticket(monkeypatch)
    db = StubDb([StubResult((stored, user))])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/alipay/register", json={"ticket": TICKET}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["is_new_user"] is False
    assert [obj for obj in db.added if isinstance(obj, AppUser)] == []


async def test_alipay_register_rejects_invalid_ticket(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def read(ticket: str) -> PendingOAuthAccount:
        raise OAuthTicketInvalid("登录信息已失效，请重新使用支付宝登录")

    monkeypatch.setattr(app_oauth, "read_ticket", read)

    response = await api_client.post(
        "/api/auth/oauth/alipay/register", json={"ticket": TICKET}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "已失效" in response.json()["detail"]


async def test_alipay_bind_attaches_identity_to_existing_account(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    stub_ticket(monkeypatch)
    stub_otp_verified(monkeypatch)
    db = StubDb([StubResult(user), StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/alipay/bind",
        json={
            "ticket": TICKET,
            "channel": "email",
            "target": "e2e.anchor@virtheart.com",
            "code": "123456",
        },
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["is_new_user"] is False
    identities = [obj for obj in db.added if isinstance(obj, AppUserIdentity)]
    assert len(identities) == 1
    assert identities[0].app_user_id == user.id
    assert identities[0].provider == "alipay"
    assert db.committed is True


async def test_alipay_bind_rejects_unknown_account(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    stub_ticket(monkeypatch)
    stub_otp_verified(monkeypatch)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/alipay/bind",
        json={
            "ticket": TICKET,
            "channel": "email",
            "target": "e2e.anchor@virtheart.com",
            "code": "123456",
        },
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "未找到该账号" in response.json()["detail"]


async def test_alipay_bind_rejects_identity_owned_by_other_user(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    other = make_user()
    owner = AppUserIdentity(
        app_user_id=other.id, provider="alipay", provider_user_id="open-1"
    )
    stub_ticket(monkeypatch)
    stub_otp_verified(monkeypatch)
    db = StubDb([StubResult(user), StubResult((owner, other))])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/alipay/bind",
        json={
            "ticket": TICKET,
            "channel": "email",
            "target": "e2e.anchor@virtheart.com",
            "code": "123456",
        },
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "其他 Anchor 账号" in response.json()["detail"]


async def test_alipay_login_maps_rejected_to_400(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED

    async def fetch(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
        raise AlipayOAuthRejected("支付宝授权码无效，请重新登录")

    monkeypatch.setattr(app_oauth, "get_alipay_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/alipay/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "授权码无效" in response.json()["detail"]


async def test_providers_reports_configured_channels(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def alipay(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED

    async def xiaomi(session: Any) -> XiaomiOAuthSettings:
        return XiaomiOAuthSettings()

    async def douyin(session: Any) -> DouyinOAuthSettings:
        return DouyinOAuthSettings()

    async def wechat(session: Any) -> WeChatOAuthSettings:
        return WeChatOAuthSettings()

    monkeypatch.setattr(app_oauth, "get_alipay_settings", alipay)
    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", xiaomi)
    monkeypatch.setattr(app_oauth, "get_douyin_settings", douyin)
    monkeypatch.setattr(app_oauth, "get_wechat_settings", wechat)

    response = await api_client.get("/api/auth/oauth/providers")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "xiaomi": False,
        "alipay": True,
        "douyin": False,
        "wechat": False,
    }


def test_admin_settings_routes_registered():
    paths = app.openapi()["paths"]

    assert set(paths["/api/admin/settings/alipay"]) >= {"get", "put"}
