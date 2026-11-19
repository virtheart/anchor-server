"""账号状态的实时下发：后台开通会员后，在线 App 应该立刻收到新状态。

WebSocket 本身走的是进程内订阅表，这里直接订阅 [notification_hub] 拿到
待发消息，等价于一个在线连接，比真起一条 WebSocket 更好断言。
"""

import asyncio
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminSession, AdminUser
from app.models.app_user import AppUser, AppUserSession
from app.models.notification import Notification
from app.services.account_push import build_account_payload, push_account
from app.services.notification_hub import notification_hub


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


class TargetUser:
    def __init__(self, user_id: UUID, headers: dict[str, str]) -> None:
        self.id = user_id
        self.headers = headers


async def _create_user() -> TargetUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"push-{uuid4().hex}@example.com", display_name="实时测试"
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
        return TargetUser(user.id, {"Authorization": f"Bearer {token}"})


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[TargetUser]]]:
    created: list[TargetUser] = []

    async def factory() -> TargetUser:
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


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[dict[str, str]]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        record = AdminUser(
            email=f"push-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="运营",
            role="superadmin",
        )
        db.add(record)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=record.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = record.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield {"x-csrf-token": csrf_token}
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


def _drain(queue: asyncio.Queue[dict]) -> list[dict]:
    messages: list[dict] = []
    while True:
        try:
            messages.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return messages


async def test_build_account_payload_matches_me_shape(
    make_user: Callable[[], Awaitable[TargetUser]],
) -> None:
    user = await make_user()
    async with SessionLocal() as db:
        record = await db.get(AppUser, user.id)
        assert record is not None
        payload = await build_account_payload(db, record, reason="test")

    assert payload["type"] == "account"
    assert payload["reason"] == "test"
    assert payload["user"]["id"] == str(user.id)
    assert payload["user"]["display_name"] == "实时测试"
    # 免费用户也要带 membership，客户端才能把「Pro 到期」这种变化覆盖回去。
    assert payload["membership"]["plan"] == "free"
    assert payload["membership"]["active"] is False
    assert payload["membership"]["expires_at"] is None


async def test_admin_grant_pushes_account_and_notification(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: Callable[[], Awaitable[TargetUser]],
) -> None:
    user = await make_user()
    queue = notification_hub.subscribe(user.id)
    try:
        response = await client.post(
            "/api/admin/membership/grants",
            headers=admin,
            json={"app_user_id": str(user.id), "duration_days": 30, "note": "pytest"},
        )
        assert response.status_code == 201, response.text
        messages = _drain(queue)
    finally:
        notification_hub.unsubscribe(user.id, queue)

    account = [item for item in messages if item["type"] == "account"]
    assert account, messages
    assert account[-1]["reason"] == "membership_grant"
    assert account[-1]["membership"]["plan"] == "pro"
    assert account[-1]["membership"]["active"] is True
    assert account[-1]["membership"]["expires_at"] is not None

    pushed = [item for item in messages if item["type"] == "notification"]
    assert pushed, messages
    assert pushed[0]["notification"]["kind"] == "membership"


async def test_grant_leaves_a_membership_notification(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: Callable[[], Awaitable[TargetUser]],
) -> None:
    user = await make_user()
    response = await client.post(
        "/api/admin/membership/grants",
        headers=admin,
        json={"app_user_id": str(user.id), "duration_days": 7},
    )
    assert response.status_code == 201, response.text

    async with SessionLocal() as db:
        items = (
            await db.scalars(
                select(Notification).where(
                    Notification.app_user_id == user.id,
                    Notification.kind == "membership",
                )
            )
        ).all()
    assert len(items) == 1
    assert items[0].read_at is None
    assert items[0].data["duration_days"] == 7


async def test_disabled_account_is_pushed(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: Callable[[], Awaitable[TargetUser]],
) -> None:
    user = await make_user()
    queue = notification_hub.subscribe(user.id)
    try:
        response = await client.patch(
            f"/api/admin/app-users/{user.id}",
            headers=admin,
            json={"status": "disabled"},
        )
        assert response.status_code == 200, response.text
        messages = _drain(queue)
    finally:
        notification_hub.unsubscribe(user.id, queue)

    account = [item for item in messages if item["type"] == "account"]
    assert account, messages
    assert account[-1]["reason"] == "account_status"
    assert account[-1]["user"]["status"] == "disabled"


async def test_push_account_ignores_unknown_user() -> None:
    async with SessionLocal() as db:
        # 用户已经被删掉时推送只是静默跳过，不能让后台接口报错。
        await push_account(db, uuid4(), reason="test")
