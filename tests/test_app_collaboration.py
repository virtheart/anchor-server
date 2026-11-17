import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.sharing import ProjectMember
from app.models.task import Task


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class CollabUser:
    id: UUID
    email: str
    headers: dict[str, str]


async def _create_user() -> CollabUser:
    async with SessionLocal() as db:
        email = f"collab-{uuid4().hex}@example.com"
        user = AppUser(email=email, display_name="协作测试")
        db.add(user)
        await db.flush()
        db.add(
            AppUserProfile(
                app_user_id=user.id,
                age=30,
                gender="undisclosed",
                comments_enabled=True,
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
        return CollabUser(
            id=user.id,
            email=email,
            headers={"Authorization": f"Bearer {token}"},
        )


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[CollabUser]]]:
    created: list[CollabUser] = []

    async def factory() -> CollabUser:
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


async def _create_project(
    client: httpx.AsyncClient, headers: dict[str, str], name: str = "协作项目"
) -> dict:
    response = await client.post("/api/app/projects", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


async def _add_member(project_id: UUID, user_id: UUID, role: str = "editor") -> None:
    async with SessionLocal() as db:
        db.add(ProjectMember(project_id=project_id, app_user_id=user_id, role=role))
        await db.commit()


async def _create_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    project_id: UUID | None = None,
    title: str = "协作任务",
) -> dict:
    payload: dict = {"title": title}
    if project_id is not None:
        payload["project_id"] = str(project_id)
    response = await client.post("/api/app/tasks", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def test_comments_permissions_and_notifications(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[CollabUser]],
) -> None:
    owner = await make_user()
    member = await make_user()
    outsider = await make_user()
    project = await _create_project(client, owner.headers)
    await _add_member(UUID(project["id"]), member.id)
    task = await _create_task(client, owner.headers, project_id=UUID(project["id"]), title="写周报")
    url = f"/api/app/tasks/{task['id']}/comments"

    response = await client.post(url, headers=member.headers, json={"body": "  收到，今晚给  "})
    assert response.status_code == 201, response.text
    comment = response.json()
    assert comment["body"] == "收到，今晚给"
    assert comment["author"]["id"] == str(member.id)

    response = await client.get(url, headers=owner.headers)
    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [comment["id"]]

    assert (await client.get(url, headers=outsider.headers)).status_code == 404
    assert (
        await client.post(url, headers=outsider.headers, json={"body": "越权"})
    ).status_code == 404

    notifications = (await client.get("/api/app/notifications", headers=owner.headers)).json()
    comment_items = [item for item in notifications["items"] if item["kind"] == "comment_added"]
    assert len(comment_items) == 1
    assert "评论了「写周报」" in comment_items[0]["body"]
    mine = (await client.get("/api/app/notifications", headers=member.headers)).json()
    assert not [item for item in mine["items"] if item["kind"] == "comment_added"]

    assert (
        await client.delete(f"{url}/{comment['id']}", headers=member.headers)
    ).status_code == 204
    assert (await client.get(url, headers=member.headers)).json() == []
    assert (
        await client.delete(f"{url}/{comment['id']}", headers=member.headers)
    ).status_code == 404


async def test_attachment_roundtrip_and_activity(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[CollabUser]],
) -> None:
    owner = await make_user()
    project = await _create_project(client, owner.headers, name="附件项目")
    task = await _create_task(
        client, owner.headers, project_id=UUID(project["id"]), title="投标材料"
    )
    base = f"/api/app/tasks/{task['id']}"

    response = await client.post(
        f"{base}/attachments",
        headers=owner.headers,
        files={"file": ("../方案 v2.pdf", b"%PDF-1.4 demo", "application/pdf")},
    )
    assert response.status_code == 201, response.text
    attachment = response.json()
    assert attachment["name"] == "方案 v2.pdf"
    assert attachment["size_bytes"] == 13

    listing = (await client.get(f"{base}/attachments", headers=owner.headers)).json()
    assert [item["id"] for item in listing["items"]] == [attachment["id"]]

    download = await client.get(f"/api{attachment['download_path']}", headers=owner.headers)
    assert download.status_code == 200
    assert download.content == b"%PDF-1.4 demo"
    assert download.headers["content-type"].startswith("application/pdf")

    activity = (await client.get(f"{base}/activity", headers=owner.headers)).json()
    kinds = [item["kind"] for item in activity]
    assert "attachment_added" in kinds
    assert "created" in kinds

    patched = await client.patch(
        f"/api/app/tasks/{task['id']}",
        headers=owner.headers,
        json={"done": True},
    )
    assert patched.status_code == 200, patched.text
    activity = (await client.get(f"{base}/activity", headers=owner.headers)).json()
    assert activity[0]["kind"] == "completed"
    assert activity[0]["actor"]["id"] == str(owner.id)

    assert (
        await client.delete(f"/api/app/attachments/{attachment['id']}", headers=owner.headers)
    ).status_code == 204
    assert (await client.get(f"{base}/attachments", headers=owner.headers)).json()["items"] == []
    assert (
        await client.get(f"/api{attachment['download_path']}", headers=owner.headers)
    ).status_code == 404


async def test_attachment_rejects_empty_upload(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[CollabUser]],
) -> None:
    owner = await make_user()
    task = await _create_task(client, owner.headers, title="空附件")
    response = await client.post(
        f"/api/app/tasks/{task['id']}/attachments",
        headers=owner.headers,
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert response.status_code == 400

    async with SessionLocal() as db:
        stored = await db.scalars(select(Task).where(Task.id == UUID(task["id"])))
        assert stored.first() is not None


async def test_comment_notifications_follow_mention_and_comment_preferences(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[CollabUser]],
) -> None:
    owner = await make_user()
    member = await make_user()
    project = await _create_project(client, owner.headers, name="偏好项目")
    await _add_member(UUID(project["id"]), member.id)
    task = await _create_task(
        client, owner.headers, project_id=UUID(project["id"]), title="偏好任务"
    )
    url = f"/api/app/tasks/{task['id']}/comments"

    async with SessionLocal() as db:
        user = await db.get(AppUser, owner.id)
        assert user is not None
        user.display_name = "OwnerA"
        await db.commit()

    response = await client.patch(
        "/api/app/profile/notifications",
        headers=owner.headers,
        json={"comments_enabled": False, "mentions_enabled": True},
    )
    assert response.status_code == 200, response.text

    async def comment(body: str) -> None:
        response = await client.post(url, headers=member.headers, json={"body": body})
        assert response.status_code == 201, response.text

    async def comment_count() -> int:
        items = (await client.get("/api/app/notifications", headers=owner.headers)).json()["items"]
        return len([item for item in items if item["kind"] == "comment_added"])

    await comment("普通评论")
    assert await comment_count() == 0

    await comment("@OwnerA 请确认")
    assert await comment_count() == 1

    response = await client.patch(
        "/api/app/profile/notifications",
        headers=owner.headers,
        json={"mentions_enabled": False},
    )
    assert response.status_code == 200, response.text
    await comment("@OwnerA 再看下")
    assert await comment_count() == 1

    response = await client.patch(
        "/api/app/profile/notifications",
        headers=owner.headers,
        json={"comments_enabled": True},
    )
    assert response.status_code == 200, response.text
    await comment("普通评论 2")
    assert await comment_count() == 2
