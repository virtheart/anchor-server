import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.focus import FocusSession
from app.models.task import Task


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class FocusTestUser:
    id: UUID
    headers: dict[str, str]


async def _create_user(timezone: str = "Asia/Shanghai") -> FocusTestUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"focus-test-{uuid4().hex}@example.com",
            display_name="Focus Tester",
        )
        db.add(user)
        await db.flush()
        db.add(
            AppUserProfile(
                app_user_id=user.id,
                age=28,
                gender="other",
                focus_areas=["work"],
                work_start=time(9),
                work_end=time(18),
                energy_peak="morning",
                timezone=timezone,
                notifications_opt_in=True,
                task_reminders_enabled=True,
                onboarding_completed_at=datetime.now(UTC),
            )
        )
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return FocusTestUser(id=user.id, headers={"Authorization": f"Bearer {token}"})


async def _delete_user(user: FocusTestUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.commit()


@pytest.fixture
async def user() -> AsyncIterator[FocusTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


@pytest.fixture
async def other_user() -> AsyncIterator[FocusTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


async def _create_task(
    client: httpx.AsyncClient, headers: dict[str, str], title: str
) -> UUID:
    response = await client.post(
        "/api/app/tasks", headers=headers, json={"title": title, "priority": 4}
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


async def _complete(task_id: UUID, moment: datetime) -> None:
    async with SessionLocal() as db:
        task = await db.get(Task, task_id)
        assert task is not None
        task.completed_at = moment.astimezone(UTC)
        await db.commit()


async def _insert_session(
    user_id: UUID,
    minutes: int,
    moment: datetime,
    *,
    task_id: UUID | None = None,
) -> None:
    async with SessionLocal() as db:
        db.add(
            FocusSession(
                app_user_id=user_id,
                task_id=task_id,
                minutes=minutes,
                completed_at=moment.astimezone(UTC),
            )
        )
        await db.commit()


def _local(day_offset: int, hour: int, minute: int = 0) -> datetime:
    zone = ZoneInfo("Asia/Shanghai")
    now = datetime.now(UTC).astimezone(zone)
    day = now.date() + timedelta(days=day_offset)
    return datetime.combine(day, time(hour, minute), tzinfo=zone)


async def _summary(client: httpx.AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.get("/api/app/focus/summary", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def test_summary_requires_auth_and_starts_empty(
    client: httpx.AsyncClient, user: FocusTestUser
) -> None:
    response = await client.get("/api/app/focus/summary")
    assert response.status_code == 401

    data = await _summary(client, user.headers)
    assert data == {
        "timezone": "Asia/Shanghai",
        "tasks_done": 0,
        "day_streak": 0,
        "focus_minutes_today": 0,
        "focus_minutes_total": 0,
        "focus_sessions_total": 0,
        "today_sessions": [],
    }


async def test_record_session_updates_today_and_totals(
    client: httpx.AsyncClient, user: FocusTestUser, other_user: FocusTestUser
) -> None:
    task_id = await _create_task(client, user.headers, "写周报")

    response = await client.post(
        "/api/app/focus/sessions",
        headers=user.headers,
        json={"task_id": str(task_id), "minutes": 25},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["session"]["task_id"] == str(task_id)
    assert body["session"]["minutes"] == 25
    assert body["summary"]["focus_minutes_today"] == 25
    assert body["summary"]["focus_minutes_total"] == 25
    assert body["summary"]["focus_sessions_total"] == 1
    assert [item["minutes"] for item in body["summary"]["today_sessions"]] == [25]

    response = await client.post(
        "/api/app/focus/sessions", headers=user.headers, json={"minutes": 15}
    )
    assert response.status_code == 201, response.text
    assert response.json()["summary"]["focus_minutes_today"] == 40
    assert response.json()["summary"]["focus_minutes_total"] == 40
    assert response.json()["summary"]["focus_sessions_total"] == 2

    # 别人的任务不能挂到当前账号的会话上。
    response = await client.post(
        "/api/app/focus/sessions",
        headers=user.headers,
        json={"task_id": str(uuid4()), "minutes": 10},
    )
    assert response.status_code == 404

    foreign_task = await _create_task(client, other_user.headers, "别人的任务")
    response = await client.post(
        "/api/app/focus/sessions",
        headers=user.headers,
        json={"task_id": str(foreign_task), "minutes": 10},
    )
    assert response.status_code == 404

    for minutes in (0, 241):
        response = await client.post(
            "/api/app/focus/sessions", headers=user.headers, json={"minutes": minutes}
        )
        assert response.status_code == 422

    other = await _summary(client, other_user.headers)
    assert other["focus_minutes_total"] == 0
    assert other["focus_sessions_total"] == 0


async def test_summary_aggregates_tasks_streak_and_sessions(
    client: httpx.AsyncClient, user: FocusTestUser, other_user: FocusTestUser
) -> None:
    # 连续三天完成任务，其中一条落在本地 00:30（UTC 仍是前一天）。
    await _complete(await _create_task(client, user.headers, "今天"), _local(0, 9))
    await _complete(await _create_task(client, user.headers, "今天凌晨"), _local(0, 0, 30))
    await _complete(await _create_task(client, user.headers, "昨天"), _local(-1, 10))
    await _complete(await _create_task(client, user.headers, "前天"), _local(-2, 10))

    await _insert_session(user.id, 25, _local(0, 8))
    await _insert_session(user.id, 30, _local(-1, 8))
    await _insert_session(user.id, 10, _local(-3, 8))

    # 重新打开、软删除的任务不计入 Tasks done。
    reopened = await _create_task(client, user.headers, "又打开了")
    await _complete(reopened, _local(0, 11))
    response = await client.patch(
        f"/api/app/tasks/{reopened}", headers=user.headers, json={"done": False}
    )
    assert response.status_code == 200, response.text

    removed = await _create_task(client, user.headers, "删掉了")
    await _complete(removed, _local(0, 12))
    response = await client.delete(f"/api/app/tasks/{removed}", headers=user.headers)
    assert response.status_code == 204, response.text

    await _complete(await _create_task(client, other_user.headers, "别人的"), _local(0, 9))

    data = await _summary(client, user.headers)
    assert data["tasks_done"] == 4
    # 今天、昨天、前天、三天前连续；四天前有断档。
    assert data["day_streak"] == 4
    assert data["focus_minutes_today"] == 25
    assert data["focus_minutes_total"] == 65
    assert data["focus_sessions_total"] == 3
    # 只有今天的会话进入今日时间轴数据。
    assert [item["minutes"] for item in data["today_sessions"]] == [25]

    other = await _summary(client, other_user.headers)
    assert other["tasks_done"] == 1
    assert other["day_streak"] == 1


async def test_streak_keeps_yesterday_but_resets_after_gap(
    client: httpx.AsyncClient,
) -> None:
    grace = await _create_user()
    try:
        await _complete(await _create_task(client, grace.headers, "昨天完成"), _local(-1, 9))
        data = await _summary(client, grace.headers)
        assert data["day_streak"] == 1
    finally:
        await _delete_user(grace)

    broken = await _create_user()
    try:
        await _complete(await _create_task(client, broken.headers, "今天完成"), _local(0, 9))
        await _complete(await _create_task(client, broken.headers, "前两天"), _local(-2, 9))
        data = await _summary(client, broken.headers)
        assert data["day_streak"] == 1
    finally:
        await _delete_user(broken)


async def test_deleted_task_keeps_history_and_rejects_new_sessions(
    client: httpx.AsyncClient, user: FocusTestUser
) -> None:
    task_id = await _create_task(client, user.headers, "会删掉的任务")
    response = await client.post(
        "/api/app/focus/sessions",
        headers=user.headers,
        json={"task_id": str(task_id), "minutes": 20},
    )
    assert response.status_code == 201, response.text

    response = await client.delete(f"/api/app/tasks/{task_id}", headers=user.headers)
    assert response.status_code == 204, response.text

    data = await _summary(client, user.headers)
    assert data["focus_minutes_total"] == 20
    assert data["focus_sessions_total"] == 1

    response = await client.post(
        "/api/app/focus/sessions",
        headers=user.headers,
        json={"task_id": str(task_id), "minutes": 20},
    )
    assert response.status_code == 404


@pytest.mark.parametrize("timezone", ["Asia/Shanghai", "Pacific/Kiritimati", "Pacific/Pago_Pago"])
async def test_today_minutes_follow_user_timezone(
    client: httpx.AsyncClient, timezone: str
) -> None:
    created = await _create_user(timezone=timezone)
    try:
        await _insert_session(created.id, 40, datetime.now(UTC))
        data = await _summary(client, created.headers)
        assert data["timezone"] == timezone
        assert data["focus_minutes_today"] == 40
    finally:
        await _delete_user(created)
