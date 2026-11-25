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
from app.services import xiaomi_oauth
from app.services.oauth_settings import XiaomiOAuthSettings
from app.services.otp import OtpTargetError
from app.services.xiaomi_oauth import (
    XiaomiIdentity,
    XiaomiOAuthRejected,
    XiaomiOAuthUnavailable,
    fetch_one_click_identity,
    normalize_phone,
)

CONFIGURED = XiaomiOAuthSettings(
    enabled=True, app_id="2882303761520613594", app_secret="secret"
)


def make_identity(**overrides: Any) -> XiaomiIdentity:
    values: dict[str, Any] = {
        "provider_user_id": "open-1",
        "open_id": "open-1",
        "union_id": "union-1",
        "phone": "19288304637",
        "pure_phone": "19288304637",
        "phone_country_code": "",
        "phone_valid": 1,
        "claims": {"openId": "open-1"},
    }
    values.update(overrides)
    return XiaomiIdentity(**values)


class FakeResponse:
    def __init__(self, status_code: int = 200, body: Any = None) -> None:
        self.status_code = status_code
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
    monkeypatch.setattr(xiaomi_oauth.httpx, "AsyncClient", FakeAsyncClient)
    return FakeAsyncClient


async def test_fetch_one_click_identity_posts_credentials(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(
        200,
        {
            "code": 0,
            "data": {
                "openId": "open-1",
                "unionId": "union-1",
                "phone": "19288304637",
                "purePhone": "19288304637",
                "phoneCountryCode": "",
                "phoneValid": 1,
            },
        },
    )

    identity = await fetch_one_click_identity(CONFIGURED, code="code-123456")

    assert fake_client.last_request["url"] == xiaomi_oauth.XIAOMI_USERINFO_URL
    assert fake_client.last_request["data"] == {
        "code": "code-123456",
        "client_id": "2882303761520613594",
        "client_secret": "secret",
    }
    assert identity.provider_user_id == "open-1"
    assert identity.union_id == "union-1"
    assert identity.pure_phone == "19288304637"
    assert identity.phone_valid == 1


async def test_fetch_one_click_identity_accepts_snake_case_aliases(
    fake_client: type[FakeAsyncClient],
):
    fake_client.response = FakeResponse(
        200,
        {
            "code": "0",
            "data": {
                "open_id": "open-2",
                "union_id": "union-2",
                "pure_phone": "13800138000",
                "phone_country_code": "+86",
                "phone_valid": "0",
            },
        },
    )

    identity = await fetch_one_click_identity(CONFIGURED, code="code-123456")

    assert identity.provider_user_id == "open-2"
    assert identity.union_id == "union-2"
    assert identity.pure_phone == "13800138000"
    assert identity.phone_country_code == "+86"
    assert identity.phone_valid == 0


@pytest.mark.parametrize(
    ("error_code", "message"),
    [
        (109003, "应用尚未获得小米一键登录权限"),
        (109008, "小米账号未绑定安全手机号"),
        (109012, "已取消小米账号授权"),
    ],
)
async def test_fetch_one_click_identity_maps_business_errors(
    fake_client: type[FakeAsyncClient], error_code: int, message: str
):
    fake_client.response = FakeResponse(200, {"code": error_code, "description": "raw"})

    with pytest.raises(XiaomiOAuthRejected) as excinfo:
        await fetch_one_click_identity(CONFIGURED, code="code-123456")

    assert str(excinfo.value) == message


async def test_fetch_one_click_identity_unknown_error_uses_description(
    fake_client: type[FakeAsyncClient],
):
    fake_client.response = FakeResponse(200, {"code": 999999, "description": "未知错误"})

    with pytest.raises(XiaomiOAuthRejected, match="未知错误"):
        await fetch_one_click_identity(CONFIGURED, code="code-123456")


async def test_fetch_one_click_identity_requires_open_id(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(200, {"code": 0, "data": {"unionId": "union-1"}})

    with pytest.raises(XiaomiOAuthUnavailable, match="OpenID"):
        await fetch_one_click_identity(CONFIGURED, code="code-123456")


async def test_fetch_one_click_identity_handles_transport_errors(
    fake_client: type[FakeAsyncClient],
):
    fake_client.error = httpx.ConnectError("boom")

    with pytest.raises(XiaomiOAuthUnavailable):
        await fetch_one_click_identity(CONFIGURED, code="code-123456")


async def test_fetch_one_click_identity_rejects_bad_status(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(502, {})

    with pytest.raises(XiaomiOAuthUnavailable, match="502"):
        await fetch_one_click_identity(CONFIGURED, code="code-123456")


async def test_fetch_one_click_identity_rejects_bad_json(fake_client: type[FakeAsyncClient]):
    fake_client.response = FakeResponse(200, ValueError("not json"))

    with pytest.raises(XiaomiOAuthUnavailable, match="格式异常"):
        await fetch_one_click_identity(CONFIGURED, code="code-123456")


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        (make_identity(pure_phone="19288304637", phone_country_code=""), "19288304637"),
        (make_identity(pure_phone="19288304637", phone_country_code="+86"), "19288304637"),
        (
            make_identity(
                pure_phone=None,
                phone="+86 192 8830 4637",
                phone_country_code="+86",
            ),
            "19288304637",
        ),
        (
            make_identity(pure_phone=None, phone="192 8830 4637", phone_country_code=""),
            "19288304637",
        ),
        (
            make_identity(
                pure_phone=None,
                phone="0086-192-8830-4637",
                phone_country_code="0086",
            ),
            "19288304637",
        ),
        (make_identity(pure_phone=None, phone=None, phone_country_code=""), None),
    ],
)
def test_normalize_phone(identity: XiaomiIdentity, expected: str | None):
    assert normalize_phone(identity) == expected


@pytest.mark.parametrize(
    "identity",
    [
        make_identity(
            pure_phone="91234567",
            phone="+852 9123 4567",
            phone_country_code="+852",
        ),
        make_identity(
            pure_phone="19288304637",
            phone="+852 9123 4567",
            phone_country_code="+852",
        ),
        make_identity(pure_phone="12888304637", phone_country_code="+86"),
        make_identity(pure_phone="192883046371", phone_country_code="+86"),
    ],
)
def test_normalize_phone_rejects_non_mainland_or_invalid_numbers(identity: XiaomiIdentity):
    with pytest.raises(OtpTargetError):
        normalize_phone(identity)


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


async def test_resolve_user_links_existing_identity():
    user = AppUser(id=uuid4(), phone="19288304637", display_name="Anchor 用户")
    stored = AppUserIdentity(
        app_user_id=user.id, provider="xiaomi", provider_user_id="open-1"
    )
    db = StubSession([StubResult((stored, user))])
    identity = make_identity()

    resolved, is_new = await app_oauth._resolve_user(
        db, identity, "19288304637", registration_ip="203.0.113.5"
    )

    assert resolved is user
    assert is_new is False
    assert stored.raw_profile == {"openId": "open-1"}
    assert stored.last_login_at is not None
    assert db.added == []


async def test_resolve_user_reuses_account_by_phone():
    user = AppUser(id=uuid4(), phone="19288304637", display_name="Anchor 用户")
    db = StubSession([StubResult(None), StubResult(user)])

    resolved, is_new = await app_oauth._resolve_user(
        db, make_identity(), "19288304637", registration_ip="203.0.113.5"
    )

    assert resolved is user
    assert is_new is False
    [identity_row] = db.added
    assert isinstance(identity_row, AppUserIdentity)
    assert identity_row.app_user_id == user.id
    assert identity_row.provider == "xiaomi"
    assert identity_row.provider_user_id == "open-1"


async def test_resolve_user_creates_account_on_first_login():
    db = StubSession([StubResult(None), StubResult(None)])
    claims = {
        "openId": "open-1",
        "unionId": "union-1",
        "purePhone": "19288304637",
        "phoneCountryCode": "+86",
    }

    resolved, is_new = await app_oauth._resolve_user(
        db,
        make_identity(claims=claims),
        "19288304637",
        registration_ip="203.0.113.5",
    )

    assert is_new is True
    assert resolved.phone == "19288304637"
    assert resolved.registration_ip == "203.0.113.5"
    assert resolved.id is not None
    assert isinstance(db.added[0], AppUser)
    [identity_row] = db.added[1:]
    assert identity_row.app_user_id == resolved.id
    assert identity_row.open_id == "open-1"
    assert identity_row.union_id == "union-1"
    assert identity_row.raw_profile == claims


class FakeIssuedSession:
    access_token = "access-token"
    expires_in = 1800
    refresh_token = "refresh-token"
    refresh_expires_in = 2592000


def make_user(status: str = "active") -> AppUser:
    return AppUser(
        id=uuid4(),
        phone="19288304637",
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


async def test_one_click_requires_configuration(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def unconfigured(session: Any) -> XiaomiOAuthSettings:
        return XiaomiOAuthSettings()

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", unconfigured)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "尚未启用" in response.json()["detail"]


async def test_one_click_issues_tokens(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        assert config is CONFIGURED
        assert code == "code-123456"
        return make_identity()

    async def resolve(
        db: Any,
        identity: XiaomiIdentity,
        phone: str,
        *,
        registration_ip: str | None = None,
    ) -> tuple[AppUser, bool]:
        assert phone == "19288304637"
        return make_user(), True

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)
    monkeypatch.setattr(app_oauth, "_resolve_user", resolve)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click",
        json={"code": "code-123456", "device_name": "Pixel"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["access_token"] == "access-token"
    assert body["refresh_token"] == "refresh-token"
    assert body["is_new_user"] is True
    assert body["user"]["phone"] == "19288304637"


async def test_one_click_rejects_xiaomi_error(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        raise XiaomiOAuthRejected("登录凭证已失效，请重新授权")

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "登录凭证已失效" in response.json()["detail"]


async def test_one_click_maps_unavailable_to_503(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        raise XiaomiOAuthUnavailable("无法连接小米账号服务")

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


async def test_one_click_requires_phone(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        return make_identity(phone=None, pure_phone=None)

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "手机号" in response.json()["detail"]


async def test_one_click_normalizes_phone_before_user_lookup(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        return make_identity(
            pure_phone=None,
            phone="+86 192 8830 4637",
            phone_country_code="+86",
        )

    async def resolve(
        db: Any,
        identity: XiaomiIdentity,
        phone: str,
        *,
        registration_ip: str | None = None,
    ) -> tuple[AppUser, bool]:
        assert phone == "19288304637"
        return make_user(), False

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)
    monkeypatch.setattr(app_oauth, "_resolve_user", resolve)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["user"]["phone"] == "19288304637"


async def test_one_click_rejects_invalid_phone(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        return make_identity(
            pure_phone=None,
            phone="+852 9123 4567",
            phone_country_code="+852",
        )

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "仅支持中国大陆手机号"


async def test_one_click_rejects_disabled_user(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    async def configured(session: Any) -> XiaomiOAuthSettings:
        return CONFIGURED

    async def fetch(config: XiaomiOAuthSettings, *, code: str) -> XiaomiIdentity:
        return make_identity()

    async def resolve(
        db: Any,
        identity: XiaomiIdentity,
        phone: str,
        *,
        registration_ip: str | None = None,
    ) -> tuple[AppUser, bool]:
        return make_user(status="disabled"), False

    monkeypatch.setattr(app_oauth, "get_xiaomi_settings", configured)
    monkeypatch.setattr(app_oauth, "fetch_one_click_identity", fetch)
    monkeypatch.setattr(app_oauth, "_resolve_user", resolve)

    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "code-123456"}
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN


async def test_one_click_validates_code_length(api_client: httpx.AsyncClient):
    response = await api_client.post(
        "/api/auth/oauth/xiaomi/one-click", json={"code": "short"}
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
