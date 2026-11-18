import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete

from app.api.app_assistant import _consume_quota
from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.redis import redis
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminSession, AdminUser
from app.models.app_user import AppUser, AppUserSession
from app.models.membership import AppUserMembership, MembershipRedemption, RedemptionCode
from app.services.assistant_settings import AssistantSettings, get_assistant_settings


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


class MemberUser:
    def __init__(self, user_id: UUID, headers: dict[str, str]) -> None:
        self.id = user_id
        self.headers = headers


async def _create_user() -> MemberUser:
    async with SessionLocal() as db:
        user = AppUser(email=f"member-{uuid4().hex}@example.com", display_name="会员测试")
        db.add(user)
        await db.flush()
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return MemberUser(user.id, {"Authorization": f"Bearer {token}"})


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[MemberUser]]]:
    created: list[MemberUser] = []

    async def factory() -> MemberUser:
        user = await _create_user()
        created.append(user)
        return user

    try:
        yield factory
    finally:
        async with SessionLocal() as db:
            for user in reversed(created):
                await db.execute(delete(AppUser).where(AppUser.id == user.id))
            await db.commit()


async def _seed_code(
    *,
    duration_days: int = 30,
    max_uses: int = 1,
    status: str = "active",
    expires_at: datetime | None = None,
    used_count: int = 0,
) -> tuple[UUID, str]:
    code_value = f"TEST{uuid4().hex[:8].upper()}"
    async with SessionLocal() as db:
        code = RedemptionCode(
            code=code_value,
            plan="pro",
            duration_days=duration_days,
            max_uses=max_uses,
            used_count=used_count,
            status=status,
            expires_at=expires_at,
            note="pytest",
        )
        db.add(code)
        await db.commit()
        return code.id, code_value


async def _cleanup_codes(code_ids: list[UUID]) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(RedemptionCode).where(RedemptionCode.id.in_(code_ids)))
        await db.commit()


async def test_membership_requires_auth(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/app/membership")
    assert response.status_code == 401


async def test_membership_defaults_to_free(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[MemberUser]],
) -> None:
    user = await make_user()
    response = await client.get("/api/app/membership", headers=user.headers)
    assert response.status_code == 200
    body = response.json()
    async with SessionLocal() as db:
        assistant = await get_assistant_settings(db)
    assert body["plan"] == "free"
    assert body["active"] is False
    assert body["assistant_daily_limit"] == assistant.free_daily_limit
    assert body["expires_at"] is None
    assert body["redemptions"] == []


async def test_redeem_extends_and_rejects_reuse(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[MemberUser]],
) -> None:
    user = await make_user()
    first_id, first_code = await _seed_code(duration_days=30)
    second_id, second_code = await _seed_code(duration_days=7)
    try:
        response = await client.post(
            "/api/app/membership/redeem",
            headers=user.headers,
            json={"code": first_code.lower()},
        )
        assert response.status_code == 200, response.text
        first = response.json()["membership"]
        async with SessionLocal() as db:
            assistant = await get_assistant_settings(db)
        assert first["plan"] == "pro"
        assert first["active"] is True
        assert first["assistant_daily_limit"] == assistant.pro_daily_limit
        first_expiry = datetime.fromisoformat(first["expires_at"])

        duplicate = await client.post(
            "/api/app/membership/redeem",
            headers=user.headers,
            json={"code": first_code},
        )
        assert duplicate.status_code == 409

        response = await client.post(
            "/api/app/membership/redeem",
            headers=user.headers,
            json={"code": second_code},
        )
        assert response.status_code == 200
        second_expiry = datetime.fromisoformat(response.json()["membership"]["expires_at"])
        assert second_expiry - first_expiry >= timedelta(days=6, hours=23)
        assert len(response.json()["membership"]["redemptions"]) == 2
    finally:
        await _cleanup_codes([first_id, second_id])


async def test_redeem_rejects_invalid_states(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[MemberUser]],
) -> None:
    user = await make_user()
    disabled_id, disabled = await _seed_code(status="disabled")
    expired_id, expired = await _seed_code(
        expires_at=datetime.now(UTC) - timedelta(days=1)
    )
    used_id, used = await _seed_code(used_count=1)
    try:
        for code, expected in (
            ("NOSUCHCODE", 404),
            (disabled, 400),
            (expired, 400),
            (used, 400),
        ):
            response = await client.post(
                "/api/app/membership/redeem",
                headers=user.headers,
                json={"code": code},
            )
            assert response.status_code == expected, (code, response.text)
    finally:
        await _cleanup_codes([disabled_id, expired_id, used_id])


