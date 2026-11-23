import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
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
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.assistant import AssistantUsage
from app.models.feedback import AppFeedback
from app.models.focus import FocusSession
from app.models.habit import Habit, HabitCheckIn
from app.models.task import Task


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class AdminContext:
    id: UUID
    csrf_token: str


@dataclass(slots=True)
class SeededUser:
    id: UUID
    feedback_id: UUID


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"ops-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Ops Admin",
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


async def _seed_user() -> SeededUser:
    now = datetime.now(UTC)
    async with SessionLocal() as db:
        user = AppUser(
            email=f"ops-user-{uuid4().hex}@example.com",
            display_name=f"运营用户{uuid4().hex[:6]}",
            last_login_at=now,
        )
        db.add(user)
        await db.flush()
        db.add(
            AppUserProfile(
                app_user_id=user.id,
                age=29,
                gender="female",
                work_start=time(9),
                work_end=time(18),
                onboarding_completed_at=now,
            )
        )
        db.add(
            AppUserSession(
                app_user_id=user.id,
                refresh_token_hash=secrets.token_hex(32),
                expires_at=now + timedelta(days=1),
                device_name="Xiaomi 25019PNF3C",
                ip="203.0.113.9",
            )
        )
        done = Task(
            app_user_id=user.id,
            title="已完成任务",
            completed_at=now,
            created_at=now - timedelta(hours=2),
        )
        open_task = Task(
            app_user_id=user.id,
            title="未完成任务",
            created_at=now - timedelta(hours=1),
        )
        habit = Habit(app_user_id=user.id, name="喝水", icon="water")
        db.add_all([done, open_task, habit])
        await db.flush()
        db.add(
            HabitCheckIn(
                habit_id=habit.id,
                app_user_id=user.id,
                local_date=date.today(),
                value=1,
                done=True,
            )
        )
        db.add(
            FocusSession(app_user_id=user.id, minutes=25, completed_at=now)
        )
        db.add(
            AssistantUsage(
                app_user_id=user.id,
                kind="chat",
                source="deepseek",
                model="deepseek-chat",
                prompt_tokens=120,
                completion_tokens=80,
                duration_ms=900,
                created_at=now,
            )
        )
        feedback = AppFeedback(
            app_user_id=user.id,
            category="bug",
            content="导出按钮点击无反应",
            contact="wx-ops",
            page="insights",
            platform="android",
        )
        db.add(feedback)
        await db.commit()
        return SeededUser(id=user.id, feedback_id=feedback.id)


