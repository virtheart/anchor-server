from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.db import SessionLocal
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


async def _make_admin(client: httpx.AsyncClient, role: str) -> AdminContext:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin = AdminUser(
            email=f"accounts-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name=f"{role} admin",
            role=role,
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
    return AdminContext(id=admin_id, csrf_token=csrf_token)


@pytest.fixture
async def superadmin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    context = await _make_admin(client, "superadmin")
    try:
        yield context
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == context.id))
            await db.commit()


async def test_superadmin_manages_admin_accounts(
    client: httpx.AsyncClient,
    superadmin: AdminContext,
) -> None:
    listing = await client.get("/api/admin/admins")
    assert listing.status_code == 200, listing.text
    assert any(item["id"] == str(superadmin.id) for item in listing.json()["items"])

    email = f"created-{uuid4().hex}@example.com"
    created = await client.post(
        "/api/admin/admins",
        headers={"x-csrf-token": superadmin.csrf_token},
        json={
            "email": email,
            "display_name": "运营同事",
            "password": "InitialPass!2026",
            "role": "analyst",
        },
    )
    assert created.status_code == 201, created.text
    created_id = created.json()["id"]
    assert created.json()["status"] == "active"

    updated = await client.patch(
        f"/api/admin/admins/{created_id}",
        headers={"x-csrf-token": superadmin.csrf_token},
        json={"role": "admin", "display_name": "运营负责人"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["role"] == "admin"
    assert updated.json()["display_name"] == "运营负责人"

    reset = await client.post(
        f"/api/admin/admins/{created_id}/password",
        headers={"x-csrf-token": superadmin.csrf_token},
        json={"password": "RotatedPass!2026"},
    )
    assert reset.status_code == 204, reset.text

    disabled = await client.patch(
        f"/api/admin/admins/{created_id}",
        headers={"x-csrf-token": superadmin.csrf_token},
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"

    removed = await client.delete(
        f"/api/admin/admins/{created_id}",
        headers={"x-csrf-token": superadmin.csrf_token},
    )
    assert removed.status_code == 204, removed.text


async def test_admin_cannot_manage_accounts(
    client: httpx.AsyncClient,
    superadmin: AdminContext,
) -> None:
    del superadmin
    context = await _make_admin(client, "admin")
    try:
        response = await client.post(
            "/api/admin/admins",
            headers={"x-csrf-token": context.csrf_token},
            json={
                "email": f"denied-{uuid4().hex}@example.com",
                "display_name": "Denied",
                "password": "Password!2026",
                "role": "admin",
            },
        )
        assert response.status_code == 403
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == context.id))
            await db.commit()


async def test_system_status_reports_dependencies(
    client: httpx.AsyncClient,
    superadmin: AdminContext,
) -> None:
    response = await client.get("/api/admin/system/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body["checks"]) == {
        "postgres",
        "redis",
        "meilisearch",
        "rabbitmq",
        "s3",
    }
    assert "backups" in body
    assert "queue" in body
