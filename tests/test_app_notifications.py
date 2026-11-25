import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete, func, select

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.habit import Habit
from app.models.membership import AppUserMembership
from app.models.notification import Notification
from app.services.reminders import (
    process_due_briefs,
    process_due_habit_reminders,
    process_due_reminders,
)


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class NotifyUser:
    id: UUID
    email: str
    headers: dict[str, str]


async def _create_user() -> NotifyUser:
    async with SessionLocal() as db:
        email = f"notify-{uuid4().hex}@example.com"
        user = AppUser(email=email, display_name="通知测试")
        db.add(user)
        await db.flush()
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        db.add(
            AppUserMembership(
                app_user_id=user.id,
                plan="pro",
                source="manual",
                expires_at=datetime.now(UTC) + timedelta(days=365),
            )
        )
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return NotifyUser(
            id=user.id,
            email=email,
            headers={"Authorization": f"Bearer {token}"},
        )


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[NotifyUser]]]:
    created: list[NotifyUser] = []

    async def factory() -> NotifyUser:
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


@pytest.fixture(autouse=True)
def sent_emails(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    sent: list[dict] = []

    async def fake_send(config, *, to, subject, text_body, html_body=None):  # noqa: ANN001
        sent.append({"to": list(to), "subject": subject})

    monkeypatch.setattr("app.api.app_sharing.send_email", fake_send)
    return sent


async def _create_project(
    client: httpx.AsyncClient, headers: dict[str, str], name: str = "通知项目"
) -> dict:
    response = await client.post("/api/app/projects", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


async def _invite(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    project_id: str,
    email: str,
) -> dict:
    response = await client.post(
        f"/api/app/projects/{project_id}/invitations",
        headers=headers,
        json={"email": email, "role": "editor"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _accept(client: httpx.AsyncClient, headers: dict[str, str], invitation_id: str) -> None:
    response = await client.post(f"/api/app/invitations/{invitation_id}/accept", headers=headers)
    assert response.status_code == 204, response.text


async def _notifications(client: httpx.AsyncClient, headers: dict[str, str]) -> list[dict]:
    response = await client.get("/api/app/notifications", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _kind(items: list[dict], kind: str) -> list[dict]:
    return [item for item in items if item["kind"] == kind]


async def _add_profile(
    user_id: UUID,
    *,
    timezone: str = "Asia/Shanghai",
    project_activity_enabled: bool = True,
    assigned_to_me_enabled: bool = True,
    habit_reminders_enabled: bool = True,
    quiet_hours_enabled: bool = True,
    quiet_hours_start: time = time(22, 0),
    quiet_hours_end: time = time(8, 0),
    morning_brief_enabled: bool = True,
    morning_brief_time: time = time(7, 45),
    evening_review_enabled: bool = False,
    evening_review_time: time = time(18, 30),
) -> None:
    async with SessionLocal() as db:
        db.add(
            AppUserProfile(
                app_user_id=user_id,
                age=30,
                gender="undisclosed",
                focus_areas=[],
                work_start=time(9, 0),
                work_end=time(18, 0),
                energy_peak="morning",
                timezone=timezone,
                notifications_opt_in=True,
                project_activity_enabled=project_activity_enabled,
                assigned_to_me_enabled=assigned_to_me_enabled,
                habit_reminders_enabled=habit_reminders_enabled,
                quiet_hours_enabled=quiet_hours_enabled,
                quiet_hours_start=quiet_hours_start,
                quiet_hours_end=quiet_hours_end,
                morning_brief_enabled=morning_brief_enabled,
                morning_brief_time=morning_brief_time,
                evening_review_enabled=evening_review_enabled,
                evening_review_time=evening_review_time,
                onboarding_completed_at=datetime.now(UTC),
            )
        )
        await db.commit()


async def _add_habit(user_id: UUID, name: str, reminder_time: time) -> UUID:
    async with SessionLocal() as db:
        habit = Habit(
            app_user_id=user_id,
            name=name,
            icon="water",
            section="morning",
            cadence="every_day",
            goal=0,
            unit="none",
            reminder_time=reminder_time,
        )
        db.add(habit)
        await db.commit()
        return habit.id


async def test_sharing_events_notify_both_sides(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    owner = await make_user()
    invitee = await make_user()
    project = await _create_project(client, owner.headers)
    invitation = await _invite(client, owner.headers, project["id"], invitee.email)

    invitee_items = _kind(await _notifications(client, invitee.headers), "project_invitation")
    assert len(invitee_items) == 1
    assert invitee_items[0]["data"]["project_id"] == project["id"]
    assert invitee_items[0]["data"]["invitation_id"] == invitation["id"]

    await _accept(client, invitee.headers, invitation["id"])
    owner_items = _kind(await _notifications(client, owner.headers), "invitation_accepted")
    assert len(owner_items) == 1
    assert owner_items[0]["data"]["project_id"] == project["id"]

    response = await client.delete(
        f"/api/app/projects/{project['id']}/members/{invitee.id}",
        headers=owner.headers,
    )
    assert response.status_code == 204, response.text
    removed = _kind(await _notifications(client, invitee.headers), "member_removed")
    assert len(removed) == 1
    assert removed[0]["data"]["project_id"] == project["id"]


async def test_task_assignment_notification_respects_preference(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    owner = await make_user()
    invitee = await make_user()
    project = await _create_project(client, owner.headers)
    invitation = await _invite(client, owner.headers, project["id"], invitee.email)
    await _accept(client, invitee.headers, invitation["id"])

    response = await client.post(
        "/api/app/tasks",
        headers=owner.headers,
        json={
            "title": "整理项目资料",
            "project_id": project["id"],
            "assignee_user_id": str(invitee.id),
        },
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]

    assigned = _kind(await _notifications(client, invitee.headers), "task_assigned")
    assert len(assigned) == 1
    assert assigned[0]["task_id"] == task_id
    assert assigned[0]["data"]["project_id"] == project["id"]

    await _add_profile(invitee.id, assigned_to_me_enabled=False)
    response = await client.post(
        "/api/app/tasks",
        headers=owner.headers,
        json={
            "title": "不应通知的任务",
            "project_id": project["id"],
            "assignee_user_id": str(invitee.id),
        },
    )
    assert response.status_code == 201, response.text
    assigned = _kind(await _notifications(client, invitee.headers), "task_assigned")
    assert len(assigned) == 1


async def test_habit_reminder_scheduler_creates_and_dedupes(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id, quiet_hours_enabled=False)
    zone = ZoneInfo("Asia/Shanghai")
    now = datetime.now(UTC)
    reminder = (now.astimezone(zone) - timedelta(minutes=5)).time().replace(second=0, microsecond=0)
    habit_id = await _add_habit(user.id, "喝水", reminder)

    async def own_notifications() -> list[Notification]:
        async with SessionLocal() as db:
            return list(
                (
                    await db.scalars(
                        select(Notification).where(Notification.app_user_id == user.id)
                    )
                ).all()
            )

    await process_due_habit_reminders(now=now)
    items = await own_notifications()
    assert len(items) == 1
    assert items[0].kind == "habit_reminder"
    assert items[0].data["habit_id"] == str(habit_id)

    await process_due_habit_reminders(now=now)
    assert len(await own_notifications()) == 1

    disabled_habit = await _add_habit(user.id, "拉伸", reminder)
    async with SessionLocal() as db:
        profile = await db.get(AppUserProfile, user.id)
        assert profile is not None
        profile.habit_reminders_enabled = False
        await db.commit()
    await process_due_habit_reminders(now=now)
    async with SessionLocal() as db:
        count = await db.scalar(
            select(func.count(Notification.id)).where(
                Notification.app_user_id == user.id,
                Notification.data["habit_id"].astext == str(disabled_habit),
            )
        )
    assert count == 0


async def test_notification_preferences_update(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id)

    response = await client.patch(
        "/api/app/profile/notifications",
        headers=user.headers,
        json={"habit_reminders_enabled": False, "project_activity_enabled": False},
    )
    assert response.status_code == 200, response.text
    profile = response.json()["profile"]
    assert profile["habit_reminders_enabled"] is False
    assert profile["project_activity_enabled"] is False
    assert profile["task_reminders_enabled"] is True

    empty = await client.patch("/api/app/profile/notifications", headers=user.headers, json={})
    assert empty.status_code == 422


async def test_notification_preferences_roundtrip_extended(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id)

    response = await client.patch(
        "/api/app/profile/notifications",
        headers=user.headers,
        json={
            "mentions_enabled": False,
            "comments_enabled": True,
            "assigned_to_me_enabled": False,
            "quiet_hours_enabled": False,
            "quiet_hours_start": "23:00",
            "quiet_hours_end": "07:30",
            "morning_brief_enabled": False,
            "morning_brief_time": "08:10",
            "evening_review_enabled": True,
            "evening_review_time": "21:00",
        },
    )
    assert response.status_code == 200, response.text
    profile = response.json()["profile"]
    assert profile["mentions_enabled"] is False
    assert profile["comments_enabled"] is True
    assert profile["assigned_to_me_enabled"] is False
    assert profile["quiet_hours_enabled"] is False
    assert profile["quiet_hours_start"] == "23:00"
    assert profile["quiet_hours_end"] == "07:30"
    assert profile["morning_brief_enabled"] is False
    assert profile["morning_brief_time"] == "08:10"
    assert profile["evening_review_enabled"] is True
    assert profile["evening_review_time"] == "21:00"

    conflict = await client.patch(
        "/api/app/profile/notifications",
        headers=user.headers,
        json={"quiet_hours_start": "09:00", "quiet_hours_end": "09:00"},
    )
    assert conflict.status_code == 422


async def test_recurring_reminders_use_occurrence_state_and_timezone(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    zone = ZoneInfo("Pacific/Kiritimati")
    await _add_profile(user.id, timezone=zone.key, quiet_hours_enabled=False)
    today = datetime.combine(datetime.now(UTC).date(), time(0), tzinfo=zone).date()

    async def create_recurring(title: str) -> str:
        response = await client.post(
            "/api/app/tasks",
            headers=user.headers,
            json={
                "title": title,
                "scheduled_on": today.isoformat(),
                "scheduled_time": "09:00",
                "reminder": "at_time",
                "repeat_kind": "daily",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    done_id = await create_recurring("今天已完成")
    open_id = await create_recurring("今天待完成")
    completed = await client.patch(
        f"/api/app/tasks/{done_id}",
        headers=user.headers,
        json={"done": True, "on": today.isoformat()},
    )
    assert completed.status_code == 200, completed.text

    async def reminder_task_ids() -> set[str]:
        async with SessionLocal() as db:
            rows = (
                await db.scalars(
                    select(Notification).where(
                        Notification.app_user_id == user.id,
                        Notification.kind == "task_reminder",
                    )
                )
            ).all()
            return {str(item.task_id) for item in rows if item.task_id is not None}

    now = datetime.combine(today, time(9, 5), tzinfo=zone).astimezone(UTC)
    await process_due_reminders(now=now)
    assert await reminder_task_ids() == {open_id}
    await process_due_reminders(now=now)
    assert await reminder_task_ids() == {open_id}

    tomorrow = datetime.combine(today + timedelta(days=1), time(9, 5), tzinfo=zone)
    await process_due_reminders(now=tomorrow.astimezone(UTC))
    assert await reminder_task_ids() == {done_id, open_id}


async def test_task_reminder_respects_quiet_hours(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id)
    zone = ZoneInfo("Asia/Shanghai")
    tomorrow = datetime.now(zone).date() + timedelta(days=1)

    response = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "夜间提醒",
            "scheduled_on": tomorrow.isoformat(),
            "scheduled_time": "23:00",
            "reminder": "at_time",
        },
    )
    assert response.status_code == 201, response.text
    remind_at = datetime.fromisoformat(response.json()["remind_at"])
    expected = datetime.combine(tomorrow + timedelta(days=1), time(8, 0), tzinfo=zone)
    assert remind_at == expected.astimezone(UTC)

    toggled = await client.patch(
        "/api/app/profile/notifications",
        headers=user.headers,
        json={"quiet_hours_enabled": False},
    )
    assert toggled.status_code == 200, toggled.text
    task_id = response.json()["id"]
    task = await client.get(f"/api/app/tasks/{task_id}", headers=user.headers)
    assert task.status_code == 200, task.text
    remind_at = datetime.fromisoformat(task.json()["remind_at"])
    assert remind_at == datetime.combine(tomorrow, time(23, 0), tzinfo=zone).astimezone(UTC)


async def test_task_reminder_clamps_past_advance_to_scheduled_time(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    zone = ZoneInfo("Asia/Shanghai")
    target = (datetime.now(zone) + timedelta(minutes=5)).replace(second=0, microsecond=0)

    response = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "五分钟后的提醒",
            "scheduled_on": target.date().isoformat(),
            "scheduled_time": target.strftime("%H:%M"),
            "reminder": "ten_minutes_before",
        },
    )
    assert response.status_code == 201, response.text
    remind_at = datetime.fromisoformat(response.json()["remind_at"])
    assert remind_at == target.astimezone(UTC)


async def test_habit_reminder_respects_quiet_hours(
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id)
    zone = ZoneInfo("Asia/Shanghai")
    habit_id = await _add_habit(user.id, "睡前拉伸", time(23, 0))
    quiet_moment = datetime.combine(
        datetime.now(zone).date() + timedelta(days=1), time(23, 0), tzinfo=zone
    )
    await process_due_habit_reminders(now=quiet_moment.astimezone(UTC))
    async with SessionLocal() as db:
        assert (
            await db.scalar(
                select(func.count(Notification.id)).where(
                    Notification.app_user_id == user.id,
                    Notification.data["habit_id"].astext == str(habit_id),
                )
            )
        ) == 0

    after_quiet = quiet_moment + timedelta(hours=9)
    await process_due_habit_reminders(now=after_quiet.astimezone(UTC))
    async with SessionLocal() as db:
        items = list(
            (
                await db.scalars(select(Notification).where(Notification.app_user_id == user.id))
            ).all()
        )
    assert len(items) == 1
    assert items[0].kind == "habit_reminder"


async def test_morning_brief_counts_recurring_and_span_occurrences(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id, morning_brief_time=time(7, 45))
    zone = ZoneInfo("Asia/Shanghai")
    today = datetime.now(zone).date()
    yesterday = today - timedelta(days=1)
    recurring = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "每日重复",
            "scheduled_on": yesterday.isoformat(),
            "repeat_kind": "daily",
        },
    )
    assert recurring.status_code == 201, recurring.text
    span = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "跨日区间",
            "scheduled_on": yesterday.isoformat(),
            "end_on": (today + timedelta(days=1)).isoformat(),
            "reminder": "none",
        },
    )
    assert span.status_code == 201, span.text
    completed = await client.patch(
        f"/api/app/tasks/{recurring.json()['id']}",
        headers=user.headers,
        json={"done": True, "on": today.isoformat()},
    )
    assert completed.status_code == 200, completed.text

    moment = datetime.combine(today, time(7, 45), tzinfo=zone) + timedelta(seconds=30)
    await process_due_briefs(now=moment.astimezone(UTC))
    async with SessionLocal() as db:
        item = await db.scalar(
            select(Notification).where(
                Notification.app_user_id == user.id,
                Notification.kind == "morning_brief",
            )
        )
    assert item is not None
    assert "1 项待办，已完成 1 项" in item.body


async def test_morning_brief_scheduler_creates_and_dedupes(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[NotifyUser]],
) -> None:
    user = await make_user()
    await _add_profile(user.id, morning_brief_time=time(7, 45))
    zone = ZoneInfo("Asia/Shanghai")
    today = datetime.now(zone).date()
    response = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "写周报", "scheduled_on": today.isoformat()},
    )
    assert response.status_code == 201, response.text

    moment = datetime.combine(today, time(7, 45), tzinfo=zone) + timedelta(seconds=30)
    await process_due_briefs(now=moment.astimezone(UTC))
    await process_due_briefs(now=moment.astimezone(UTC))

    async with SessionLocal() as db:
        items = list(
            (
                await db.scalars(select(Notification).where(Notification.app_user_id == user.id))
            ).all()
        )
    assert len(items) == 1
    assert items[0].kind == "morning_brief"
    assert items[0].title == "今日简报"
    assert "1 项待办" in items[0].body
