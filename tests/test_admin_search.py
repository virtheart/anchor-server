from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminAuditLog, AdminSession, AdminUser


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class AdminContext:
    id: UUID
    csrf_token: str


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"search-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Search Admin",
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
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield AdminContext(id=admin_id, csrf_token=csrf_token)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


async def test_search_status_and_reindex(
    client: httpx.AsyncClient, admin: AdminContext
) -> None:
    status_response = await client.get("/api/admin/search/status")
    assert status_response.status_code == 200, status_response.text
    status = status_response.json()
    assert status["meilisearch"]["ok"] is True
    assert status["queue"]["ok"] is True

    response = await client.post(
        "/api/admin/search/reindex",
        headers={"x-csrf-token": admin.csrf_token},
        json={"mode": "sync"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "sync"
    assert body["queued"] is False
    assert body["tasks"] >= 0
    assert body["projects"] >= 0

    async with SessionLocal() as db:
        logs = (
            await db.execute(
                AdminAuditLog.__table__.select().where(
                    AdminAuditLog.action == "search.reindex",
                    AdminAuditLog.admin_user_id == admin.id,
                )
            )
        ).all()
    assert len(logs) == 1
