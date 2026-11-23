import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession
from app.models.membership import AppUserMembership
from app.models.sharing import ProjectMember


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class SharingUser:
    id: UUID
    email: str
    headers: dict[str, str]


async def _create_user() -> SharingUser:
    async with SessionLocal() as db:
        email = f"sharing-{uuid4().hex}@example.com"
        user = AppUser(email=email, display_name="共享测试")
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
        return SharingUser(
            id=user.id,
            email=email,
            headers={"Authorization": f"Bearer {token}"},
        )


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[SharingUser]]]:
    created: list[SharingUser] = []

    async def factory() -> SharingUser:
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
    client: httpx.AsyncClient, headers: dict[str, str], name: str = "共享项目"
) -> dict:
    response = await client.post("/api/app/projects", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


async def _invite(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    project_id: UUID,
    email: str,
    role: str = "editor",
) -> dict:
    response = await client.post(
        f"/api/app/projects/{project_id}/invitations",
        headers=headers,
        json={"email": email, "role": role},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _accept(
    client: httpx.AsyncClient, headers: dict[str, str], invitation_id: UUID
) -> None:
    response = await client.post(
        f"/api/app/invitations/{invitation_id}/accept", headers=headers
    )
    assert response.status_code == 204, response.text


async def _projects(client: httpx.AsyncClient, headers: dict[str, str]) -> list[dict]:
    response = await client.get("/api/app/projects", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _add_member(project_id: UUID, user_id: UUID, role: str) -> None:
    async with SessionLocal() as db:
        db.add(ProjectMember(project_id=project_id, app_user_id=user_id, role=role))
        await db.commit()


async def test_member_list_and_invitation_accept_flow(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[SharingUser]],
    sent_emails: list[dict],
) -> None:
    owner = await make_user()
    invitee = await make_user()

    project = await _create_project(client, owner.headers)
    assert project["my_role"] == "owner"
    assert project["shared"] is False
    assert project["member_count"] == 1
    project_id = UUID(project["id"])

    response = await client.get(
        f"/api/app/projects/{project_id}/members", headers=owner.headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["my_role"] == "owner"
    assert [item["role"] for item in body["items"]] == ["owner"]
    assert body["items"][0]["is_me"] is True

    created = await _invite(client, owner.headers, project_id, invitee.email)
    assert created["role"] == "editor"
    assert created["email_sent"] is True
    assert sent_emails and sent_emails[-1]["to"] == [invitee.email]

    projects = await _projects(client, owner.headers)
    assert projects[0]["shared"] is True
    assert projects[0]["pending_invite_count"] == 1
    assert projects[0]["member_count"] == 1

    response = await client.get(
        f"/api/app/projects/{project_id}/invitations", headers=owner.headers
    )
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    invitation_id = UUID(items[0]["id"])

    response = await client.get("/api/app/invitations", headers=invitee.headers)
    assert response.status_code == 200
    mine = response.json()["items"]
    assert len(mine) == 1
    assert mine[0]["project_id"] == str(project_id)
    assert mine[0]["project_name"] == "共享项目"
    assert mine[0]["role"] == "editor"

    # 接受前看不到项目。
    assert await _projects(client, invitee.headers) == []
    await _accept(client, invitee.headers, invitation_id)

    projects = await _projects(client, invitee.headers)
    assert len(projects) == 1
    assert projects[0]["id"] == str(project_id)
    assert projects[0]["my_role"] == "editor"
    assert projects[0]["shared"] is True
    assert projects[0]["member_count"] == 2

    response = await client.get(
        f"/api/app/projects/{project_id}/members", headers=invitee.headers
    )
    body = response.json()
    assert body["my_role"] == "editor"
    assert {item["role"] for item in body["items"]} == {"owner", "editor"}

    response = await client.get("/api/app/invitations", headers=invitee.headers)
    assert response.json()["items"] == []
    response = await client.get(
        f"/api/app/projects/{project_id}/invitations", headers=owner.headers
    )
    assert response.json()["items"] == []


async def test_invitation_duplicates_and_decline_flow(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[SharingUser]],
) -> None:
    owner = await make_user()
    guest = await make_user()
    project = await _create_project(client, owner.headers)
    project_id = UUID(project["id"])

    first = await _invite(client, owner.headers, project_id, guest.email, role="viewer")
    response = await client.post(
        f"/api/app/projects/{project_id}/invitations",
        headers=owner.headers,
        json={"email": guest.email.upper(), "role": "editor"},
    )
    assert response.status_code == 422

    response = await client.post(
        f"/api/app/invitations/{first['id']}/decline", headers=guest.headers
    )
    assert response.status_code == 204
    assert await _projects(client, guest.headers) == []
    response = await client.get(
        f"/api/app/projects/{project_id}/invitations", headers=owner.headers
    )
    assert response.json()["items"] == []

    # 拒绝后可以重新邀请。
    again = await _invite(client, owner.headers, project_id, guest.email, role="viewer")
    await _accept(client, guest.headers, UUID(again["id"]))
    assert (await _projects(client, guest.headers))[0]["my_role"] == "viewer"

    # 已是成员就不能再邀请。
    response = await client.post(
        f"/api/app/projects/{project_id}/invitations",
        headers=owner.headers,
        json={"email": guest.email, "role": "editor"},
    )
    assert response.status_code == 422


async def test_roles_gate_project_and_task_writes(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[SharingUser]],
) -> None:
    owner = await make_user()
    editor = await make_user()
    viewer = await make_user()
    outsider = await make_user()

    project = await _create_project(client, owner.headers)
    project_id = UUID(project["id"])
    await _add_member(project_id, editor.id, "editor")
    await _add_member(project_id, viewer.id, "viewer")

    response = await client.patch(
        f"/api/app/projects/{project_id}", headers=editor.headers, json={"name": "改名"}
    )
    assert response.status_code == 403

    response = await client.post(
        f"/api/app/projects/{project_id}/invitations",
        headers=editor.headers,
        json={"email": outsider.email, "role": "viewer"},
    )
    assert response.status_code == 403

    response = await client.post(
        "/api/app/tasks",
        headers=editor.headers,
        json={"title": "编辑者建的任务", "project_id": str(project_id)},
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]

    response = await client.patch(
        f"/api/app/tasks/{task_id}", headers=editor.headers, json={"title": "编辑过"}
    )
    assert response.status_code == 200, response.text

    response = await client.patch(
        f"/api/app/tasks/{task_id}", headers=viewer.headers, json={"title": "只读改"}
    )
    assert response.status_code == 403

    response = await client.delete(f"/api/app/tasks/{task_id}", headers=viewer.headers)
    assert response.status_code == 403

    response = await client.post(
        "/api/app/tasks",
        headers=viewer.headers,
        json={"title": "只读建任务", "project_id": str(project_id)},
    )
    assert response.status_code == 403

    # viewer 可以读取项目任务。
    response = await client.get(
        f"/api/app/tasks?project_id={project_id}", headers=viewer.headers
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [task_id]
    response = await client.get(f"/api/app/tasks/{task_id}", headers=viewer.headers)
    assert response.status_code == 200

    # 非成员连项目都看不到。
    for path in (
        f"/api/app/tasks?project_id={project_id}",
        f"/api/app/projects/{project_id}/members",
    ):
        response = await client.get(path, headers=outsider.headers)
        assert response.status_code == 404
    response = await client.get(f"/api/app/tasks/{task_id}", headers=outsider.headers)
    assert response.status_code == 404

    # 成员的个人任务不会被其他成员看到。
    response = await client.post(
        "/api/app/tasks", headers=viewer.headers, json={"title": "只读的私人任务"}
    )
    assert response.status_code == 201
    personal_id = response.json()["id"]
    response = await client.get(f"/api/app/tasks/{personal_id}", headers=owner.headers)
    assert response.status_code == 404
    response = await client.get("/api/app/tasks", headers=owner.headers)
    assert personal_id not in [item["id"] for item in response.json()]


async def test_assignee_must_be_project_member(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[SharingUser]],
) -> None:
    owner = await make_user()
    editor = await make_user()
    outsider = await make_user()

    project = await _create_project(client, owner.headers)
    project_id = UUID(project["id"])
    await _add_member(project_id, editor.id, "editor")

    response = await client.post(
        "/api/app/tasks",
        headers=editor.headers,
        json={
            "title": "指派给创建者",
            "project_id": str(project_id),
            "assignee_user_id": str(owner.id),
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["assignee_id"] == str(owner.id)
    assert body["assignee_name"]
    task_id = body["id"]

    response = await client.post(
        "/api/app/tasks",
        headers=editor.headers,
        json={
            "title": "指派给外人",
            "project_id": str(project_id),
            "assignee_user_id": str(outsider.id),
        },
    )
    assert response.status_code == 422

    response = await client.patch(
        f"/api/app/tasks/{task_id}",
        headers=editor.headers,
        json={"assignee_user_id": str(outsider.id)},
    )
    assert response.status_code == 422

    response = await client.patch(
        f"/api/app/tasks/{task_id}",
        headers=editor.headers,
        json={"assignee_user_id": str(editor.id)},
    )
    assert response.status_code == 200
    assert response.json()["assignee_id"] == str(editor.id)

    # 个人任务只能指派给自己。
    response = await client.post(
        "/api/app/tasks",
        headers=editor.headers,
        json={"title": "私人任务", "assignee_user_id": str(owner.id)},
    )
    assert response.status_code == 422
    response = await client.post(
        "/api/app/tasks",
        headers=editor.headers,
        json={"title": "私人任务", "assignee_user_id": str(editor.id)},
    )
    assert response.status_code == 201


async def test_remove_member_and_leave_project(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[SharingUser]],
) -> None:
    owner = await make_user()
    editor = await make_user()
    viewer = await make_user()

    project = await _create_project(client, owner.headers)
    project_id = UUID(project["id"])
    await _add_member(project_id, editor.id, "editor")
    await _add_member(project_id, viewer.id, "viewer")

    response = await client.delete(
        f"/api/app/projects/{project_id}/members/{owner.id}", headers=owner.headers
    )
    assert response.status_code == 422

    response = await client.delete(
        f"/api/app/projects/{project_id}/members/{editor.id}", headers=viewer.headers
    )
    assert response.status_code == 403

    response = await client.delete(
        f"/api/app/projects/{project_id}/members/{editor.id}", headers=owner.headers
    )
    assert response.status_code == 204
    assert await _projects(client, editor.headers) == []
    response = await client.get(
        f"/api/app/tasks?project_id={project_id}", headers=editor.headers
    )
    assert response.status_code == 404

    # 成员可以自己退出。
    response = await client.delete(
        f"/api/app/projects/{project_id}/members/{viewer.id}", headers=viewer.headers
    )
    assert response.status_code == 204
    assert await _projects(client, viewer.headers) == []


async def test_owner_updates_member_role(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[SharingUser]],
) -> None:
    owner = await make_user()
    member = await make_user()

    project = await _create_project(client, owner.headers)
    project_id = UUID(project["id"])
    await _add_member(project_id, member.id, "editor")

    response = await client.patch(
        f"/api/app/projects/{project_id}/members/{member.id}",
        headers=owner.headers,
        json={"role": "viewer"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["role"] == "viewer"

    response = await client.patch(
        f"/api/app/projects/{project_id}/members/{owner.id}",
        headers=owner.headers,
        json={"role": "viewer"},
    )
    assert response.status_code == 422

    response = await client.patch(
        f"/api/app/projects/{project_id}/members/{member.id}",
        headers=member.headers,
        json={"role": "editor"},
    )
    assert response.status_code == 403
