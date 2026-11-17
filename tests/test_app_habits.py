import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.habit import Habit, HabitCheckIn

ZONE = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class HabitTestUser:
    id: UUID
    headers: dict[str, str]


async def _create_user(timezone: str = "Asia/Shanghai") -> HabitTestUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"habits-test-{uuid4().hex}@example.com",
            display_name="Habits Tester",
        )
        db.add(user)
        await db.flush()
        db.add(
            AppUserProfile(
                app_user_id=user.id,
                age=28,
                gender="other",
                focus_areas=["health"],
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
        return HabitTestUser(id=user.id, headers={"Authorization": f"Bearer {token}"})


async def _delete_user(user: HabitTestUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.commit()


@pytest.fixture
async def user() -> AsyncIterator[HabitTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


@pytest.fixture
async def other_user() -> AsyncIterator[HabitTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


def _today(zone: ZoneInfo = ZONE) -> date:
    return datetime.now(UTC).astimezone(zone).date()


async def _create_habit(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    **overrides: object,
) -> dict:
    payload: dict[str, object] = {
        "name": "Read",
        "icon": "book",
        "section": "morning",
        "cadence": "every_day",
        "goal": 20,
        "unit": "pages",
        "reminder_time": "21:30:00",
        "on_calendar": False,
    }
    payload.update(overrides)
    response = await client.post("/api/app/habits", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _backdate(user_id: UUID, habit_id: UUID, start: date) -> None:
    async with SessionLocal() as db:
        habit = await db.get(Habit, habit_id)
        assert habit is not None
        habit.created_at = datetime.combine(start, time(8), tzinfo=ZONE).astimezone(UTC)
        await db.commit()


async def _add_check_in(
    user_id: UUID,
    habit_id: UUID,
    day: date,
    *,
    value: int,
    done: bool,
    note: str = "",
) -> None:
    async with SessionLocal() as db:
        db.add(
            HabitCheckIn(
                habit_id=habit_id,
                app_user_id=user_id,
                local_date=day,
                value=value,
                done=done,
                note=note,
            )
        )
        await db.commit()


async def _overview(client: httpx.AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.get("/api/app/habits", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _weekdays_between(start: date, end: date) -> int:
    count = 0
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            count += 1
        cursor += timedelta(days=1)
    return count


async def test_create_and_overview_shape(client: httpx.AsyncClient, user: HabitTestUser) -> None:
    habit = await _create_habit(client, user.headers, name="  Read  ")
    assert habit["name"] == "Read"
    assert habit["goal"] == 20
    assert habit["unit"] == "pages"
    assert habit["progress"] == 0
    assert habit["done"] is False
    assert habit["streak"] == 0
    assert habit["rate"] == 0
    assert habit["reminder_time"] == "21:30:00"
    assert len(habit["heatmap"]) == 35
    assert habit["heatmap"][28 + _today().weekday()] == 3  # today cell
    assert habit["logs"] == []

    overview = await _overview(client, user.headers)
    today = _today()
    assert overview["timezone"] == "Asia/Shanghai"
    assert overview["today"] == today.isoformat()
    assert overview["today_index"] == 28 + today.weekday()
    assert len(overview["week"]) == 7
    assert overview["week"][0]["date"] == (today - timedelta(days=today.weekday())).isoformat()
    assert overview["week"][today.weekday()]["done"] is False
    assert len(overview["habits"]) == 1


async def test_check_in_is_upsert_and_can_be_cleared(
    client: httpx.AsyncClient, user: HabitTestUser
) -> None:
    habit = await _create_habit(client, user.headers)

    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 20, "note": "finished at night"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["progress"] == 20
    assert body["done"] is True
    assert body["streak"] == 1
    assert body["best"] == 1
    assert body["rate"] == 100
    assert body["logs"][0]["local_date"] == _today().isoformat()
    assert body["logs"][0]["note"] == "finished at night"

    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 12},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["progress"] == 12
    assert body["done"] is False
    assert body["streak"] == 0
    assert body["rate"] == 0

    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 0, "note": ""},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["progress"] == 0
    assert body["done"] is False
    assert body["logs"] == []
    assert body["heatmap"][28 + _today().weekday()] == 3

    week = await _overview(client, user.headers)
    assert week["week"][_today().weekday()]["done"] is False


async def test_boolean_toggle_and_validation(
    client: httpx.AsyncClient, user: HabitTestUser
) -> None:
    habit = await _create_habit(
        client, user.headers, name="No screens", icon="sleep", goal=0, unit="none"
    )
    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 1},
    )
    assert response.status_code == 200, response.text
    assert response.json()["done"] is True

    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 2},
    )
    assert response.status_code == 422

    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 0},
    )
    assert response.status_code == 200, response.text
    assert response.json()["done"] is False

    response = await client.post(
        "/api/app/habits",
        headers=user.headers,
        json={
            "name": "Bad",
            "icon": "book",
            "goal": 0,
            "unit": "glasses",
        },
    )
    assert response.status_code == 422

    response = await client.post(
        "/api/app/habits",
        headers=user.headers,
        json={
            "name": "Bad",
            "icon": "book",
            "goal": 8,
            "unit": "none",
        },
    )
    assert response.status_code == 422

    response = await client.post(
        "/api/app/habits",
        headers=user.headers,
        json={"name": "Bad", "icon": "not-an-icon"},
    )
    assert response.status_code == 422


