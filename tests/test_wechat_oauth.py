from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import status

from app.api import app_oauth
from app.core.db import SessionLocal, get_session
from app.main import app
from app.models.app_user import AppUser, AppUserIdentity
from app.services import wechat_oauth
from app.services.alipay_settings import AlipayOAuthSettings
from app.services.douyin_settings import DouyinOAuthSettings
from app.services.oauth_settings import XiaomiOAuthSettings
from app.services.oauth_tickets import PendingOAuthAccount
from app.services.wechat_oauth import (
    WeChatIdentity,
    WeChatOAuthRejected,
    WeChatOAuthUnavailable,
    fetch_identity,
)
from app.services.wechat_settings import (
    WeChatOAuthSettings,
    WeChatOAuthSettingsUpdate,
    get_wechat_settings,
    get_wechat_settings_view,
    save_wechat_settings,
)

TICKET = "t" * 32

CONFIGURED = WeChatOAuthSettings(
    enabled=True,
    app_id="wx1234567890abcdef",
    app_secret="wechat-app-secret",
    universal_link="https://hostbox.virtheart.com/app/",
)


class FakeResponse:
    def __init__(self, status_code: int, body: Any = None) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeAsyncClient:
    """按调用顺序回放队列里的响应；队列空了就复用最后一条。"""

    requests: list[dict[str, Any]] = []
    responses: list[FakeResponse] = []
    error: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get(self, url: str, params: Any = None) -> FakeResponse:
        type(self).requests.append({"url": url, "params": params})
        if type(self).error is not None:
            raise type(self).error
        assert type(self).responses, "没有预设响应"
        if len(type(self).responses) > 1:
            return type(self).responses.pop(0)
        return type(self).responses[0]


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeAsyncClient]:
    FakeAsyncClient.requests = []
    FakeAsyncClient.responses = []
    FakeAsyncClient.error = None
    monkeypatch.setattr(wechat_oauth.httpx, "AsyncClient", FakeAsyncClient)
    return FakeAsyncClient


def token_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "access_token": "act.token",
        "expires_in": 7200,
        "refresh_token": "rft.token",
        "openid": "open-1",
        "scope": "snsapi_userinfo",
        "unionid": "union-1",
    }
    body.update(overrides)
    return body


def profile_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "openid": "open-1",
        "nickname": "小明",
        "sex": 1,
        "province": "广东",
        "city": "深圳",
        "country": "中国",
        "headimgurl": "https://thirdwx.qlogo.cn/avatar",
        "privilege": [],
        "unionid": "union-1",
    }
    body.update(overrides)
    return body


