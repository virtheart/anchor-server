import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession
from app.models.membership import AppUserMembership
from app.models.sharing import ProjectMember
from app.models.task import Project, Task


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    """Each pytest test gets a fresh event loop; do not reuse asyncpg sockets."""
    yield
    await engine.dispose()


@dataclass(slots=True)
class TaskTestUser:
    id: UUID
    headers: dict[str, str]


async def _create_user() -> TaskTestUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"task-test-{uuid4().hex}@example.com",
            display_name="Task Tester",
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
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return TaskTestUser(
            id=user.id,
            headers={"Authorization": f"Bearer {token}"},
        )


async def _delete_user(user: TaskTestUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.commit()


@pytest.fixture
async def user() -> AsyncIterator[TaskTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


@pytest.fixture
async def other_user() -> AsyncIterator[TaskTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


async def _create_project(client: httpx.AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.post(
        "/api/app/projects",
        headers=headers,
        json={"name": "Q4 Launch", "color": "blue", "icon": "rocket", "default_view": "board"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    **overrides: object,
) -> dict:
    payload: dict[str, object] = {
        "title": "Draft Q4 launch brief",
        "scheduled_on": date.today().isoformat(),
        "scheduled_time": "09:30",
        "duration_minutes": 60,
        "priority": 1,
        "today_group": "top3",
        "labels": ["deep-work", "writing"],
    }
    payload.update(overrides)
    response = await client.post("/api/app/tasks", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def test_project_and_task_crud(client: httpx.AsyncClient, user: TaskTestUser) -> None:
    project = await _create_project(client, user.headers)
    assert project["task_count"] == 0
    assert project["done_count"] == 0
    assert project["member_count"] == 1
    assert [section["name"] for section in project["sections"]] == [
        "Brief",
        "Assets",
        "Comms",
        "Web",
        "Design",
    ]

    task = await _create_task(client, user.headers, project_id=project["id"])
    assert task["project_name"] == "Q4 Launch"
    assert task["project_color"] == "blue"
    assert task["section_name"] == "Brief"
    assert task["triaged"] is False
    assert task["scheduled_time"] == "09:30"
    assert task["subtask_total"] == 0

    listed = await client.get("/api/app/tasks", headers=user.headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [task["id"]]

    filters = await client.get(
        "/api/app/tasks",
        headers=user.headers,
        params={
            "project_id": project["id"],
            "completed": "false",
            "scheduled_on": date.today().isoformat(),
            "untriaged": "true",
        },
    )
    assert filters.status_code == 200
    assert len(filters.json()) == 1

    updated = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"triaged": True, "done": True, "is_highlighted": True},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["triaged"] is True
    assert body["done"] is True
    assert body["completed_at"] is not None
    assert body["is_highlighted"] is True

    reopened = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"done": False},
    )
    assert reopened.status_code == 200
    assert reopened.json()["completed_at"] is None

    scheduled = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"scheduled_on": None},
    )
    assert scheduled.status_code == 200
    assert scheduled.json()["scheduled_on"] is None
    assert scheduled.json()["scheduled_time"] is None

    stats = await client.get("/api/app/projects", headers=user.headers)
    assert stats.status_code == 200
    assert stats.json()["items"][0]["task_count"] == 1
    assert stats.json()["items"][0]["done_count"] == 0

    deleted = await client.delete(f"/api/app/tasks/{task['id']}", headers=user.headers)
    assert deleted.status_code == 204
    assert (await client.get("/api/app/tasks", headers=user.headers)).json() == []
    missing = await client.get(f"/api/app/tasks/{task['id']}", headers=user.headers)
    assert missing.status_code == 404


async def test_highlight_clears_same_day_others(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    first = await _create_task(client, user.headers, title="先设焦点")
    second = await _create_task(client, user.headers, title="再设焦点")

    marked = await client.patch(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        json={"is_highlighted": True},
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["is_highlighted"] is True

    switched = await client.patch(
        f"/api/app/tasks/{second['id']}",
        headers=user.headers,
        json={"is_highlighted": True},
    )
    assert switched.status_code == 200, switched.text

    listed = await client.get("/api/app/tasks", headers=user.headers)
    assert listed.status_code == 200, listed.text
    highlighted = {item["id"] for item in listed.json() if item["is_highlighted"]}
    assert highlighted == {second["id"]}


async def test_list_tasks_keeps_today_top3_when_truncated(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    first = await _create_task(
        client,
        user.headers,
        title="排在前面的普通任务",
        today_group="later",
        scheduled_time="08:00",
    )
    cut = await _create_task(
        client,
        user.headers,
        title="排在截断线外的重点",
        today_group="later",
        scheduled_time="18:00",
    )
    put = await client.put(
        "/api/app/top3",
        headers=user.headers,
        json={"date": today.isoformat(), "task_ids": [cut["id"]]},
    )
    assert put.status_code == 200, put.text

    listed = await client.get("/api/app/tasks", headers=user.headers, params={"limit": 1})
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()] == [first["id"], cut["id"]]


async def test_subtasks_are_replaced_atomically(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    task = await _create_task(client, user.headers)

    first = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={
            "subtasks": [
                {"title": "Collect inputs"},
                {"title": "Write outline", "done": True},
            ]
        },
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["subtask_total"] == 2
    assert body["subtask_done"] == 1
    first_id = body["subtasks"][0]["id"]
    second_id = body["subtasks"][1]["id"]

    replaced = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={
            "subtasks": [
                {"id": first_id, "title": "Collect inputs", "done": True},
                {"title": "Share with reviewer", "done": True},
            ]
        },
    )
    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["subtask_total"] == 2
    assert body["subtask_done"] == 2
    assert {item["id"] for item in body["subtasks"]} != {first_id, second_id}
    assert first_id in {item["id"] for item in body["subtasks"]}

    cleared = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"subtasks": []},
    )
    assert cleared.status_code == 200
    assert cleared.json()["subtask_total"] == 0

    foreign = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"subtasks": [{"id": str(uuid4()), "title": "Unknown"}]},
    )
    assert foreign.status_code == 422


