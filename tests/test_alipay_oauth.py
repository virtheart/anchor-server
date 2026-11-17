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
from app.services.oauth_settings import XiaomiOAuthSettings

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


def make_response(node: dict[str, Any] | None = None, error: dict[str, Any] | None = None):
    if error is not None:
        raw = json.dumps({"error_response": error}, ensure_ascii=False)
        return FakeResponse(200, raw, json.loads(raw))
    assert node is not None
    node_text = json.dumps(node, separators=(",", ":"), ensure_ascii=False)
    raw = (
        '{"alipay_system_oauth_token_response":'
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
    last_request: dict[str, Any] = {}
    response: FakeResponse | None = None
    error: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def post(self, url: str, data: Any = None, headers: Any = None) -> FakeResponse:
        type(self).last_request = {"url": url, "data": data, "headers": headers}
        if type(self).error is not None:
            raise type(self).error
        assert type(self).response is not None
        return type(self).response


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeAsyncClient]:
    FakeAsyncClient.last_request = {}
    FakeAsyncClient.response = None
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

    assert fake_client.last_request["url"] == alipay_oauth.ALIPAY_GATEWAY
    data = fake_client.last_request["data"]
    assert data["method"] == "alipay.system.oauth.token"
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == "auth-code-123456"
    assert "sign" in data
    assert identity.provider_user_id == "open-1"
    assert identity.open_id == "open-1"
    assert identity.user_id == "2088000000000001"
    assert "access_token" not in identity.claims


async def test_fetch_identity_uses_sandbox_gateway(fake_client: type[FakeAsyncClient]):
    fake_client.response = make_response(
        {"access_token": "token-1", "user_id": "2088000000000001", "open_id": "open-1"}
    )

    await fetch_identity(
        CONFIGURED.model_copy(update={"sandbox": True}), code="auth-code-123456"
    )

    assert fake_client.last_request["url"] == alipay_oauth.ALIPAY_SANDBOX_GATEWAY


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


async def test_resolve_alipay_user_links_existing_identity():
    user = AppUser(id=uuid4(), display_name="Anchor 用户")
    stored = AppUserIdentity(
        app_user_id=user.id, provider="alipay", provider_user_id="open-1"
    )
    db = StubSession([StubResult((stored, user))])

    resolved, is_new = await app_oauth._resolve_alipay_user(db, make_identity())

    assert resolved is user
    assert is_new is False
    assert stored.last_login_at is not None
    assert db.added == []


async def test_resolve_alipay_user_creates_account():
    db = StubSession([StubResult(None)])

    resolved, is_new = await app_oauth._resolve_alipay_user(db, make_identity())

    assert is_new is True
    assert resolved.phone is None
    assert resolved.id is not None
    user_row, identity_row = db.added
    assert isinstance(user_row, AppUser)
    assert isinstance(identity_row, AppUserIdentity)
    assert identity_row.provider == "alipay"
    assert identity_row.provider_user_id == "open-1"
    assert identity_row.app_user_id == resolved.id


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
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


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


async def test_alipay_login_issues_tokens(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED

    async def fetch(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
        assert config is CONFIGURED
        assert code == "auth-code-123456"
        return make_identity()

    async def resolve(db: Any, identity: AlipayIdentity) -> tuple[AppUser, bool]:
        assert identity.provider_user_id == "open-1"
        return make_user(), True

    monkeypatch.setattr(app_oauth, "get_alipay_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_identity", fetch)
    monkeypatch.setattr(app_oauth, "_resolve_alipay_user", resolve)

    response = await api_client.post(
        "/api/auth/oauth/alipay/login",
        json={"auth_code": "auth-code-123456", "device_name": "Xiaomi"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["access_token"] == "access-token"
    assert body["refresh_token"] == "refresh-token"
    assert body["is_new_user"] is True
    assert body["user"]["phone"] is None


async def test_alipay_login_rejects_disabled_user(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> AlipayOAuthSettings:
        return CONFIGURED

    async def fetch(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
        return make_identity()

    async def resolve(db: Any, identity: AlipayIdentity) -> tuple[AppUser, bool]:
        return make_user(status="disabled"), False

    monkeypatch.setattr(app_oauth, "get_alipay_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_identity", fetch)
    monkeypatch.setattr(app_oauth, "_resolve_alipay_user", resolve)

    response = await api_client.post(
        "/api/auth/oauth/alipay/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN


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

    monkeypatch.setattr(app_oauth, "get_alipay_settings", alipay)
    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", xiaomi)

    response = await api_client.get("/api/auth/oauth/providers")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"xiaomi": False, "alipay": True, "wechat": False}


def test_admin_settings_routes_registered():
    paths = app.openapi()["paths"]

    assert set(paths["/api/admin/settings/alipay"]) >= {"get", "put"}
