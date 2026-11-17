import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminAuditLog, AdminSession, AdminUser
from app.models.app_user import AppUser, AppUserSession
from app.models.focus import FocusSession
from app.models.task import Task

SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class AdminTestContext:
    id: UUID
    csrf_token: str


@dataclass(slots=True)
class AppTestUser:
    id: UUID


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminTestContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"admin-test-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Metrics Admin",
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
        yield AdminTestContext(id=admin_id, csrf_token=csrf_token)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


async def _create_user(
    *,
    created_at: datetime | None = None,
    activity_at: list[datetime] | None = None,
) -> AppTestUser:
    created = created_at or datetime.now(UTC)
    async with SessionLocal() as db:
        user = AppUser(
            email=f"metrics-test-{uuid4().hex}@example.com",
            display_name="Metrics Tester",
            created_at=created,
        )
        db.add(user)
        await db.flush()
        for seen in activity_at or [created]:
            db.add(
                AppUserSession(
                    app_user_id=user.id,
                    refresh_token_hash=secrets.token_hex(32),
                    expires_at=seen + timedelta(days=1),
                    created_at=seen,
                    last_seen_at=seen,
                )
            )
        await db.commit()
        return AppTestUser(id=user.id)


async def _delete_user(user: AppTestUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.execute(delete(AdminAuditLog).where(AdminAuditLog.target_id == str(user.id)))
        await db.commit()


async def _add_completed_task(user: AppTestUser, *, completed_at: datetime) -> None:
    async with SessionLocal() as db:
        db.add(
            Task(
                app_user_id=user.id,
                title="Metrics done task",
                completed_at=completed_at,
            )
        )
        db.add(
            FocusSession(
                app_user_id=user.id,
                minutes=25,
                completed_at=completed_at,
            )
        )
        await db.commit()


async def test_metrics_requires_admin_session(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/admin/metrics")
    assert response.status_code == 401


async def test_metrics_reports_series_and_totals(
    client: httpx.AsyncClient,
    admin: AdminTestContext,
) -> None:
    now = datetime.now(UTC)
    user = await _create_user(created_at=now - timedelta(days=2))
    try:
        await _add_completed_task(user, completed_at=now)

        response = await client.get("/api/admin/metrics", params={"days": 7})
        assert response.status_code == 200, response.text
        body = response.json()

        assert body["range"]["days"] == 7
        assert body["range"]["timezone"] == "Asia/Shanghai"
        assert body["range"]["end"] == datetime.now(SHANGHAI).date().isoformat()
        assert len(body["daily"]) == 7
        assert body["daily"][-1]["date"] == body["range"]["end"]

        totals = body["totals"]
        assert totals["users_total"] >= 1
        assert totals["new_users"] >= 1
        assert totals["dau"] >= 1
        assert totals["wau"] >= 1
        assert totals["mau"] >= 1
        assert totals["tasks_completed"] >= 1
        assert totals["focus_sessions"] >= 1
        assert totals["focus_minutes"] >= 25

        today = body["daily"][-1]
        assert today["new_users"] >= 0
        assert today["active_users"] >= 1
        assert today["tasks_completed"] >= 1
        assert today["focus_minutes"] >= 25

        assert set(body["retention"]) == {"d1", "d7", "d30"}
        assert all(key in body["cohorts"][0] for key in ("date", "size", "d1", "d7", "d30"))
    finally:
        await _delete_user(user)


async def test_metrics_retention_uses_registration_cohorts(
    client: httpx.AsyncClient,
    admin: AdminTestContext,
) -> None:
    now = datetime.now(UTC)
    cohort_day = now - timedelta(days=8)
    user = await _create_user(
        created_at=cohort_day,
        activity_at=[cohort_day, now - timedelta(days=1)],
    )
    try:
        response = await client.get("/api/admin/metrics", params={"days": 14})
        assert response.status_code == 200, response.text
        body = response.json()

        cohorts = {row["date"]: row for row in body["cohorts"]}
        cohort = cohorts.get(cohort_day.astimezone(SHANGHAI).date().isoformat())
        assert cohort is not None
        assert cohort["size"] >= 1
        assert cohort["d1"] is not None
        assert cohort["d7"] >= 1
        assert cohort["d30"] is None

        assert body["retention"]["d7"]["eligible"] >= 1
        assert body["retention"]["d7"]["retained"] >= 1
        assert body["retention"]["d7"]["rate"] > 0
        assert body["retention"]["d30"]["rate"] is None
    finally:
        await _delete_user(user)


async def test_disable_user_revokes_sessions_and_writes_audit(
    client: httpx.AsyncClient,
    admin: AdminTestContext,
) -> None:
    user = await _create_user()
    try:
        response = await client.patch(
            f"/api/admin/app-users/{user.id}",
            json={"status": "disabled"},
            headers={"x-csrf-token": admin.csrf_token},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "disabled"
        assert body["active_sessions"] == 0

        async with SessionLocal() as db:
            audit = (
                await db.execute(
                    select(AdminAuditLog).where(
                        AdminAuditLog.target_id == str(user.id),
                        AdminAuditLog.action == "app_user.disabled",
                    )
                )
            ).scalar_one()
            assert audit.admin_user_id == admin.id
            assert audit.after == {"status": "disabled"}
    finally:
        await _delete_user(user)
