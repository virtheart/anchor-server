from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.redis import redis
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminSession, AdminUser


@dataclass(slots=True)
class AdminContext:
    id: UUID
    csrf_token: str


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin = AdminUser(
            email=f"limits-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Limits Admin",
            role="superadmin",
        )
        db.add(admin)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=admin.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = admin.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield AdminContext(id=admin_id, csrf_token=csrf_token)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


async def _clear_rate_keys() -> None:
    keys = await redis.keys("ratelimit:app:*")
    if keys:
        await redis.delete(*keys)


async def test_app_api_rate_limit(client: httpx.AsyncClient) -> None:
    previous_enabled = settings.rate_limit_enabled
    previous_limit = settings.rate_limit_per_minute
    previous_env = settings.env
    settings.rate_limit_enabled = True
    settings.rate_limit_per_minute = 2
    settings.env = "development"
    await _clear_rate_keys()
    try:
        first = await client.get("/api/app/tasks")
        second = await client.get("/api/app/tasks")
        third = await client.get("/api/app/tasks")
        assert first.status_code == 401
        assert second.status_code == 401
        assert third.status_code == 429
        assert third.json()["detail"] == "请求过于频繁，请稍后再试"
        assert third.headers["retry-after"]
    finally:
        settings.rate_limit_enabled = previous_enabled
        settings.rate_limit_per_minute = previous_limit
        settings.env = previous_env
        await _clear_rate_keys()


async def test_health_and_admin_are_not_rate_limited(
    client: httpx.AsyncClient, admin: AdminContext
) -> None:
    del admin
    previous_limit = settings.rate_limit_per_minute
    settings.rate_limit_per_minute = 1
    await _clear_rate_keys()
    try:
        for _ in range(3):
            response = await client.get("/api/health")
            assert response.status_code == 200
        for _ in range(3):
            response = await client.get("/api/admin/system/alerts")
            assert response.status_code == 200
            assert "active" in response.json()
    finally:
        settings.rate_limit_per_minute = previous_limit
        await _clear_rate_keys()
