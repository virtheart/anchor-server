import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.services import assistant as assistant_service


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _fake_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_: str) -> object | None:
        return None

    monkeypatch.setattr(assistant_service, "_call_deepseek", _none)


class AssistantUser:
    def __init__(self, user_id: UUID, headers: dict[str, str]) -> None:
        self.id = user_id
        self.headers = headers


async def _create_user() -> AssistantUser:
    async with SessionLocal() as db:
        user = AppUser(email=f"assistant-{uuid4().hex}@example.com", display_name="计划测试")
        db.add(user)
        await db.flush()
        db.add(
            AppUserProfile(
                app_user_id=user.id,
                age=30,
                gender="undisclosed",
                work_start=datetime(2026, 1, 1, 9).time(),
                work_end=datetime(2026, 1, 1, 18).time(),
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
        return AssistantUser(
            user.id,
            {"Authorization": f"Bearer {token}"},
        )


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[[], Awaitable[AssistantUser]]]:
    created: list[AssistantUser] = []

    async def factory() -> AssistantUser:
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


async def _create_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    title: str,
    priority: int,
    duration: int | None,
    day: str,
) -> dict:
    payload: dict[str, object] = {
        "title": title,
        "scheduled_on": day,
        "priority": priority,
    }
    if duration is not None:
        payload["duration_minutes"] = duration
    response = await client.post("/api/app/tasks", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def test_plan_falls_back_to_heuristic(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    deep = await _create_task(
        client, user.headers, title="写发布简报", priority=1, duration=60, day=day
    )
    shallow = await _create_task(
        client, user.headers, title="回复邮件", priority=3, duration=30, day=day
    )

    response = await client.post(
        "/api/app/assistant/plan", headers=user.headers, json={"date": day}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "heuristic"
    assert data["date"] == day
    assert [block["task_id"] for block in data["blocks"] if block["kind"] != "break"] == [
        deep["id"],
        shallow["id"],
    ]
    assert data["blocks"][0]["kind"] == "focus"
    assert data["blocks"][0]["start"] == "09:00"
    assert data["blocks"][0]["title"] == "写发布简报"


async def test_plan_uses_deepseek_and_sorts_blocks(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    first = await _create_task(
        client, user.headers, title="准备评审", priority=2, duration=45, day=day
    )
    second = await _create_task(
        client, user.headers, title="整理周报", priority=3, duration=30, day=day
    )

    async def _fake(_: str) -> object:
        return {
            "summary": "上午专注评审，下午收尾周报。",
            "blocks": [
                {
                    "task_id": second["id"],
                    "title": "模型编造标题",
                    "start": "14:00",
                    "duration_minutes": 30,
                    "kind": "task",
                },
                {
                    "task_id": first["id"],
                    "title": "模型编造标题",
                    "start": "09:00",
                    "duration_minutes": 45,
                    "kind": "focus",
                },
                {
                    "task_id": None,
                    "start": "12:00",
                    "duration_minutes": 60,
                    "kind": "break",
                },
            ],
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)

    response = await client.post(
        "/api/app/assistant/plan", headers=user.headers, json={"date": day}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "deepseek"
    assert data["summary"] == "上午专注评审，下午收尾周报。"
    assert [block["start"] for block in data["blocks"]] == ["09:00", "12:00", "14:00"]
    assert data["blocks"][0]["title"] == "准备评审"
    assert data["blocks"][2]["title"] == "整理周报"
    assert data["blocks"][1]["title"] == "午休"


async def test_plan_drops_unknown_task_ids(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    await _create_task(client, user.headers, title="真实任务", priority=2, duration=45, day=day)

    async def _fake(_: str) -> object:
        return {
            "summary": "编造内容",
            "blocks": [
                {
                    "task_id": str(uuid4()),
                    "start": "09:00",
                    "duration_minutes": 45,
                    "kind": "focus",
                }
            ],
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)

    response = await client.post(
        "/api/app/assistant/plan", headers=user.headers, json={"date": day}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "heuristic"
    assert data["blocks"][0]["title"] == "真实任务"


async def test_plan_empty_day_skips_model(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    called = False

    async def _fake(_: str) -> object:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)

    response = await client.post("/api/app/assistant/plan", headers=user.headers, json={})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "heuristic"
    assert data["blocks"] == []
    assert called is False


async def test_plan_daily_quota(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    monkeypatch.setattr(settings, "assistant_daily_limit", 1)

    first = await client.post("/api/app/assistant/plan", headers=user.headers, json={})
    assert first.status_code == 200, first.text
    second = await client.post("/api/app/assistant/plan", headers=user.headers, json={})
    assert second.status_code == 429
    assert "次数已用完" in second.json()["detail"]