async def test_streak_best_and_rate_daily(client: httpx.AsyncClient, user: HabitTestUser) -> None:
    habit = await _create_habit(client, user.headers)
    today = _today()
    start = today - timedelta(days=4)
    await _backdate(user.id, UUID(habit["id"]), start)
    for offset, done in ((4, True), (3, True), (2, False), (1, True)):
        day = today - timedelta(days=offset)
        await _add_check_in(
            user.id,
            UUID(habit["id"]),
            day,
            value=20 if done else 8,
            done=done,
        )

    body = await _overview(client, user.headers)
    view = body["habits"][0]
    assert view["streak"] == 1
    assert view["best"] == 2
    assert view["rate"] == 60  # 3 of 5 elapsed days
    today_index = 28 + today.weekday()
    assert view["heatmap"][today_index - 1] == 2  # yesterday
    assert view["heatmap"][today_index - 2] == 1  # missed two days ago
    assert view["heatmap"][today_index] == 3


async def test_weekday_cadence_skips_weekends(
    client: httpx.AsyncClient, user: HabitTestUser
) -> None:
    habit = await _create_habit(client, user.headers, cadence="weekdays", goal=10, unit="minutes")
    today = _today()
    start = today - timedelta(days=9)
    await _backdate(user.id, UUID(habit["id"]), start)
    cursor = start
    while cursor <= today:
        if cursor.weekday() < 5:
            await _add_check_in(
                user.id,
                UUID(habit["id"]),
                cursor,
                value=10,
                done=True,
            )
        cursor += timedelta(days=1)

    body = await _overview(client, user.headers)
    view = body["habits"][0]
    expected = _weekdays_between(start, today)
    assert view["streak"] == expected
    assert view["best"] == expected
    assert view["rate"] == 100


async def test_three_per_week_rate(client: httpx.AsyncClient, user: HabitTestUser) -> None:
    habit = await _create_habit(
        client, user.headers, cadence="three_per_week", goal=30, unit="minutes"
    )
    today = _today()
    start = today - timedelta(days=7)
    await _backdate(user.id, UUID(habit["id"]), start)
    for day in (start, today - timedelta(days=3), today):
        await _add_check_in(
            user.id,
            UUID(habit["id"]),
            day,
            value=30,
            done=True,
        )

    body = await _overview(client, user.headers)
    view = body["habits"][0]
    assert view["streak"] == 1  # yesterday was missed, strict daily streak
    assert 80 <= view["rate"] <= 90


async def test_stats_ranges_and_delta(client: httpx.AsyncClient, user: HabitTestUser) -> None:
    habit = await _create_habit(client, user.headers)
    today = _today()
    start = today - timedelta(days=8)
    await _backdate(user.id, UUID(habit["id"]), start)
    for day in (today, today - timedelta(days=1), today - timedelta(days=2)):
        await _add_check_in(
            user.id,
            UUID(habit["id"]),
            day,
            value=20,
            done=True,
        )

    response = await client.get("/api/app/habits/stats", headers=user.headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["timezone"] == "Asia/Shanghai"
    assert len(body["week"]["series"]) == 7
    assert len(body["month"]["series"]) == 12
    assert len(body["year"]["series"]) == 12
    assert body["week"]["completion"] == 43  # 3 of 7 days
    assert body["week"]["series"][-1] == 1.0
    assert body["week"]["delta"] == body["week"]["completion"]
    assert body["week"]["series"][-2] == 1.0


async def test_ownership_and_soft_delete(
    client: httpx.AsyncClient, user: HabitTestUser, other_user: HabitTestUser
) -> None:
    habit = await _create_habit(client, user.headers)
    await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=user.headers,
        json={"value": 20},
    )

    response = await client.patch(
        f"/api/app/habits/{habit['id']}",
        headers=other_user.headers,
        json={"name": "Stolen"},
    )
    assert response.status_code == 404
    response = await client.put(
        f"/api/app/habits/{habit['id']}/check-ins/today",
        headers=other_user.headers,
        json={"value": 20},
    )
    assert response.status_code == 404

    response = await client.patch(
        f"/api/app/habits/{habit['id']}",
        headers=user.headers,
        json={"name": "Read more", "cadence": "weekdays", "goal": 24},
    )
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "Read more"
    assert response.json()["goal"] == 24

    response = await client.delete(f"/api/app/habits/{habit['id']}", headers=user.headers)
    assert response.status_code == 204
    assert (await _overview(client, user.headers))["habits"] == []
    response = await client.patch(
        f"/api/app/habits/{habit['id']}",
        headers=user.headers,
        json={"name": "Gone"},
    )
    assert response.status_code == 404

    async with SessionLocal() as db:
        rows = await db.execute(
            select(HabitCheckIn).where(HabitCheckIn.habit_id == UUID(habit["id"]))
        )
        # 软删除保留打卡历史，避免误删后统计凭空变化
        assert len(rows.scalars().all()) == 1


async def test_timezone_today(client: httpx.AsyncClient) -> None:
    user = await _create_user(timezone="Pacific/Kiritimati")
    try:
        await _create_habit(client, user.headers)
        body = await _overview(client, user.headers)
        local_today = datetime.now(UTC).astimezone(ZoneInfo("Pacific/Kiritimati")).date()
        assert body["timezone"] == "Pacific/Kiritimati"
        assert body["today"] == local_today.isoformat()
    finally:
        await _delete_user(user)