async def test_multiuser_code_and_ai_limit_by_plan(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[MemberUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    free_user = await make_user()
    pro_user = await make_user()
    code_id, code = await _seed_code(duration_days=1, max_uses=2)

    async def _limits(_db):
        return AssistantSettings(free_daily_limit=2, pro_daily_limit=3)

    monkeypatch.setattr("app.services.membership.get_assistant_settings", _limits)
    try:
        response = await client.post(
            "/api/app/membership/redeem",
            headers=pro_user.headers,
            json={"code": code},
        )
        assert response.status_code == 200, response.text

        async with SessionLocal() as db:
            member = await db.get(AppUserMembership, pro_user.id)
            assert member is not None and member.expires_at > datetime.now(UTC)
            day = date.today()
            await _consume_quota(db, free_user.id, "plan", day)
            await _consume_quota(db, free_user.id, "plan", day)
            with pytest.raises(HTTPException):
                await _consume_quota(db, free_user.id, "plan", day)
            await _consume_quota(db, pro_user.id, "chat", day)
            await _consume_quota(db, pro_user.id, "chat", day)
            await _consume_quota(db, pro_user.id, "chat", day)
            with pytest.raises(HTTPException):
                await _consume_quota(db, pro_user.id, "chat", day)
    finally:
        for user in (free_user, pro_user):
            for kind in ("plan", "chat"):
                await redis.delete(
                    f"assistant:{kind}:{user.id}:{date.today().isoformat()}"
                )
        await _cleanup_codes([code_id])


async def test_redemption_history_and_cleanup(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[MemberUser]],
) -> None:
    user = await make_user()
    code_id, code = await _seed_code(duration_days=5)
    try:
        await client.post(
            "/api/app/membership/redeem", headers=user.headers, json={"code": code}
        )
        response = await client.get("/api/app/membership", headers=user.headers)
        item = response.json()["redemptions"][0]
        assert item["code"] == code
        assert item["duration_days"] == 5
        assert item["source"] == "redeem"
        async with SessionLocal() as db:
            count = await db.execute(
                delete(MembershipRedemption).where(
                    MembershipRedemption.code_id == code_id
                )
            )
            assert count.rowcount == 1
            await db.commit()
    finally:
        await _cleanup_codes([code_id])


class AdminContext:
    def __init__(self, admin_id: UUID, csrf: str) -> None:
        self.id = admin_id
        self.csrf = csrf


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"membership-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Membership Admin",
            role="superadmin",
        )
        db.add(admin_user)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=admin_user.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = admin_user.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf)
    try:
        yield AdminContext(admin_id, csrf)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


async def test_admin_code_lifecycle_and_grant(
    client: httpx.AsyncClient,
    admin: AdminContext,
    make_user: Callable[[], Awaitable[MemberUser]],
) -> None:
    headers = {"x-csrf-token": admin.csrf}
    created = await client.post(
        "/api/admin/membership/codes",
        headers=headers,
        json={
            "duration_days": 30,
            "max_uses": 2,
            "count": 2,
            "note": "pytest batch",
        },
    )
    assert created.status_code == 201, created.text
    codes = created.json()
    assert len(codes) == 2
    assert all(len(item["code"]) == 12 for item in codes)

    listing = await client.get(
        "/api/admin/membership/codes", params={"q": "pytest"}
    )
    assert listing.status_code == 200
    assert listing.json()["total"] >= 2

    disabled = await client.patch(
        f"/api/admin/membership/codes/{codes[0]['id']}",
        headers=headers,
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"

    user = await make_user()
    grant = await client.post(
        "/api/admin/membership/grants",
        headers=headers,
        json={"app_user_id": str(user.id), "duration_days": 10, "note": "客服补偿"},
    )
    assert grant.status_code == 201, grant.text
    assert grant.json()["duration_days"] == 10

    detail = await client.get(f"/api/admin/app-users/{user.id}")
    assert detail.status_code == 200
    membership = detail.json()["membership"]
    assert membership["plan"] == "pro"
    assert membership["active"] is True
    assert membership["source"] == "manual"

    redemptions = await client.get(
        "/api/admin/membership/redemptions",
        params={"q": user.id.hex},
    )
    # q 搜索按展示字段过滤；人工发放也应出现在列表里。
    all_rows = await client.get("/api/admin/membership/redemptions")
    assert all_rows.status_code == 200
    assert any(
        item["app_user_id"] == str(user.id) for item in all_rows.json()["items"]
    )
    assert redemptions.status_code == 200

    await _cleanup_codes([UUID(item["id"]) for item in codes])
