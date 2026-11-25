from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import status

from app.api import app_oauth
from app.core.db import get_session
from app.main import app
from app.models.app_user import AppUser, AppUserIdentity
from app.services import douyin_oauth
from app.services.douyin_oauth import (
    DouyinIdentity,
    DouyinOAuthRejected,
    DouyinOAuthUnavailable,
    fetch_identity,
)
from app.services.douyin_settings import DouyinOAuthSettings
from app.services.oauth_tickets import PendingOAuthAccount

CONFIGURED = DouyinOAuthSettings(
    enabled=True,
    client_key="aw4i1z6vb6sstlrv",
    client_secret="client-secret",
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
    last_request: dict[str, Any] = {}
    requests: list[dict[str, Any]] = []
    response: FakeResponse | None = None
    responses: list[FakeResponse | Exception] = []
    error: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def post(
        self,
        url: str,
        data: Any = None,
        headers: Any = None,
        content: bytes | None = None,
    ) -> FakeResponse:
        request = {
            "url": url,
            "data": data,
            "headers": headers,
            "content": content,
        }
        type(self).last_request = request
        type(self).requests.append(request)
        if type(self).error is not None:
            raise type(self).error
        if type(self).responses:
            response = type(self).responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        assert type(self).response is not None
        return type(self).response


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeAsyncClient]:
    FakeAsyncClient.last_request = {}
    FakeAsyncClient.requests = []
    FakeAsyncClient.response = None
    FakeAsyncClient.responses = []
    FakeAsyncClient.error = None
    monkeypatch.setattr(douyin_oauth.httpx, "AsyncClient", FakeAsyncClient)
    return FakeAsyncClient


def token_body(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "access_token": "act.token",
        "open_id": "open-1",
        "refresh_token": "rft.token",
        "expires_in": 1296000,
        "scope": "user_info",
        "error_code": 0,
        "description": "",
    }
    node.update(overrides)
    return {"data": node, "message": "success"}


def userinfo_body(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "open_id": "open-1",
        "union_id": "union-1",
        "nickname": "抖音用户",
        "avatar": "https://example.com/avatar.jpeg",
        "error_code": "0",
    }
    node.update(overrides)
    return {"data": node}


async def test_fetch_identity_exchanges_code(fake_client: type[FakeAsyncClient]):
    fake_client.responses = [
        FakeResponse(200, token_body()),
        FakeResponse(200, userinfo_body()),
    ]

    identity = await fetch_identity(CONFIGURED, code="auth-code-123456")

    assert len(fake_client.requests) == 2
    assert fake_client.requests[0]["url"] == douyin_oauth.DOUYIN_TOKEN_URL
    data = fake_client.requests[0]["data"]
    assert data["client_key"] == CONFIGURED.client_key
    assert data["client_secret"] == CONFIGURED.client_secret
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == "auth-code-123456"
    assert fake_client.requests[1]["url"] == douyin_oauth.DOUYIN_USERINFO_URL
    assert fake_client.requests[1]["headers"] == {
        "Content-Type": "application/json",
        "access-token": "act.token",
    }
    assert fake_client.requests[1]["content"] == b""
    assert identity.provider_user_id == "open-1"
    assert identity.open_id == "open-1"
    assert identity.claims["profile"]["nickname"] == "抖音用户"
    assert identity.claims["profile"]["union_id"] == "union-1"
    assert "access_token" not in identity.claims
    assert "refresh_token" not in identity.claims
    assert "access_token" not in str(identity.claims)


