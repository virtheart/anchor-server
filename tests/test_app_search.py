import asyncio
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession
from app.models.sharing import ProjectMember
from app.services import search as search_service


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class SearchTestUser:
    id: UUID
    headers: dict[str, str]


async def _create_user() -> SearchTestUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"search-test-{uuid4().hex}@example.com",
            display_name="Search Tester",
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
        return SearchTestUser(
            id=user.id,
            headers={"Authorization": f"Bearer {token}"},
        )


async def _delete_user(user: SearchTestUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.commit()


@pytest.fixture
async def user() -> AsyncIterator[SearchTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


@pytest.fixture
async def other_user() -> AsyncIterator[SearchTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


async def _create_project(
    client: httpx.AsyncClient, headers: dict[str, str], name: str = "Launch Plan"
) -> dict:
    response = await client.post(
        "/api/app/projects",
        headers=headers,
        json={"name": name, "color": "blue", "icon": "rocket"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    title: str,
    **overrides: object,
) -> dict:
    payload: dict[str, object] = {
        "title": title,
        "scheduled_on": date.today().isoformat(),
        "priority": 2,
        "today_group": "later",
    }
    payload.update(overrides)
    response = await client.post("/api/app/tasks", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _search(client: httpx.AsyncClient, headers: dict[str, str], **params: object) -> dict:
    response = await client.get("/api/app/search", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_search_returns_tasks_and_projects(
    client: httpx.AsyncClient, user: SearchTestUser
) -> None:
    project = await _create_project(client, user.headers, name="Q4 Launch")
    task = await _create_task(
        client,
        user.headers,
        "Draft Q4 launch brief",
        project_id=project["id"],
    )

    body = await _search(client, user.headers, q="launch")
    # 索引由 worker 异步写入；刚创建的任务可能比项目晚一拍才进 Meilisearch。
    for _ in range(30):
        if [item["id"] for item in body["tasks"]] == [task["id"]]:
            break
        await asyncio.sleep(0.1)
        body = await _search(client, user.headers, q="launch")
    assert body["source"] in {"meilisearch", "database"}
    assert [item["id"] for item in body["tasks"]] == [task["id"]]
    assert body["tasks"][0]["project_name"] == "Q4 Launch"
    assert [item["id"] for item in body["projects"]] == [project["id"]]
    assert body["projects"][0]["task_count"] == 1

    projects_only = await _search(client, user.headers, q="#launch")
    assert projects_only["tasks"] == []
    assert [item["id"] for item in projects_only["projects"]] == [project["id"]]

    missing = await _search(client, user.headers, q="no-such-anchor-item")
    assert missing["tasks"] == []
    assert missing["projects"] == []


async def test_search_filters_priority_due_and_assignment(
    client: httpx.AsyncClient, user: SearchTestUser
) -> None:
    urgent = await _create_task(client, user.headers, "Ship release notes", priority=1)
    await _create_task(client, user.headers, "Water the plants", priority=4)

    filtered = await _search(client, user.headers, q="", due="today", priority=1)
    assert [item["id"] for item in filtered["tasks"]] == [urgent["id"]]

    assigned = await _search(client, user.headers, q="", assigned="true")
    assert assigned["tasks"] == []

    overdue = await _search(
        client,
        user.headers,
        q="",
        due="overdue",
    )
    assert overdue["tasks"] == []


async def test_search_does_not_treat_recurring_series_as_ordinary_overdue(
    client: httpx.AsyncClient, user: SearchTestUser
) -> None:
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    ordinary = await _create_task(
        client,
        user.headers,
        "Ordinary overdue marker",
        scheduled_on=yesterday,
    )
    recurring = await _create_task(
        client,
        user.headers,
        "Recurring overdue marker",
        scheduled_on=yesterday,
        repeat_kind="daily",
    )
    await search_service.sync_task(UUID(ordinary["id"]))
    await search_service.sync_task(UUID(recurring["id"]))
    try:
        overdue = await _search(client, user.headers, q="overdue marker", due="overdue")
        assert [item["id"] for item in overdue["tasks"]] == [ordinary["id"]]
    finally:
        await search_service.delete_task(UUID(ordinary["id"]))
        await search_service.delete_task(UUID(recurring["id"]))


async def test_search_hides_other_users_tasks(
    client: httpx.AsyncClient, user: SearchTestUser, other_user: SearchTestUser
) -> None:
    await _create_task(client, other_user.headers, "Secret roadmap draft")

    hidden = await _search(client, user.headers, q="roadmap")
    assert hidden["tasks"] == []

    project = await _create_project(client, other_user.headers, name="Shared Roadmap")
    shared_task = await _create_task(
        client,
        other_user.headers,
        "Shared roadmap review",
        project_id=project["id"],
    )
    async with SessionLocal() as db:
        db.add(
            ProjectMember(
                project_id=UUID(project["id"]),
                app_user_id=user.id,
                role="editor",
            )
        )
        await db.commit()
    await search_service.sync_project(UUID(project["id"]))

    visible = await _search(client, user.headers, q="roadmap")
    assert shared_task["id"] in {item["id"] for item in visible["tasks"]}


async def test_search_skips_deleted_and_requires_auth(
    client: httpx.AsyncClient, user: SearchTestUser
) -> None:
    task = await _create_task(client, user.headers, "Temp errand")
    response = await client.delete(f"/api/app/tasks/{task['id']}", headers=user.headers)
    assert response.status_code == 204

    body = await _search(client, user.headers, q="errand")
    assert body["tasks"] == []

    unauthenticated = await client.get("/api/app/search", params={"q": "errand"})
    assert unauthenticated.status_code == 401


async def test_today_search_includes_recurring_occurrence_and_done_state(
    client: httpx.AsyncClient,
    user: SearchTestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(search_service.settings, "search_enabled", False)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    recurring = await _create_task(
        client,
        user.headers,
        title="每日站会",
        scheduled_on=(today - timedelta(days=1)).isoformat(),
        repeat_kind="daily",
    )
    response = await client.patch(
        f"/api/app/tasks/{recurring['id']}",
        headers=user.headers,
        json={"done": True, "on": today.isoformat()},
    )
    assert response.status_code == 200, response.text

    body = await _search(client, user.headers, q="站会", due="today")
    assert [item["id"] for item in body["tasks"]] == [recurring["id"]]
    assert body["tasks"][0]["done"] is True
    assert body["tasks"][0]["scheduled_on"] == today.isoformat()


async def test_meilisearch_index_roundtrip(client: httpx.AsyncClient, user: SearchTestUser) -> None:
    await search_service.ensure_indexes()
    project = await _create_project(client, user.headers, name="Index Roundtrip")
    task = await _create_task(
        client,
        user.headers,
        "Zebra index roundtrip marker",
        project_id=project["id"],
    )
    await search_service.sync_task(UUID(task["id"]))
    try:
        body = await _search(client, user.headers, q="zebra")
        assert body["source"] == "meilisearch"
        assert [item["id"] for item in body["tasks"]] == [task["id"]]
    finally:
        await search_service.delete_task(UUID(task["id"]))
        await search_service.delete_project(UUID(project["id"]))
