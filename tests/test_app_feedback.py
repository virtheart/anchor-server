import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.core.redis import redis
from app.models.app_user import AppUser, AppUserSession


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


class FeedbackUser:
    def __init__(self, user_id: UUID, headers: dict[str, str]) -> None:
        self.id = user_id
        self.headers = headers


async def _create_user() -> FeedbackUser:
    async with SessionLocal() as db:
        user = AppUser(email=f"feedback-{uuid4().hex}@example.com", display_name="反馈测试")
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
        return FeedbackUser(user.id, {"Authorization": f"Bearer {token}"})


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[FeedbackUser]]]:
    created: list[FeedbackUser] = []

    async def factory() -> FeedbackUser:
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
        for user in created:
            await redis.delete(f"feedback:{user.id}:{datetime.now(UTC).date().isoformat()}")


async def test_feedback_requires_auth(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/app/feedback")
    assert response.status_code == 401


async def test_submit_and_list_feedback(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[FeedbackUser]],
) -> None:
    user = await make_user()

    response = await client.post(
        "/api/app/feedback",
        headers=user.headers,
        json={
            "category": "bug",
            "content": "  今日页面偶尔空白  ",
            "contact": " wx-anchor ",
            "page": "today",
            "app_version": "1.0.0",
            "platform": "android",
        },
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["category"] == "bug"
    assert created["content"] == "今日页面偶尔空白"
    assert created["contact"] == "wx-anchor"
    assert created["status"] == "open"
    assert created["resolved_at"] is None

    listing = await client.get("/api/app/feedback", headers=user.headers)
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == created["id"]


async def test_feedback_rejects_short_content(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[FeedbackUser]],
) -> None:
    user = await make_user()
    response = await client.post(
        "/api/app/feedback",
        headers=user.headers,
        json={"category": "idea", "content": "太短"},
    )
    assert response.status_code == 422


async def test_feedback_daily_limit(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[FeedbackUser]],
) -> None:
    user = await make_user()
    for index in range(5):
        response = await client.post(
            "/api/app/feedback",
            headers=user.headers,
            json={"content": f"第 {index} 条反馈内容"},
        )
        assert response.status_code == 201, response.text

    blocked = await client.post(
        "/api/app/feedback",
        headers=user.headers,
        json={"content": "第六条反馈内容"},
    )
    assert blocked.status_code == 429


async def test_feedback_isolated_between_users(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[FeedbackUser]],
) -> None:
    first = await make_user()
    second = await make_user()
    await client.post(
        "/api/app/feedback",
        headers=first.headers,
        json={"content": "只属于第一个用户的反馈"},
    )
    listing = await client.get("/api/app/feedback", headers=second.headers)
    assert listing.status_code == 200
    assert listing.json()["total"] == 0


async def test_feedback_notifies_configured_recipient(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[FeedbackUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    sent: list[dict[str, object]] = []

    async def fake_notify(config, **kwargs) -> None:
        sent.append({"config": config, **kwargs})

    monkeypatch.setattr("app.api.app_feedback.send_feedback_notification", fake_notify)

    response = await client.post(
        "/api/app/feedback",
        headers=user.headers,
        json={"category": "bug", "content": "通知邮件应该发送到配置的邮箱"},
    )
    assert response.status_code == 201, response.text
    assert len(sent) == 1
    assert sent[0]["to"] == "chenchun@virtheart.com"
    assert sent[0]["category"] == "bug"
    assert sent[0]["content"] == "通知邮件应该发送到配置的邮箱"

