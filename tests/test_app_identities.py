"""互联登录：绑定、解绑、一渠道一个账号与「别把人锁在门外」的约束。"""

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.api import app_identities
from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_app_password,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminSession, AdminUser
from app.models.app_user import AppUser, AppUserIdentity, AppUserSession
from app.services.alipay_settings import AlipayOAuthSettings
from app.services.douyin_settings import DouyinOAuthSettings
from app.services.wechat_settings import WeChatOAuthSettings

CONFIGURED_WECHAT = WeChatOAuthSettings(
    enabled=True, app_id="wx1234567890abcd", app_secret="secret"
)
CONFIGURED_ALIPAY = AlipayOAuthSettings(
    enabled=True,
    app_id="2021000000000000",
    pid="2088000000000000",
    alipay_public_key="pk",
    app_private_key="sk",
)
CONFIGURED_DOUYIN = DouyinOAuthSettings(
    enabled=True, client_key="aw0000000000000000", client_secret="secret"
)


@dataclass(slots=True)
class FakeIdentity:
    provider_user_id: str
    open_id: str | None
    user_id: str | None
    claims: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AppUserContext:
    id: UUID
    token: str

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


async def _create_user(*, password: str | None = None, with_email: bool = True) -> AppUserContext:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"identity-{uuid4().hex}@example.com" if with_email else None,
            display_name="互联登录测试",
            password_hash=hash_app_password(password) if password else None,
        )
        db.add(user)
        await db.flush()
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        await db.flush()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        await db.commit()
        return AppUserContext(id=user.id, token=token)


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[..., Awaitable[AppUserContext]]]:
    created: list[UUID] = []

    async def factory(**kwargs: Any) -> AppUserContext:
        context = await _create_user(**kwargs)
        created.append(context.id)
        return context

    try:
        yield factory
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id.in_(created)))
            await db.commit()


@pytest.fixture(autouse=True)
def fake_providers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """把三条渠道的换 code 逻辑换成可控桩，返回 code → provider_user_id 的映射。"""

    codes = {
        "wechat-code-1": "openid-1",
        "wechat-code-2": "openid-2",
        "wechat-code-3": "openid-3",
        "alipay-code-1": "alipay-1",
        "douyin-code-1": "douyin-1",
    }

    async def _wechat(_config: Any, *, code: str) -> FakeIdentity:
        return FakeIdentity(
            provider_user_id=codes[code],
            open_id=codes[code],
            user_id=f"union-{codes[code]}",
            claims={"profile": {"nickname": "微信昵称", "headimgurl": "https://wx.example/a.png"}},
        )

    async def _alipay(_config: Any, *, code: str) -> FakeIdentity:
        return FakeIdentity(
            provider_user_id=codes[code],
            open_id=codes[code],
            user_id=codes[code],
            claims={},
        )

    async def _douyin(_config: Any, *, code: str) -> FakeIdentity:
        return FakeIdentity(
            provider_user_id=codes[code],
            open_id=codes[code],
            user_id=None,
            claims={"nickname": "抖音昵称"},
        )

    async def _wechat_settings(_session: Any) -> Any:
        return CONFIGURED_WECHAT

    async def _alipay_settings(_session: Any) -> Any:
        return CONFIGURED_ALIPAY

    async def _douyin_settings(_session: Any) -> Any:
        return CONFIGURED_DOUYIN

    monkeypatch.setattr(app_identities, "fetch_wechat_identity", _wechat)
    monkeypatch.setattr(app_identities, "fetch_alipay_identity", _alipay)
    monkeypatch.setattr(app_identities, "fetch_douyin_identity", _douyin)
    monkeypatch.setattr(app_identities, "get_wechat_settings", _wechat_settings)
    monkeypatch.setattr(app_identities, "get_alipay_settings", _alipay_settings)
    monkeypatch.setattr(app_identities, "get_douyin_settings", _douyin_settings)
    return codes