async def test_task_validation(client: httpx.AsyncClient, user: TaskTestUser) -> None:
    time_without_date = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "No date", "scheduled_time": "09:00"},
    )
    assert time_without_date.status_code == 422

    bad_repeat = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "Custom repeat", "repeat_kind": "custom"},
    )
    assert bad_repeat.status_code == 422

    bad_weekday = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "Bad weekday", "repeat_kind": "custom", "repeat_weekdays": [0]},
    )
    assert bad_weekday.status_code == 422

    duplicate_labels = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "Labels", "labels": ["home", "home"]},
    )
    assert duplicate_labels.status_code == 422

    too_long_title = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "x" * 501},
    )
    assert too_long_title.status_code == 422

    repeat = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "Weekdays",
            "scheduled_on": date.today().isoformat(),
            "repeat_kind": "custom",
            "repeat_weekdays": [5, 1, 3],
            "repeat_end": "after_count",
            "repeat_count": 6,
        },
    )
    assert repeat.status_code == 201, repeat.text
    assert repeat.json()["repeat_weekdays"] == [1, 3, 5]
    assert repeat.json()["repeat_count"] == 6
    assert repeat.json()["repeat_end_on"] is None

    no_start = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "No start", "repeat_kind": "daily"},
    )
    assert no_start.status_code == 422
    invalid_end = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "Bad end",
            "scheduled_on": "2026-02-02",
            "repeat_kind": "daily",
            "repeat_end": "on_date",
            "repeat_end_on": "2026-02-01",
        },
    )
    assert invalid_end.status_code == 422


async def test_ownership_isolation(
    client: httpx.AsyncClient, user: TaskTestUser, other_user: TaskTestUser
) -> None:
    project = await _create_project(client, other_user.headers)
    task = await _create_task(client, other_user.headers, project_id=project["id"])

    assert (await client.get("/api/app/tasks", headers=user.headers)).json() == []
    assert (await client.get("/api/app/projects", headers=user.headers)).json()["items"] == []
    assert (
        await client.get(f"/api/app/tasks/{task['id']}", headers=user.headers)
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/app/tasks/{task['id']}",
            headers=user.headers,
            json={"title": "hijack"},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/app/tasks/{task['id']}", headers=user.headers)
    ).status_code == 404
    assert (
        await client.delete(f"/api/app/projects/{project['id']}", headers=user.headers)
    ).status_code == 404

    foreign_project = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={"title": "Wrong owner", "project_id": project["id"]},
    )
    assert foreign_project.status_code == 404