async def test_fetch_identity_maps_expired_code(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(
        200, token_body(access_token="", error_code=10007, description="")
    )

    with pytest.raises(DouyinOAuthRejected, match="已过期"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_uses_description_for_unknown_error(
    fake_client: type[FakeAsyncClient],
):
    fake_client.response = FakeResponse(
        200, token_body(access_token="", error_code=99999, description="系统繁忙")
    )

    with pytest.raises(DouyinOAuthRejected, match="系统繁忙"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_accepts_string_error_codes(
    fake_client: type[FakeAsyncClient],
):
    fake_client.responses = [
        FakeResponse(200, token_body(access_token="", error_code="10007", description="")),
    ]

    with pytest.raises(DouyinOAuthRejected, match="已过期"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_requires_access_token(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(200, token_body(access_token=""))

    with pytest.raises(DouyinOAuthUnavailable, match="访问凭证"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_maps_userinfo_rejection(
    fake_client: type[FakeAsyncClient],
):
    fake_client.responses = [
        FakeResponse(200, token_body()),
        FakeResponse(200, userinfo_body(error_code="28001018")),
    ]

    with pytest.raises(DouyinOAuthRejected, match="用户信息能力"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_rejects_mismatched_userinfo(
    fake_client: type[FakeAsyncClient],
):
    fake_client.responses = [
        FakeResponse(200, token_body()),
        FakeResponse(200, userinfo_body(open_id="another-user")),
    ]

    with pytest.raises(DouyinOAuthRejected, match="不匹配"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_handles_userinfo_transport_error(
    fake_client: type[FakeAsyncClient],
):
    fake_client.responses = [
        FakeResponse(200, token_body()),
        httpx.ConnectError("boom"),
    ]

    with pytest.raises(DouyinOAuthUnavailable, match="无法连接"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_requires_open_id(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(200, token_body(open_id="", access_token="act"))

    with pytest.raises(DouyinOAuthUnavailable, match="用户标识"):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_handles_transport_errors(
    fake_client: type[FakeAsyncClient],
):
    fake_client.error = httpx.ConnectError("boom")

    with pytest.raises(DouyinOAuthUnavailable):
        await fetch_identity(CONFIGURED, code="auth-code-123456")


async def test_fetch_identity_handles_non_json(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(200, ValueError("not json"))

    with pytest.raises(DouyinOAuthUnavailable, match="格式异常"):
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


def make_identity() -> DouyinIdentity:
    return DouyinIdentity(
        provider_user_id="open-1",
        open_id="open-1",
        user_id=None,
        claims={"open_id": "open-1"},
    )


TICKET = "t" * 40


def make_ticket() -> PendingOAuthAccount:
    return PendingOAuthAccount(
        provider="douyin",
        provider_user_id="open-1",
        open_id="open-1",
        user_id=None,
        claims={"open_id": "open-1"},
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


def configure_douyin(monkeypatch: pytest.MonkeyPatch) -> None:
    async def configured(session: Any) -> DouyinOAuthSettings:
        return CONFIGURED

    monkeypatch.setattr(app_oauth, "get_douyin_settings", configured)


def use_db(db: StubDb) -> None:
    app.dependency_overrides[get_session] = lambda: db


def stub_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(config: DouyinOAuthSettings, *, code: str) -> DouyinIdentity:
        assert config is CONFIGURED
        assert code == "auth-code-123456"
        return make_identity()

    monkeypatch.setattr(app_oauth, "fetch_douyin_identity", fetch)


async def test_douyin_config_requires_configuration(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def unconfigured(session: Any) -> DouyinOAuthSettings:
        return DouyinOAuthSettings()

    monkeypatch.setattr(app_oauth, "get_douyin_settings", unconfigured)

    response = await api_client.get("/api/auth/oauth/douyin/config")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "尚未启用" in response.json()["detail"]


async def test_douyin_config_returns_client_key(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    configure_douyin(monkeypatch)

    response = await api_client.get("/api/auth/oauth/douyin/config")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"client_key": CONFIGURED.client_key}


async def test_douyin_login_issues_tokens_for_known_identity(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    stored = AppUserIdentity(app_user_id=user.id, provider="douyin", provider_user_id="open-1")
    configure_douyin(monkeypatch)
    stub_identity(monkeypatch)
    use_db(StubDb([StubResult((stored, user))]))

    response = await api_client.post(
        "/api/auth/oauth/douyin/login",
        json={"auth_code": "auth-code-123456", "device_name": "Xiaomi"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["status"] == "ok"
    assert body["tokens"]["access_token"] == "access-token"
    assert body["tokens"]["is_new_user"] is False
    assert stored.last_login_at is not None


async def test_douyin_login_refreshes_public_profile(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    user = make_user()
    stored = AppUserIdentity(
        app_user_id=user.id,
        provider="douyin",
        provider_user_id="open-1",
        nickname="旧昵称",
        avatar_url="https://example.com/old.jpeg",
    )

    async def fetch(config: DouyinOAuthSettings, *, code: str) -> DouyinIdentity:
        return DouyinIdentity(
            provider_user_id="open-1",
            open_id="open-1",
            user_id=None,
            claims={
                "open_id": "open-1",
                "profile": {
                    "nickname": "新昵称",
                    "avatar": "https://example.com/new.jpeg",
                },
            },
        )

    configure_douyin(monkeypatch)
    monkeypatch.setattr(app_oauth, "fetch_douyin_identity", fetch)
    use_db(StubDb([StubResult((stored, user))]))

    response = await api_client.post(
        "/api/auth/oauth/douyin/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_200_OK
    assert stored.nickname == "新昵称"
    assert stored.avatar_url == "https://example.com/new.jpeg"
    assert user.display_name == "Anchor 用户"


async def test_douyin_login_requires_account_when_identity_unbound(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def issue(account: PendingOAuthAccount) -> str:
        assert account.provider == "douyin"
        assert account.provider_user_id == "open-1"
        assert account.user_id is None
        return TICKET

    configure_douyin(monkeypatch)
    stub_identity(monkeypatch)
    monkeypatch.setattr(app_oauth, "issue_ticket", issue)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post(
        "/api/auth/oauth/douyin/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "account_required",
        "tokens": None,
        "ticket": TICKET,
    }
    assert db.added == []
    assert db.committed is False


async def test_douyin_register_creates_user_and_identity(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def read(ticket: str) -> PendingOAuthAccount:
        assert ticket == TICKET
        return make_ticket()

    async def consume(ticket: str) -> None:
        assert ticket == TICKET

    monkeypatch.setattr(app_oauth, "read_ticket", read)
    monkeypatch.setattr(app_oauth, "consume_ticket", consume)
    db = StubDb([StubResult(None)])
    use_db(db)

    response = await api_client.post("/api/auth/oauth/douyin/register", json={"ticket": TICKET})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["is_new_user"] is True
    identities = [obj for obj in db.added if isinstance(obj, AppUserIdentity)]
    assert len(identities) == 1
    assert identities[0].provider == "douyin"
    assert identities[0].provider_user_id == "open-1"
    assert db.committed is True


async def test_douyin_ticket_is_rejected_for_alipay(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def read(ticket: str) -> PendingOAuthAccount:
        return PendingOAuthAccount(
            provider="alipay",
            provider_user_id="open-1",
            open_id="open-1",
            user_id="2088000000000001",
            claims={},
        )

    monkeypatch.setattr(app_oauth, "read_ticket", read)

    response = await api_client.post("/api/auth/oauth/douyin/register", json={"ticket": TICKET})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "不匹配" in response.json()["detail"]


async def test_douyin_login_maps_rejected_to_400(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def fetch(config: DouyinOAuthSettings, *, code: str) -> DouyinIdentity:
        raise DouyinOAuthRejected("抖音授权码已过期，请重新登录")

    configure_douyin(monkeypatch)
    monkeypatch.setattr(app_oauth, "fetch_douyin_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/douyin/login", json={"auth_code": "auth-code-123456"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "已过期" in response.json()["detail"]


def test_admin_douyin_settings_routes_registered():
    paths = app.openapi()["paths"]

    assert set(paths["/api/admin/settings/douyin"]) >= {"get", "put"}