async def test_fetch_identity_exchanges_code(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [FakeResponse(200, token_body()), FakeResponse(200, profile_body())]

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    first = fake_client.requests[0]
    assert first["url"] == wechat_oauth.WECHAT_TOKEN_URL
    assert first["params"] == {
        "appid": CONFIGURED.app_id,
        "secret": CONFIGURED.app_secret,
        "code": "auth-code-123456",
        "grant_type": "authorization_code",
    }
    assert identity.provider_user_id == "open-1"
    assert identity.open_id == "open-1"
    assert identity.user_id == "union-1"
    assert "access_token" not in identity.claims
    assert "refresh_token" not in identity.claims
    assert identity.claims["unionid"] == "union-1"
    assert identity.claims["profile"]["nickname"] == "小明"


async def test_fetch_identity_requests_userinfo(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [FakeResponse(200, token_body()), FakeResponse(200, profile_body())]

    await fetch_identity(CONFIGURED, code="auth-code-123456")

    second = fake_client.requests[1]
    assert second["url"] == wechat_oauth.WECHAT_USERINFO_URL
    assert second["params"] == {
        "access_token": "act.token",
        "openid": "open-1",
        "lang": "zh_CN",
    }


async def test_fetch_identity_survives_userinfo_failure(
    fake_client: type[FakeAsyncClient],
):
    fake_client.responses = [
        FakeResponse(200, token_body()),
        FakeResponse(200, {"errcode": 42001, "errmsg": "access_token expired"}),
    ]

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    assert identity.provider_user_id == "open-1"
    assert "profile" not in identity.claims


async def test_fetch_identity_maps_invalid_code(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [FakeResponse(200, {"errcode": 40029, "errmsg": "invalid code"})]

    with pytest.raises(WeChatOAuthRejected, match="授权码无效"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_maps_used_code(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [
        FakeResponse(200, {"errcode": 40163, "errmsg": "code been used"})
    ]

    with pytest.raises(WeChatOAuthRejected, match="已被使用"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_falls_back_to_errmsg(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [FakeResponse(200, {"errcode": 45011, "errmsg": "api minute-quota"})]

    with pytest.raises(WeChatOAuthRejected, match="api minute-quota"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_requires_openid(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [FakeResponse(200, token_body(openid=""))]

    with pytest.raises(WeChatOAuthUnavailable, match="用户标识"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_handles_transport_errors(fake_client: type[FakeAsyncClient]):
    fake_client.error = httpx.ConnectError("boom")

    with pytest.raises(WeChatOAuthUnavailable, match="无法连接微信服务"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


class StubResult:
    def __init__(self, row: Any = None) -> None:
        self._row = row

    def first(self) -> Any:
        return self._row

    def scalar_one_or_none(self) -> Any:
        return self._row


class StubDb:
    def __init__(self, results: list[StubResult] | None = None) -> None:
        self._results = list(results or [])
        self.added: list[Any] = []
        self.committed = False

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
        return None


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


def make_identity(**overrides: Any) -> WeChatIdentity:
    values: dict[str, Any] = {
        "provider_user_id": "open-1",
        "open_id": "open-1",
        "user_id": "union-1",
        "claims": {"openid": "open-1", "unionid": "union-1"},
    }
    values.update(overrides)
    return WeChatIdentity(**values)


def make_ticket() -> PendingOAuthAccount:
    return PendingOAuthAccount(
        provider="wechat",
        provider_user_id="open-1",
        open_id="open-1",
        user_id="union-1",
        claims={"openid": "open-1"},
    )


@pytest.fixture
async def api_client(monkeypatch: pytest.MonkeyPatch):
    async def fake_issue_session(*args: Any, **kwargs: Any) -> FakeIssuedSession:
        return FakeIssuedSession()

    monkeypatch.setattr(app_oauth, "issue_app_session", fake_issue_session)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()


def configure_wechat(monkeypatch: pytest.MonkeyPatch) -> None:
    async def configured(session: Any) -> WeChatOAuthSettings:
        return CONFIGURED

    monkeypatch.setattr(app_oauth, "get_wechat_settings", configured)


def use_db(db: StubDb) -> None:
    app.dependency_overrides[get_session] = lambda: db


def stub_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(config: WeChatOAuthSettings, *, code: str) -> WeChatIdentity:
        assert config is CONFIGURED
        assert code == "auth-code-123456"
        return make_identity()

    monkeypatch.setattr(app_oauth, "fetch_wechat_identity", fetch)


async def test_wechat_config_requires_configuration(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def unconfigured(session: Any) -> WeChatOAuthSettings:
        return WeChatOAuthSettings()

    monkeypatch.setattr(app_oauth, "get_wechat_settings", unconfigured)

    response = await api_client.get("/api/auth/oauth/wechat/config")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "尚未启用" in response.json()["detail"]


async def test_wechat_config_returns_public_values(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    configure_wechat(monkeypatch)

    response = await api_client.get("/api/auth/oauth/wechat/config")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "app_id": CONFIGURED.app_id,
        "universal_link": CONFIGURED.universal_link,
    }
    assert "app_secret" not in response.text


async def test_wechat_login_issues_tokens_for_known_identity(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    stored = AppUserIdentity(
        app_user_id=user.id, provider="wechat", provider_user_id="open-1"
    )
    configure_wechat(monkeypatch)
    stub_identity(monkeypatch)
    use_db(StubDb([StubResult((stored, user))]))

    response = await api_client.post(
        "/api/auth/oauth/wechat/login",
        json={"auth_code": "auth-code-123456", "device_name": "iPhone"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["status"] == "ok"
    assert body["tokens"]["access_token"] == "access-token"
    assert body["tokens"]["is_new_user"] is False
    assert stored.last_login_at is not None
    assert stored.open_id == "open-1"


async def test_wechat_login_requires_account_when_identity_unbound(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def issue(account: PendingOAuthAccount) -> str:
        assert account.provider == "wechat"
        assert account.provider_user_id == "open-1"
        assert account.user_id == "union-1"
        return TICKET

    configure_wechat(monkeypatch)
    stub_identity(monkeypatch)
    monkeypatch.setattr(app_oauth, "issue_ticket", issue)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/wechat/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "account_required",
        "tokens": None,
        "ticket": TICKET,
    }
    assert db.added == []
    assert db.committed is False


async def test_wechat_register_creates_user_and_identity(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    account = make_ticket()
    account.claims["profile"] = {"nickname": "微信小锚"}

    async def read(ticket: str) -> PendingOAuthAccount:
        assert ticket == TICKET
        return account

    async def consume(ticket: str) -> None:
        assert ticket == TICKET

    monkeypatch.setattr(app_oauth, "read_ticket", read)
    monkeypatch.setattr(app_oauth, "consume_ticket", consume)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/wechat/register",
        json={"ticket": TICKET},
        headers={"x-real-ip": "198.51.100.7"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["is_new_user"] is True
    users = [obj for obj in db.added if isinstance(obj, AppUser)]
    assert len(users) == 1
    assert users[0].display_name == "微信小锚"
    assert users[0].registration_ip == "198.51.100.7"
    identities = [obj for obj in db.added if isinstance(obj, AppUserIdentity)]
    assert len(identities) == 1
    assert identities[0].provider == "wechat"
    assert identities[0].provider_user_id == "open-1"
    assert db.committed is True


async def test_wechat_ticket_is_rejected_for_douyin(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def read(ticket: str) -> PendingOAuthAccount:
        return PendingOAuthAccount(
            provider="douyin",
            provider_user_id="open-1",
            open_id="open-1",
            user_id=None,
            claims={},
        )

    monkeypatch.setattr(app_oauth, "read_ticket", read)

    response = await api_client.post(
        "/api/auth/oauth/wechat/register", json={"ticket": TICKET}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "不匹配" in response.json()["detail"]


async def test_wechat_login_maps_rejected_to_400(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def fetch(config: WeChatOAuthSettings, *, code: str) -> WeChatIdentity:
        raise WeChatOAuthRejected("微信授权码无效或已过期，请重新登录")

    configure_wechat(monkeypatch)
    monkeypatch.setattr(app_oauth, "fetch_wechat_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/wechat/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "授权码" in response.json()["detail"]


async def test_providers_reports_wechat(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured_wechat(session: Any) -> WeChatOAuthSettings:
        return CONFIGURED

    async def unconfigured_alipay(session: Any) -> AlipayOAuthSettings:
        return AlipayOAuthSettings()

    async def unconfigured_douyin(session: Any) -> DouyinOAuthSettings:
        return DouyinOAuthSettings()

    async def unconfigured_xiaomi(session: Any) -> XiaomiOAuthSettings:
        return XiaomiOAuthSettings()

    monkeypatch.setattr(app_oauth, "get_wechat_settings", configured_wechat)
    monkeypatch.setattr(app_oauth, "get_alipay_settings", unconfigured_alipay)
    monkeypatch.setattr(app_oauth, "get_douyin_settings", unconfigured_douyin)
    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", unconfigured_xiaomi)

    response = await api_client.get("/api/auth/oauth/providers")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["wechat"] is True
    assert response.json()["alipay"] is False


def test_admin_wechat_settings_routes_registered():
    paths = app.openapi()["paths"]

    assert set(paths["/api/admin/settings/wechat"]) >= {"get", "put"}


async def test_wechat_settings_roundtrip_hides_secret() -> None:
    async with SessionLocal() as db:
        try:
            after, _ = await save_wechat_settings(
                db,
                WeChatOAuthSettingsUpdate(
                    enabled=True,
                    app_id="wx-unit-test-0001",
                    universal_link="https://hostbox.virtheart.com/app/",
                    app_secret="unit-app-secret",
                ),
                updated_by=None,
            )
            assert after.configured is True
            assert after.secret_set is True
            assert after.app_id == "wx-unit-test-0001"
            assert "app_secret" not in after.model_dump()

            config = await get_wechat_settings(db)
            assert config.app_secret == "unit-app-secret"

            view = await get_wechat_settings_view(db)
            assert view.universal_link == "https://hostbox.virtheart.com/app/"
        finally:
            await db.rollback()


async def test_wechat_settings_unconfigured_without_secret() -> None:
    async with SessionLocal() as db:
        try:
            await save_wechat_settings(
                db,
                WeChatOAuthSettingsUpdate(
                    enabled=True,
                    app_id="wx-unit-test-0002",
                    universal_link="",
                    clear_app_secret=True,
                ),
                updated_by=None,
            )
            config = await get_wechat_settings(db)
            assert config.app_secret is None
            assert config.configured is False
        finally:
            await db.rollback()