async def test_project_delete_soft_deletes_its_tasks(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    project = await _create_project(client, user.headers)
    await _create_task(client, user.headers, project_id=project["id"])
    await _create_task(
        client,
        user.headers,
        project_id=project["id"],
        title="Second task",
    )

    counts = await client.get("/api/app/projects", headers=user.headers)
    assert counts.json()["items"][0]["task_count"] == 2

    deleted = await client.delete(f"/api/app/projects/{project['id']}", headers=user.headers)
    assert deleted.status_code == 204
    assert (await client.get("/api/app/projects", headers=user.headers)).json()["items"] == []
    assert (await client.get("/api/app/tasks", headers=user.headers)).json() == []


async def test_create_is_idempotent_by_client_request_id(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    first = await _create_task(client, user.headers, client_request_id="capture-1")
    second = await _create_task(client, user.headers, client_request_id="capture-1")
    assert first["id"] == second["id"]

    tasks = (await client.get("/api/app/tasks", headers=user.headers)).json()
    assert len(tasks) == 1


async def _list_tasks(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    **params: object,
) -> list[dict]:
    response = await client.get("/api/app/tasks", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_list_tasks_by_scheduled_date_range(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    first = await _create_task(
        client,
        user.headers,
        title="Before range",
        scheduled_on="2026-03-01",
    )
    second = await _create_task(
        client,
        user.headers,
        title="Range start",
        scheduled_on="2026-03-02",
    )
    third = await _create_task(
        client,
        user.headers,
        title="Range end",
        scheduled_on="2026-03-04",
    )
    fourth = await _create_task(
        client,
        user.headers,
        title="After range",
        scheduled_on="2026-03-05",
    )
    unscheduled = await _create_task(
        client,
        user.headers,
        title="No date",
        scheduled_on=None,
        scheduled_time=None,
    )
    assert unscheduled["scheduled_on"] is None

    tasks = await _list_tasks(
        client,
        user.headers,
        scheduled_from="2026-03-02",
        scheduled_to="2026-03-04",
    )
    assert {item["id"] for item in tasks} == {second["id"], third["id"]}
    assert first["id"] not in {item["id"] for item in tasks}
    assert fourth["id"] not in {item["id"] for item in tasks}

    from_only = await _list_tasks(client, user.headers, scheduled_from="2026-03-04")
    assert {item["id"] for item in from_only} == {third["id"], fourth["id"]}

    to_only = await _list_tasks(client, user.headers, scheduled_to="2026-03-02")
    assert {item["id"] for item in to_only} == {first["id"], second["id"]}


async def test_list_tasks_range_combines_completed_and_skipped_filters(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    open_task = await _create_task(
        client,
        user.headers,
        title="Open in range",
        scheduled_on="2026-04-06",
    )
    done_task = await _create_task(
        client,
        user.headers,
        title="Done in range",
        scheduled_on="2026-04-07",
    )
    skipped_task = await _create_task(
        client,
        user.headers,
        title="Skipped in range",
        scheduled_on="2026-04-08",
        repeat_kind="daily",
    )
    await client.patch(
        f"/api/app/tasks/{done_task['id']}",
        headers=user.headers,
        json={"done": True},
    )
    await client.patch(
        f"/api/app/tasks/{skipped_task['id']}",
        headers=user.headers,
        json={"skipped": True, "on": "2026-04-08"},
    )

    open_tasks = await _list_tasks(
        client,
        user.headers,
        scheduled_from="2026-04-06",
        scheduled_to="2026-04-08",
        completed="false",
        on="2026-04-08",
    )
    assert {item["id"] for item in open_tasks} == {open_task["id"]}

    done_tasks = await _list_tasks(
        client,
        user.headers,
        scheduled_from="2026-04-06",
        scheduled_to="2026-04-08",
        completed="true",
    )
    assert {item["id"] for item in done_tasks} == {done_task["id"]}

    all_tasks = await _list_tasks(
        client,
        user.headers,
        scheduled_from="2026-04-06",
        scheduled_to="2026-04-08",
        include_skipped="true",
    )
    ids = {item["id"] for item in all_tasks}
    assert ids == {open_task["id"], done_task["id"], skipped_task["id"]}


async def test_list_tasks_range_respects_limit(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    for day in range(10, 15):
        await _create_task(
            client,
            user.headers,
            title=f"Task {day}",
            scheduled_on=f"2026-05-{day}",
        )

    tasks = await _list_tasks(
        client,
        user.headers,
        scheduled_from="2026-05-10",
        scheduled_to="2026-05-14",
        limit=2,
    )
    assert len(tasks) == 2

    invalid = await client.get(
        "/api/app/tasks",
        headers=user.headers,
        params={"scheduled_from": "2026-05-10", "limit": 0},
    )
    assert invalid.status_code == 422


async def test_recurring_daily_keeps_one_task_and_records_each_day(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date(2026, 1, 5)
    first = await _create_task(
        client,
        user.headers,
        scheduled_on=start.isoformat(),
        repeat_kind="daily",
        repeat_end="after_count",
        repeat_count=3,
    )
    task_id = first["id"]
    assert first["series_id"] is not None

    second_day = await client.get(
        f"/api/app/tasks/{task_id}", headers=user.headers, params={"on": "2026-01-06"}
    )
    assert second_day.status_code == 200, second_day.text
    body = second_day.json()
    assert body["id"] == task_id
    assert body["series_start_on"] == start.isoformat()
    assert body["occurrence_index"] == 2
    assert body["occurrence_on"] == "2026-01-06"
    assert body["missed_on"] == "2026-01-05"
    assert body["done"] is False

    yesterday = await client.patch(
        f"/api/app/tasks/{task_id}",
        headers=user.headers,
        json={"done": True, "on": "2026-01-05"},
    )
    assert yesterday.status_code == 200, yesterday.text
    assert yesterday.json()["done"] is True

    today = await client.get(
        f"/api/app/tasks/{task_id}", headers=user.headers, params={"on": "2026-01-06"}
    )
    assert today.json()["done"] is False
    assert today.json()["missed_on"] is None

    completed = await client.patch(
        f"/api/app/tasks/{task_id}",
        headers=user.headers,
        json={"done": True, "on": "2026-01-06"},
    )
    assert completed.status_code == 200, completed.text
    repeated = await client.patch(
        f"/api/app/tasks/{task_id}",
        headers=user.headers,
        json={"done": True, "on": "2026-01-06"},
    )
    assert repeated.status_code == 200, repeated.text
    states = repeated.json()["recurrence_states"]
    assert len(states) == 2
    assert {item["local_date"] for item in states} == {"2026-01-05", "2026-01-06"}

    third_day = await client.get(
        f"/api/app/tasks/{task_id}", headers=user.headers, params={"on": "2026-01-07"}
    )
    assert third_day.json()["occurrence_index"] == 3
    assert third_day.json()["done"] is False
    await client.patch(
        f"/api/app/tasks/{task_id}",
        headers=user.headers,
        json={"done": True, "on": "2026-01-07"},
    )

    ended = await client.get(
        f"/api/app/tasks/{task_id}", headers=user.headers, params={"on": "2026-01-08"}
    )
    assert ended.json()["occurrence_index"] is None
    assert ended.json()["done"] is False
    tasks = await _list_tasks(client, user.headers)
    assert [item["id"] for item in tasks] == [task_id]


async def test_recurring_skip_is_per_day_and_keeps_future_occurrences(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date(2026, 2, 2)
    first = await _create_task(
        client,
        user.headers,
        scheduled_on=start.isoformat(),
        repeat_kind="daily",
    )
    skipped = await client.patch(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        json={"skipped": True, "on": start.isoformat()},
    )
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["skipped"] is True
    assert skipped.json()["done"] is False

    current = await client.get(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        params={"on": start.isoformat()},
    )
    assert current.json()["skipped"] is True
    tasks = await _list_tasks(client, user.headers)
    assert [item["id"] for item in tasks] == [first["id"]]

    tomorrow = await client.get(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        params={"on": "2026-02-03"},
    )
    assert tomorrow.json()["skipped"] is False
    assert tomorrow.json()["done"] is False
    assert tomorrow.json()["occurrence_index"] == 2


async def test_recurrence_rules_use_virtual_occurrence_dates(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    friday = date(2026, 1, 9)
    custom = await _create_task(
        client,
        user.headers,
        scheduled_on=friday.isoformat(),
        repeat_kind="custom",
        repeat_weekdays=[1],
    )
    custom_next = await client.get(
        f"/api/app/tasks/{custom['id']}",
        headers=user.headers,
        params={"on": "2026-01-12"},
    )
    assert custom_next.json()["occurrence_index"] == 2
    assert custom_next.json()["occurrence_on"] == "2026-01-12"

    weekdays = await _create_task(
        client,
        user.headers,
        scheduled_on=friday.isoformat(),
        repeat_kind="weekdays",
    )
    weekday_next = await client.get(
        f"/api/app/tasks/{weekdays['id']}",
        headers=user.headers,
        params={"on": "2026-01-12"},
    )
    assert weekday_next.json()["occurrence_index"] == 2

    weekly = await _create_task(
        client,
        user.headers,
        scheduled_on=friday.isoformat(),
        repeat_kind="weekly",
    )
    weekly_next = await client.get(
        f"/api/app/tasks/{weekly['id']}",
        headers=user.headers,
        params={"on": "2026-01-16"},
    )
    assert weekly_next.json()["occurrence_index"] == 2

    monthly = await _create_task(
        client,
        user.headers,
        scheduled_on="2026-01-31",
        repeat_kind="monthly",
    )
    missing_february = await client.get(
        f"/api/app/tasks/{monthly['id']}",
        headers=user.headers,
        params={"on": "2026-02-28"},
    )
    assert missing_february.json()["occurrence_index"] is None
    next_month = await client.get(
        f"/api/app/tasks/{monthly['id']}",
        headers=user.headers,
        params={"on": "2026-03-31"},
    )
    assert next_month.json()["occurrence_index"] == 2
    third_month = await client.get(
        f"/api/app/tasks/{monthly['id']}",
        headers=user.headers,
        params={"on": "2026-05-31"},
    )
    assert third_month.json()["occurrence_index"] == 3

    monthly_limited = await _create_task(
        client,
        user.headers,
        scheduled_on="2026-01-31",
        repeat_kind="monthly",
        repeat_end="after_count",
        repeat_count=3,
    )
    last_allowed = await client.get(
        f"/api/app/tasks/{monthly_limited['id']}",
        headers=user.headers,
        params={"on": "2026-05-31"},
    )
    assert last_allowed.json()["occurrence_index"] == 3
    after_limit = await client.get(
        f"/api/app/tasks/{monthly_limited['id']}",
        headers=user.headers,
        params={"on": "2026-06-30"},
    )
    assert after_limit.json()["occurrence_index"] is None

    ends_today = await _create_task(
        client,
        user.headers,
        scheduled_on="2026-01-01",
        repeat_kind="daily",
        repeat_end="on_date",
        repeat_end_on="2026-01-01",
    )
    ended = await client.get(
        f"/api/app/tasks/{ends_today['id']}",
        headers=user.headers,
        params={"on": "2026-01-02"},
    )
    assert ended.json()["occurrence_index"] is None


async def test_editing_and_stopping_recurring_series(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date(2026, 3, 2)
    first = await _create_task(
        client,
        user.headers,
        scheduled_on=start.isoformat(),
        repeat_kind="daily",
    )
    second = await client.get(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        params={"on": "2026-03-03"},
    )
    assert second.json()["occurrence_index"] == 2

    renamed = await client.patch(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        json={"title": "Renamed series", "scope": "future"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["id"] == first["id"]
    assert renamed.json()["title"] == "Renamed series"

    moved = await client.patch(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        json={"repeat_kind": "weekly", "repeat_end": "never", "on": "2026-03-03"},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["series_start_on"] == "2026-03-03"
    assert moved.json()["occurrence_index"] == 1
    next_week = await client.get(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        params={"on": "2026-03-10"},
    )
    assert next_week.json()["occurrence_index"] == 2

    stopped = await client.patch(
        f"/api/app/tasks/{first['id']}",
        headers=user.headers,
        json={"repeat_kind": "never", "on": "2026-03-10"},
    )
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["series_id"] is None
    assert stopped.json()["scheduled_on"] == "2026-03-10"
    remaining = await _list_tasks(client, user.headers)
    assert [item["id"] for item in remaining] == [first["id"]]
    assert remaining[0]["repeat_kind"] == "never"


async def test_ordinary_task_can_be_turned_into_recurring_series(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date(2026, 4, 6)
    task = await _create_task(client, user.headers, scheduled_on=start.isoformat())
    assert task["series_id"] is None

    recurring = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"repeat_kind": "daily", "on": start.isoformat()},
    )
    assert recurring.status_code == 200, recurring.text
    body = recurring.json()
    assert body["series_id"] is not None
    assert body["occurrence_index"] == 1
    assert body["occurrence_on"] == start.isoformat()

    await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"done": True, "on": start.isoformat()},
    )
    tasks = await _list_tasks(client, user.headers)
    assert len(tasks) == 1
    assert tasks[0]["id"] == task["id"]


async def test_deleting_recurring_task_deletes_the_series(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date(2026, 5, 4)
    first = await _create_task(
        client,
        user.headers,
        scheduled_on=start.isoformat(),
        repeat_kind="daily",
    )
    deleted = await client.delete(f"/api/app/tasks/{first['id']}", headers=user.headers)
    assert deleted.status_code == 204
    assert await _list_tasks(client, user.headers) == []


async def test_recurring_completion_updates_project_progress(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    project = await _create_project(client, user.headers)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    task = await _create_task(
        client,
        user.headers,
        project_id=project["id"],
        scheduled_on=today.isoformat(),
        repeat_kind="daily",
    )
    stats = await client.get("/api/app/projects", headers=user.headers)
    assert stats.json()["items"][0]["task_count"] == 1
    assert stats.json()["items"][0]["done_count"] == 0

    completed = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"done": True, "on": today.isoformat()},
    )
    assert completed.status_code == 200, completed.text
    stats = await client.get("/api/app/projects", headers=user.headers)
    assert stats.json()["items"][0]["task_count"] == 1
    assert stats.json()["items"][0]["done_count"] == 1


async def test_recurring_completion_rejects_non_occurrence_and_future_dates(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    task = await _create_task(
        client,
        user.headers,
        scheduled_on="2026-01-09",
        repeat_kind="weekly",
    )
    invalid_day = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"done": True, "on": "2026-01-12"},
    )
    assert invalid_day.status_code == 422
    future = (date.today() + timedelta(days=1)).isoformat()
    future_day = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=user.headers,
        json={"done": True, "on": future},
    )
    assert future_day.status_code == 422


async def test_requires_authentication(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/app/tasks")).status_code == 401
    assert (await client.get("/api/app/projects")).status_code == 401


async def test_free_plan_limits_active_reminders(
    client: httpx.AsyncClient,
    user: TaskTestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import free_limits_settings

    # 后台配置可改上限；这里固定为 3，验证超限后拒绝、Pro 后放行。
    async def _configured_limit(session: object) -> free_limits_settings.FreeLimitsSettings:
        return free_limits_settings.FreeLimitsSettings(active_reminder_limit=3)

    monkeypatch.setattr(free_limits_settings, "get_free_limits_settings", _configured_limit)

    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
    for index in range(3):
        await _create_task(
            client,
            user.headers,
            title=f"提醒 {index}",
            scheduled_on=tomorrow,
            reminder="at_time",
        )

    response = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "第四个提醒",
            "scheduled_on": tomorrow,
            "scheduled_time": "10:00",
            "reminder": "at_time",
        },
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "reminder_limit_reached"

    async with SessionLocal() as db:
        db.add(
            AppUserMembership(
                app_user_id=user.id,
                plan="pro",
                source="manual",
                expires_at=datetime.now(UTC) + timedelta(days=365),
            )
        )
        await db.commit()

    created = await _create_task(
        client,
        user.headers,
        title="Pro 后第四个提醒",
        scheduled_on=tomorrow,
        reminder="at_time",
    )
    assert created["remind_at"] is not None


async def test_free_plan_counts_recurring_series_toward_daily_limit(
    client: httpx.AsyncClient,
    user: TaskTestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import free_limits_settings

    async def _configured_limit(session: object) -> free_limits_settings.FreeLimitsSettings:
        return free_limits_settings.FreeLimitsSettings(active_reminder_limit=1)

    monkeypatch.setattr(free_limits_settings, "get_free_limits_settings", _configured_limit)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    await _create_task(
        client,
        user.headers,
        title="每日提醒",
        scheduled_on=tomorrow,
        scheduled_time="10:00",
        reminder="at_time",
        repeat_kind="daily",
    )
    blocked = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "超额提醒",
            "scheduled_on": tomorrow,
            "scheduled_time": "10:00",
            "reminder": "at_time",
        },
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["detail"]["code"] == "reminder_limit_reached"


async def test_free_plan_checks_later_recurring_reminder_days(
    client: httpx.AsyncClient,
    user: TaskTestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import free_limits_settings

    async def _configured_limit(session: object) -> free_limits_settings.FreeLimitsSettings:
        return free_limits_settings.FreeLimitsSettings(active_reminder_limit=1)

    monkeypatch.setattr(free_limits_settings, "get_free_limits_settings", _configured_limit)
    tomorrow = date.today() + timedelta(days=1)
    occupied_day = tomorrow + timedelta(days=1)
    await _create_task(
        client,
        user.headers,
        title="后日提醒",
        scheduled_on=occupied_day.isoformat(),
        scheduled_time="10:00",
        reminder="at_time",
    )
    blocked = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "后日开始的每日重复",
            "scheduled_on": occupied_day.isoformat(),
            "scheduled_time": "10:00",
            "reminder": "at_time",
            "repeat_kind": "daily",
        },
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["detail"]["day"] == occupied_day.isoformat()


async def test_recurring_metadata_can_be_edited_on_non_occurrence(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    recurring = await _create_task(
        client,
        user.headers,
        title="仅周一重复",
        scheduled_on="2026-11-23",
        repeat_kind="custom",
        repeat_weekdays=[1],
    )
    response = await client.patch(
        f"/api/app/tasks/{recurring['id']}",
        headers=user.headers,
        json={"title": "改标题", "done": False, "on": "2026-11-28"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["title"] == "改标题"


async def test_span_task_appears_on_each_day_with_daily_reminders(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date.today() + timedelta(days=1)
    end = start + timedelta(days=2)
    task = await _create_task(
        client,
        user.headers,
        title="三天区间任务",
        scheduled_on=start.isoformat(),
        end_on=end.isoformat(),
        scheduled_time="09:00",
        daily_reminder_time="08:30",
        reminder="at_time",
    )
    assert task["end_on"] == end.isoformat()
    assert task["daily_reminder_time"] == "08:30"
    assert len(task["daily_reminds"]) == 2

    middle = await client.get(
        "/api/app/tasks",
        headers=user.headers,
        params={"scheduled_on": (start + timedelta(days=1)).isoformat()},
    )
    assert middle.status_code == 200
    assert task["id"] in {item["id"] for item in middle.json()}

    done = await client.patch(
        f"/api/app/tasks/{task['id']}", headers=user.headers, json={"done": True}
    )
    assert done.status_code == 200, done.text
    assert done.json()["daily_reminds"] == []


async def test_span_task_rejects_invalid_ranges(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    start = date.today() + timedelta(days=1)
    bad_range = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "非法区间",
            "scheduled_on": start.isoformat(),
            "end_on": (start - timedelta(days=1)).isoformat(),
        },
    )
    assert bad_range.status_code == 422

    too_long = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "区间过长",
            "scheduled_on": start.isoformat(),
            "end_on": (start + timedelta(days=90)).isoformat(),
        },
    )
    assert too_long.status_code == 422

    repeated = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "区间加重复",
            "scheduled_on": start.isoformat(),
            "end_on": (start + timedelta(days=2)).isoformat(),
            "repeat_kind": "daily",
        },
    )
    assert repeated.status_code == 422


async def test_span_days_consume_free_reminder_slots(
    client: httpx.AsyncClient,
    user: TaskTestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import free_limits_settings

    async def _small_limit(session: object) -> free_limits_settings.FreeLimitsSettings:
        return free_limits_settings.FreeLimitsSettings(active_reminder_limit=3)

    monkeypatch.setattr(free_limits_settings, "get_free_limits_settings", _small_limit)

    start = date.today() + timedelta(days=1)
    span = await _create_task(
        client,
        user.headers,
        title="按天占额度的区间任务",
        scheduled_on=start.isoformat(),
        end_on=(start + timedelta(days=2)).isoformat(),
        scheduled_time="09:00",
        reminder="at_time",
    )
    assert len(span["daily_reminds"]) == 2

    # 三天各占 1 个名额，不会在第一天一次性扣 3 个。
    for hour in (10, 11):
        same_day = await client.post(
            "/api/app/tasks",
            headers=user.headers,
            json={
                "title": f"同一天提醒 {hour}",
                "scheduled_on": start.isoformat(),
                "scheduled_time": f"{hour:02d}:00",
                "reminder": "at_time",
            },
        )
        assert same_day.status_code == 201, same_day.text

    rejected = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "当天超额提醒",
            "scheduled_on": start.isoformat(),
            "scheduled_time": "12:00",
            "reminder": "at_time",
        },
    )
    assert rejected.status_code == 403
    assert rejected.json()["detail"]["code"] == "reminder_limit_reached"
    assert rejected.json()["detail"]["day"] == start.isoformat()


async def test_span_quota_is_charged_on_each_covered_day(
    client: httpx.AsyncClient,
    user: TaskTestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三天区间在每一天各占 1 个名额，不预扣，也不影响其他日期。"""
    from app.services import free_limits_settings

    async def _limit_two(session: object) -> free_limits_settings.FreeLimitsSettings:
        return free_limits_settings.FreeLimitsSettings(active_reminder_limit=2)

    monkeypatch.setattr(free_limits_settings, "get_free_limits_settings", _limit_two)

    start = date.today() + timedelta(days=1)
    span = await _create_task(
        client,
        user.headers,
        title="三天提醒任务",
        scheduled_on=start.isoformat(),
        end_on=(start + timedelta(days=2)).isoformat(),
        scheduled_time="09:00",
        reminder="at_time",
    )
    assert len(span["daily_reminds"]) == 2

    for offset in range(3):
        day = start + timedelta(days=offset)
        # 区间任务已占 1 个名额，当天还可以再加 1 个。
        ok = await client.post(
            "/api/app/tasks",
            headers=user.headers,
            json={
                "title": f"{day.isoformat()} 当日提醒",
                "scheduled_on": day.isoformat(),
                "scheduled_time": "10:00",
                "reminder": "at_time",
            },
        )
        assert ok.status_code == 201, ok.text

        # 再加一个就超当天的 2 个名额，报错日期必须是当天。
        rejected = await client.post(
            "/api/app/tasks",
            headers=user.headers,
            json={
                "title": f"{day.isoformat()} 超额提醒",
                "scheduled_on": day.isoformat(),
                "scheduled_time": "11:00",
                "reminder": "at_time",
            },
        )
        assert rejected.status_code == 403, rejected.text
        detail = rejected.json()["detail"]
        assert detail["code"] == "reminder_limit_reached"
        assert detail["day"] == day.isoformat()


async def test_assigned_task_appears_in_default_list(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    async with SessionLocal() as db:
        other = AppUser(email=f"other-{uuid4().hex}@example.com", display_name="Other")
        db.add(other)
        await db.flush()
        project = Project(app_user_id=user.id, name="Shared", color="blue", icon="hash")
        db.add(project)
        await db.flush()
        db.add(
            ProjectMember(
                project_id=project.id,
                app_user_id=user.id,
                role="owner",
            )
        )
        db.add(
            Task(
                app_user_id=other.id,
                project_id=project.id,
                assignee_user_id=user.id,
                title="指派给我的任务",
                scheduled_on=date.today(),
                reminder="none",
            )
        )
        await db.commit()

    tasks = await _list_tasks(client, user.headers)
    assert any(item["title"] == "指派给我的任务" for item in tasks)


async def _put_top3(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    day: date,
    task_ids: list[str],
) -> httpx.Response:
    return await client.put(
        "/api/app/top3",
        headers=headers,
        json={"date": day.isoformat(), "task_ids": task_ids},
    )


async def test_top3_replaces_membership_and_orders(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    today = date.today()
    first = await _create_task(
        client, user.headers, today_group="later", scheduled_on=today.isoformat()
    )
    second = await _create_task(
        client, user.headers, title="Second", today_group="later", scheduled_on=today.isoformat()
    )
    third = await _create_task(
        client, user.headers, title="Third", today_group="later", scheduled_on=today.isoformat()
    )
    fourth = await _create_task(
        client, user.headers, title="Fourth", today_group="later", scheduled_on=today.isoformat()
    )

    response = await _put_top3(
        client, user.headers, today, [third["id"], first["id"], second["id"]]
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == [third["id"], first["id"], second["id"]]
    assert [item["top3_position"] for item in items] == [1, 2, 3]
    assert all(item["top3_on"] == today.isoformat() for item in items)

    response = await _put_top3(
        client, user.headers, today, [fourth["id"], third["id"], first["id"]]
    )
    assert response.status_code == 200, response.text
    tasks = await _list_tasks(client, user.headers)
    demoted = next(item for item in tasks if item["id"] == second["id"])
    assert demoted["today_group"] == "later"
    assert demoted["top3_on"] is None

    response = await _put_top3(client, user.headers, today, [])
    assert response.status_code == 200, response.text
    tasks = await _list_tasks(client, user.headers)
    assert all(item["top3_on"] is None for item in tasks)


async def test_top3_rejects_more_than_three(client: httpx.AsyncClient, user: TaskTestUser) -> None:
    today = date.today()
    ids = []
    for index in range(4):
        task = await _create_task(
            client,
            user.headers,
            title=f"Task {index}",
            today_group="later",
            scheduled_on=today.isoformat(),
        )
        ids.append(task["id"])

    response = await _put_top3(client, user.headers, today, ids)
    assert response.status_code == 422, response.text


async def test_top3_keeps_overdue_schedule_and_advances_future_task(
    client: httpx.AsyncClient, user: TaskTestUser
) -> None:
    today = date.today()
    overdue_day = today - timedelta(days=2)
    overdue = await _create_task(
        client,
        user.headers,
        title="Overdue",
        today_group="later",
        scheduled_on=overdue_day.isoformat(),
        reminder="none",
    )
    future = await _create_task(
        client,
        user.headers,
        title="Future",
        today_group="later",
        scheduled_on=(today + timedelta(days=2)).isoformat(),
        reminder="none",
    )

    response = await _put_top3(client, user.headers, today, [overdue["id"], future["id"]])
    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["items"]}
    assert items[overdue["id"]]["scheduled_on"] == overdue_day.isoformat()
    assert items[overdue["id"]]["top3_on"] == today.isoformat()
    assert items[future["id"]]["scheduled_on"] == today.isoformat()


async def test_top3_rejects_completed_task(client: httpx.AsyncClient, user: TaskTestUser) -> None:
    today = date.today()
    task = await _create_task(
        client, user.headers, today_group="later", scheduled_on=today.isoformat()
    )
    done = await client.patch(
        f"/api/app/tasks/{task['id']}", headers=user.headers, json={"done": True}
    )
    assert done.status_code == 200, done.text

    response = await _put_top3(client, user.headers, today, [task["id"]])
    assert response.status_code == 422, response.text
    assert "已完成" in response.json()["detail"]