async def test_list_returns_empty_with_provider_options(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()

    response = await client.get("/api/app/account/identities", headers=user.headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == []
    assert [item["provider"] for item in body["providers"]] == ["wechat", "alipay", "douyin"]
    assert all(item["available"] for item in body["providers"])


async def test_bind_wechat_creates_identity(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()

    response = await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["provider"] == "wechat"
    assert items[0]["label"] == "微信"
    assert items[0]["nickname"] == "微信昵称"
    assert items[0]["avatar_url"] == "https://wx.example/a.png"

    async with SessionLocal() as db:
        stored = await db.scalar(
            select(AppUserIdentity).where(AppUserIdentity.app_user_id == user.id)
        )
        assert stored is not None
        assert stored.union_id == "union-openid-1"


async def test_bind_same_provider_twice_is_rejected(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    response = await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-2"},
        headers=user.headers,
    )

    assert response.status_code == 409
    assert "请先解绑" in response.json()["detail"]


async def test_rebinding_same_external_account_is_idempotent(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    response = await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 1


async def test_bind_identity_owned_by_another_user(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    first = await make_user()
    second = await make_user()
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=first.headers,
    )

    response = await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=second.headers,
    )

    assert response.status_code == 409
    assert "其他 HostBox 账号" in response.json()["detail"]


async def test_unbind_removes_identity(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    response = await client.delete(
        "/api/app/account/identities/wechat", headers=user.headers
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


async def test_unbind_last_login_method_is_rejected(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    # 没有邮箱、没有密码、只绑了一个微信：解绑后会彻底无法登录。
    user = await make_user(with_email=False)
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    response = await client.delete(
        "/api/app/account/identities/wechat", headers=user.headers
    )

    assert response.status_code == 409
    assert "唯一的登录方式" in response.json()["detail"]


async def test_unbind_unknown_provider_or_missing_identity(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()

    unknown = await client.delete("/api/app/account/identities/xiaomi", headers=user.headers)
    missing = await client.delete("/api/app/account/identities/wechat", headers=user.headers)

    assert unknown.status_code == 404
    assert missing.status_code == 404
    assert "微信" in missing.json()["detail"]


async def test_identities_require_auth(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/app/account/identities")

    assert response.status_code == 401


@dataclass(slots=True)
class AdminContext:
    id: UUID
    csrf_token: str

    @property
    def headers(self) -> dict[str, str]:
        return {"X-CSRF-Token": self.csrf_token}


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        row = AdminUser(
            email=f"identity-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="identity admin",
            role="admin",
        )
        db.add(row)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=row.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = row.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield AdminContext(id=admin_id, csrf_token=csrf_token)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


async def test_admin_detail_lists_identities_and_can_unbind(
    client: httpx.AsyncClient,
    admin: AdminContext,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user()
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    detail = await client.get(f"/api/admin/app-users/{user.id}")
    assert detail.status_code == 200, detail.text
    identities = detail.json()["identities"]
    assert [item["provider"] for item in identities] == ["wechat"]
    assert identities[0]["nickname"] == "微信昵称"
    assert identities[0]["unbindable"] is True

    removed = await client.delete(
        f"/api/admin/app-users/{user.id}/identities/wechat", headers=admin.headers
    )
    assert removed.status_code == 204, removed.text

    detail_after = await client.get(f"/api/admin/app-users/{user.id}")
    assert detail_after.json()["identities"] == []


async def test_admin_cannot_unbind_last_login_method(
    client: httpx.AsyncClient,
    admin: AdminContext,
    make_user: Callable[..., Awaitable[AppUserContext]],
    fake_providers: dict[str, str],
) -> None:
    user = await make_user(with_email=False)
    await client.post(
        "/api/app/account/identities/wechat/bind",
        json={"auth_code": "wechat-code-1"},
        headers=user.headers,
    )

    detail = await client.get(f"/api/admin/app-users/{user.id}")
    assert detail.json()["identities"][0]["unbindable"] is False

    response = await client.delete(
        f"/api/admin/app-users/{user.id}/identities/wechat", headers=admin.headers
    )
    assert response.status_code == 409
