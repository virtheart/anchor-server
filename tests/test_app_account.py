import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import hash_app_password
from app.models.app_user import AppUser, AppUserSession
from app.models.notification import Notification
from app.models.task import Task


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class AccountUser:
    id: UUID
    email: str
    session_ids: list[UUID]
    tokens: list[str]

    def headers(self, index: int = 0) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[index]}"}


async def _create_user(*, password: str | None = None) -> AccountUser:
    async with SessionLocal() as db:
        email = f"account-{uuid4().hex}@example.com"
        user = AppUser(
            email=email,
            display_name="账号测试",
            password_hash=hash_app_password(password) if password else None,
        )
        db.add(user)
        await db.flush()
        session_ids: list[UUID] = []
        tokens: list[str] = []
        for index in range(2):
            session = AppUserSession(
                app_user_id=user.id,
                refresh_token_hash=secrets.token_hex(32),
                expires_at=datetime.now(UTC) + timedelta(days=1),
                device_name=f"pytest-{index}",
            )
            db.add(session)
            await db.flush()
            token, _ = create_access_token(user_id=user.id, session_id=session.id)
            session_ids.append(session.id)
            tokens.append(token)
        await db.commit()
        return AccountUser(
            id=user.id,
            email=email,
            session_ids=session_ids,
            tokens=tokens,
        )


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[..., Awaitable[AccountUser]]]:
    created: list[AccountUser] = []

    async def factory(*, password: str | None = None) -> AccountUser:
        user = await _create_user(password=password)
        created.append(user)
        return user

    try:
        yield factory
    finally:
        async with SessionLocal() as db:
            for user in reversed(created):
                await db.execute(delete(AppUser).where(AppUser.id == user.id))
            await db.commit()


async def test_list_and_revoke_sessions(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AccountUser]],
) -> None:
    user = await make_user()

    response = await client.get("/api/app/account/sessions", headers=user.headers(0))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 2
    assert {item["id"] for item in items} == {str(item) for item in user.session_ids}
    current = next(item for item in items if item["current"])
    assert current["id"] == str(user.session_ids[0])

    response = await client.delete(
        f"/api/app/account/sessions/{user.session_ids[1]}", headers=user.headers(0)
    )
    assert response.status_code == 204, response.text

    me = await client.get("/api/auth/me", headers=user.headers(1))
    assert me.status_code == 401

    response = await client.delete("/api/app/account/sessions", headers=user.headers(0))
    assert response.status_code == 204, response.text
    listing = await client.get("/api/app/account/sessions", headers=user.headers(0))
    assert listing.status_code == 200, listing.text
    assert len(listing.json()["items"]) == 1

    response = await client.delete(
        f"/api/app/account/sessions/{user.session_ids[0]}", headers=user.headers(0)
    )
    assert response.status_code == 204, response.text
    me = await client.get("/api/auth/me", headers=user.headers(0))
    assert me.status_code == 401


async def test_change_email_binds_new_address_and_revokes_devices(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AccountUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    new_email = f"changed-{uuid4().hex}@example.com"
    sent: dict[str, str] = {}

    async def fake_send(db, config, *, to, code, ttl_seconds):  # noqa: ANN001
        sent["to"] = to
        sent["code"] = code

    monkeypatch.setattr("app.api.app_account.send_verification_code_email", fake_send)

    response = await client.post(
        "/api/app/account/contact/codes",
        headers=user.headers(0),
        json={"channel": "email", "target": new_email},
    )
    assert response.status_code == 200, response.text
    assert sent["to"] == new_email

    response = await client.put(
        "/api/app/account/contact",
        headers=user.headers(0),
        json={"channel": "email", "target": new_email, "code": sent["code"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["user"]["email"] == new_email

    listing = await client.get("/api/app/account/sessions", headers=user.headers(0))
    assert listing.status_code == 200, listing.text
    assert len(listing.json()["items"]) == 1
    other = await client.get("/api/auth/me", headers=user.headers(1))
    assert other.status_code == 401

    same = await client.post(
        "/api/app/account/contact/codes",
        headers=user.headers(0),
        json={"channel": "email", "target": new_email},
    )
    assert same.status_code == 400


async def test_change_email_rejects_other_account(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AccountUser]],
) -> None:
    owner = await make_user()
    other = await make_user()

    response = await client.post(
        "/api/app/account/contact/codes",
        headers=owner.headers(0),
        json={"channel": "email", "target": other.email.upper()},
    )
    assert response.status_code == 409


async def test_delete_account_requires_password(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AccountUser]],
) -> None:
    user = await make_user(password="Anchor-pass-12345")

    response = await client.post(
        "/api/app/account/delete",
        headers=user.headers(0),
        json={"password": "wrong-password"},
    )
    assert response.status_code == 403

    response = await client.post(
        "/api/app/account/delete",
        headers=user.headers(0),
        json={"password": "Anchor-pass-12345"},
    )
    assert response.status_code == 204, response.text

    me = await client.get("/api/auth/me", headers=user.headers(0))
    assert me.status_code == 401
    async with SessionLocal() as db:
        assert await db.get(AppUser, user.id) is None


async def test_export_contains_user_data_without_secrets(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AccountUser]],
) -> None:
    user = await make_user()
    response = await client.post(
        "/api/app/tasks",
        headers=user.headers(0),
        json={"title": "导出任务"},
    )
    assert response.status_code == 201, response.text

    async with SessionLocal() as db:
        db.add(
            Notification(
                app_user_id=user.id,
                kind="task_reminder",
                title="提醒",
                body="导出通知",
                dedupe_key=f"export:{uuid4().hex}",
                scheduled_for=datetime.now(UTC),
            )
        )
        await db.commit()
        task_id = await db.scalar(select(Task.id).where(Task.app_user_id == user.id))

    response = await client.get("/api/app/account/export", headers=user.headers(0))
    assert response.status_code == 200, response.text
    assert "attachment" in response.headers["content-disposition"]
    payload = response.json()
    assert payload["user"]["email"] == user.email
    assert "password_hash" not in payload["user"]
    assert [item["id"] for item in payload["tasks"]] == [str(task_id)]
    assert len(payload["notifications"]) == 1
    assert all("refresh_token_hash" not in item for item in payload["sessions"])


async def test_password_login_is_rate_limited(
    client: httpx.AsyncClient,
    make_user: Callable[..., Awaitable[AccountUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user(password="Anchor-pass-12345")
    monkeypatch.setattr(settings, "app_login_account_limit", 3)
    monkeypatch.setattr(settings, "app_login_ip_limit", 100000)

    body = {"identifier": user.email, "password": "wrong-password"}
    for _ in range(3):
        response = await client.post("/api/auth/password/login", json=body)
        assert response.status_code == 401

    blocked = await client.post("/api/auth/password/login", json=body)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0

    blocked = await client.post(
        "/api/auth/password/login",
        json={"identifier": user.email, "password": "Anchor-pass-12345"},
    )
    assert blocked.status_code == 429