async def _cleanup(user: SeededUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.execute(
            delete(AdminAuditLog).where(
                AdminAuditLog.target_id.in_([str(user.id), str(user.feedback_id)])
            )
        )
        await db.commit()


async def test_feedback_ticket_flow(
    client: httpx.AsyncClient,
    admin: AdminContext,
) -> None:
    user = await _seed_user()
    try:
        listing = await client.get("/api/admin/feedback", params={"status": "open"})
        assert listing.status_code == 200, listing.text
        body = listing.json()
        item = next(row for row in body["items"] if row["id"] == str(user.feedback_id))
        assert item["user_display_name"] is not None
        assert body["counts"]["open"] >= 1

        detail = await client.get(f"/api/admin/feedback/{user.feedback_id}")
        assert detail.status_code == 200
        assert detail.json()["content"] == "导出按钮点击无反应"

        updated = await client.patch(
            f"/api/admin/feedback/{user.feedback_id}",
            headers={"x-csrf-token": admin.csrf_token},
            json={"status": "resolved", "admin_note": "已修复，下个版本发布"},
        )
        assert updated.status_code == 200, updated.text
        payload = updated.json()
        assert payload["status"] == "resolved"
        assert payload["admin_note"] == "已修复，下个版本发布"
        assert payload["resolved_at"] is not None

        audit = await client.get(
            "/api/admin/audit-logs",
            params={"action": "app_feedback", "target_id": str(user.feedback_id)},
        )
        assert audit.status_code == 200
        assert audit.json()["total"] == 1

        export = await client.get(
            "/api/admin/audit-logs/export",
            params={"action": "app_feedback", "target_id": str(user.feedback_id)},
        )
        assert export.status_code == 200
        assert export.headers["content-type"].startswith("text/csv")
        assert "app_feedback.updated" in export.text
    finally:
        await _cleanup(user)


async def test_user_detail_aggregates(
    client: httpx.AsyncClient,
    admin: AdminContext,
) -> None:
    user = await _seed_user()
    try:
        response = await client.get(f"/api/admin/app-users/{user.id}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["profile"]["onboarding_completed_at"] is not None
        stats = body["stats"]
        assert stats["tasks_total"] == 2
        assert stats["tasks_open"] == 1
        assert stats["tasks_completed"] == 1
        assert stats["habits_active"] == 1
        assert stats["habit_checkins_30d"] == 1
        assert stats["focus_sessions_30d"] == 1
        assert stats["focus_minutes_30d"] == 25
        assert stats["feedback_total"] == 1
        assert stats["assistant_calls_30d"] == 1
        assert body["recent_sessions"][0]["device_name"] == "小米15 Ultra"
        assert body["recent_feedback"][0]["id"] == str(user.feedback_id)
    finally:
        await _cleanup(user)


async def test_activation_funnel(
    client: httpx.AsyncClient,
    admin: AdminContext,
) -> None:
    user = await _seed_user()
    try:
        response = await client.get("/api/admin/metrics/funnel", params={"days": 7})
        assert response.status_code == 200, response.text
        body = response.json()
        steps = {step["key"]: step for step in body["steps"]}
        assert steps["signup"]["count"] >= 1
        assert steps["onboarding"]["count"] >= 1
        assert steps["first_task"]["count"] >= 1
        assert steps["first_completion"]["count"] >= 1
        assert steps["first_focus"]["count"] >= 1
        assert steps["assistant_used"]["count"] >= 1
        assert steps["onboarding"]["rate"] is not None
        assert body["daily"][-1]["date"] == body["range"]["end"]
    finally:
        await _cleanup(user)


async def test_assistant_usage_metrics(
    client: httpx.AsyncClient,
    admin: AdminContext,
) -> None:
    user = await _seed_user()
    try:
        response = await client.get("/api/admin/assistant-usage", params={"days": 7})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["totals"]["calls"] >= 1
        assert body["totals"]["deepseek_calls"] >= 1
        assert body["daily"][-1]["date"] == body["range"]["end"]
        kinds = {row["kind"]: row for row in body["by_kind"]}
        assert kinds["chat"]["calls"] >= 1
        assert any(row["app_user_id"] == str(user.id) for row in body["top_users"])
    finally:
        await _cleanup(user)


async def test_audit_filters_and_export_header(
    client: httpx.AsyncClient,
    admin: AdminContext,
) -> None:
    user = await _seed_user()
    try:
        await client.patch(
            f"/api/admin/feedback/{user.feedback_id}",
            headers={"x-csrf-token": admin.csrf_token},
            json={"status": "in_progress", "admin_note": "处理中"},
        )
        filtered = await client.get(
            "/api/admin/audit-logs",
            params={
                "admin_user_id": str(admin.id),
                "target_type": "app_feedback",
                "start": date.today().isoformat(),
                "end": date.today().isoformat(),
            },
        )
        assert filtered.status_code == 200
        assert filtered.json()["total"] >= 1

        export = await client.get(
            "/api/admin/audit-logs/export",
            params={"target_type": "app_feedback", "action": "app_feedback.updated"},
        )
        assert export.status_code == 200
        assert export.text.startswith("\ufeff")
        assert "时间,管理员,操作" in export.text
    finally:
        await _cleanup(user)
