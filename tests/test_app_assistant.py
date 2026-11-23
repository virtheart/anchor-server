import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, func, select

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.core.redis import redis
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.assistant import AssistantUsage
from app.services import assistant as assistant_service
from app.services.assistant_settings import AssistantSettings


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _fake_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_config, _prompt, usage=None) -> object | None:
        return None

    monkeypatch.setattr(assistant_service, "_call_deepseek", _none)


class AssistantUser:
    def __init__(self, user_id: UUID, headers: dict[str, str]) -> None:
        self.id = user_id
        self.headers = headers


async def _create_user() -> AssistantUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"assistant-{uuid4().hex}@example.com",
            display_name="计划测试",
            cohort="beta",
        )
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
    at: str | None = None,
) -> dict:
    payload: dict[str, object] = {
        "title": title,
        "scheduled_on": day,
        "priority": priority,
    }
    if duration is not None:
        payload["duration_minutes"] = duration
    if at is not None:
        payload["scheduled_time"] = at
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
    assert data["aigc"] is None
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

    async def _fake(_config, _prompt, usage=None) -> object:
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
    assert data["aigc"]["label"] == "AIGC"
    assert data["aigc"]["content_producer"] == "贵州云轻软网络科技有限公司"
    assert data["summary"] == "上午专注评审，下午收尾周报。"
    assert [block["start"] for block in data["blocks"]] == ["09:00", "12:00", "14:00"]
    assert data["blocks"][0]["title"] == "准备评审"
    assert data["blocks"][2]["title"] == "整理周报"
    assert data["blocks"][1]["title"] == "午休"


async def test_plan_pins_tasks_that_already_have_time(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    fixed = await _create_task(
        client, user.headers, title="客户电话", priority=2, duration=30, day=day, at="15:00"
    )
    loose = await _create_task(
        client, user.headers, title="写周报", priority=3, duration=45, day=day
    )
    prompts: list[str] = []

    async def _fake(_config, prompt, usage=None) -> object:
        prompts.append(prompt)
        return {
            "summary": "固定安排不动，其余绕开。",
            "blocks": [
                {
                    "task_id": fixed["id"],
                    "start": "09:00",
                    "duration_minutes": 30,
                    "kind": "focus",
                },
                {
                    "task_id": loose["id"],
                    "start": "16:00",
                    "duration_minutes": 45,
                    "kind": "task",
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
    by_task = {block["task_id"]: block for block in data["blocks"] if block["task_id"] is not None}
    assert by_task[fixed["id"]]["start"] == "15:00"
    assert by_task[loose["id"]]["start"] == "16:00"
    assert '"scheduled_time": "15:00"' in prompts[0]


async def test_plan_heuristic_keeps_fixed_time_and_fills_gaps(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    fixed = await _create_task(
        client, user.headers, title="客户电话", priority=2, duration=60, day=day, at="14:00"
    )
    high = await _create_task(
        client, user.headers, title="写方案", priority=1, duration=60, day=day
    )

    response = await client.post(
        "/api/app/assistant/plan", headers=user.headers, json={"date": day}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "heuristic"
    blocks = [block for block in data["blocks"] if block["task_id"] is not None]
    assert [block["task_id"] for block in blocks] == [high["id"], fixed["id"]]
    assert blocks[0]["start"] == "09:00"
    assert blocks[1]["start"] == "14:00"
    assert blocks[1]["title"] == "客户电话"


async def test_plan_drops_unknown_task_ids(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    await _create_task(client, user.headers, title="真实任务", priority=2, duration=45, day=day)

    async def _fake(_config, _prompt, usage=None) -> object:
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

    async def _fake(_config, _prompt, usage=None) -> object:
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

    async def _limits(_db):
        return AssistantSettings(free_daily_points=2)

    monkeypatch.setattr("app.api.app_assistant.get_assistant_settings", _limits)
    await redis.delete(f"assistant:free:{user.id}:{date.today().isoformat()}")

    first = await client.post("/api/app/assistant/plan", headers=user.headers, json={})
    assert first.status_code == 200, first.text
    second = await client.post("/api/app/assistant/plan", headers=user.headers, json={})
    assert second.status_code == 402
    assert second.json()["detail"]["code"] == "ai_quota_exhausted"
    await redis.delete(f"assistant:free:{user.id}:{date.today().isoformat()}")


async def test_chat_validates_actions_and_records_usage(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    day = date.today()
    task = await _create_task(
        client,
        user.headers,
        title="准备周会",
        priority=2,
        duration=45,
        day=day.isoformat(),
    )

    async def _fake(_config, _prompt, usage=None) -> object:
        return {
            "reply": "把周会准备挪到明天上午，并优先处理。",
            "actions": [
                {
                    "type": "move_task",
                    "task_id": task["id"],
                    "scheduled_on": (day + timedelta(days=1)).isoformat(),
                    "scheduled_time": "09:30",
                },
                {"type": "set_priority", "task_id": task["id"], "priority": 1},
                {"type": "complete_task", "task_id": task["id"]},
                {
                    "type": "create_task",
                    "title": "补充会议材料",
                    "scheduled_on": (day + timedelta(days=1)).isoformat(),
                    "priority": 2,
                },
                {"type": "move_task", "task_id": str(uuid4()), "scheduled_on": day.isoformat()},
            ],
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)

    response = await client.post(
        "/api/app/assistant/chat",
        headers=user.headers,
        json={"messages": [{"role": "user", "content": "帮我把周会准备挪到明天"}]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "deepseek"
    assert data["aigc"]["label"] == "AIGC"
    assert data["reply"].startswith("把周会准备")
    assert [action["type"] for action in data["actions"]] == [
        "move_task",
        "set_priority",
        "complete_task",
        "create_task",
    ]
    assert data["actions"][0]["scheduled_on"] == (day + timedelta(days=1)).isoformat()
    assert data["actions"][0]["scheduled_time"] == "09:30"
    assert data["actions"][3]["project_id"] is None

    async with SessionLocal() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(AssistantUsage)
            .where(AssistantUsage.app_user_id == user.id, AssistantUsage.kind == "chat")
        )
    assert count == 1


async def test_chat_falls_back_when_model_unavailable(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
) -> None:
    user = await make_user()
    await _create_task(
        client,
        user.headers,
        title="写周报",
        priority=1,
        duration=30,
        day=date.today().isoformat(),
    )
    response = await client.post(
        "/api/app/assistant/chat",
        headers=user.headers,
        json={"messages": [{"role": "user", "content": "今天先做什么？"}]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "heuristic"
    assert data["actions"] == []
    assert "写周报" in data["reply"]


async def test_breakdown_uses_task_and_steps(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    task = await _create_task(
        client,
        user.headers,
        title="准备产品评审",
        priority=1,
        duration=60,
        day=date.today().isoformat(),
    )

    async def _fake(_config, _prompt, usage=None) -> object:
        return {
            "summary": "先梳理目标，再收集材料，最后彩排。",
            "steps": [
                {"title": "梳理评审目标", "minutes": 15},
                {"title": "收集数据与截图", "minutes": 30},
                {"title": "彩排演示", "minutes": 20},
            ],
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)
    response = await client.post(
        "/api/app/assistant/breakdown",
        headers=user.headers,
        json={"task_id": task["id"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "deepseek"
    assert data["aigc"]["label"] == "AIGC"
    assert data["task_id"] == task["id"]
    assert [step["title"] for step in data["steps"]] == [
        "梳理评审目标",
        "收集数据与截图",
        "彩排演示",
    ]


async def test_breakdown_rejects_foreign_task(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
) -> None:
    owner = await make_user()
    other = await make_user()
    task = await _create_task(
        client,
        owner.headers,
        title="私有任务",
        priority=2,
        duration=30,
        day=date.today().isoformat(),
    )
    response = await client.post(
        "/api/app/assistant/breakdown",
        headers=other.headers,
        json={"task_id": task["id"]},
    )
    assert response.status_code == 404


async def test_brain_dump_drops_unknown_project_and_date(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()

    async def _fake(_config, _prompt, usage=None) -> object:
        return {
            "tasks": [
                {
                    "title": "给客户回电话",
                    "scheduled_on": (date.today() + timedelta(days=1)).isoformat(),
                    "scheduled_time": "10:00",
                    "priority": 2,
                    "project_id": str(uuid4()),
                },
                {"title": "整理报销", "scheduled_on": "not-a-date", "priority": 9},
            ]
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)
    response = await client.post(
        "/api/app/assistant/brain-dump",
        headers=user.headers,
        json={"text": "明天十点给客户回电话；整理报销"},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "deepseek"
    assert data["aigc"]["label"] == "AIGC"
    assert [task["title"] for task in data["tasks"]] == ["给客户回电话", "整理报销"]
    assert data["tasks"][0]["project_id"] is None
    assert data["tasks"][0]["scheduled_time"] == "10:00"
    assert data["tasks"][1]["scheduled_on"] is None
    assert data["tasks"][1]["priority"] == 4


async def test_rebalance_keeps_only_owned_moves(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    today = date.today()
    first = await _create_task(
        client, user.headers, title="重任务", priority=2, duration=120, day=today.isoformat()
    )
    await _create_task(
        client, user.headers, title="轻任务", priority=4, duration=30, day=today.isoformat()
    )
    target = (today + timedelta(days=2)).isoformat()

    async def _fake(_config, _prompt, usage=None) -> object:
        return {
            "summary": "把重任务挪到后天。",
            "moves": [
                {"task_id": first["id"], "scheduled_on": target},
                {"task_id": str(uuid4()), "scheduled_on": target},
                {"task_id": first["id"], "scheduled_on": today.isoformat()},
            ],
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)
    response = await client.post("/api/app/assistant/rebalance", headers=user.headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"] == "deepseek"
    assert data["aigc"]["label"] == "AIGC"
    assert len(data["moves"]) == 1
    assert data["moves"][0]["task_id"] == first["id"]
    assert data["moves"][0]["from_on"] == today.isoformat()
    assert data["moves"][0]["to_on"] == target


def test_parse_deepseek_response_captures_usage() -> None:
    data = {
        "model": "deepseek-chat",
        "usage": {"prompt_tokens": 321, "completion_tokens": 45},
        "choices": [{"message": {"content": '{"reply": "好"}'}}],
    }
    usage = assistant_service.LLMUsage()
    payload = assistant_service._parse_deepseek_response(data, usage, "deepseek-chat")
    assert payload == {"reply": "好"}
    assert usage.model == "deepseek-chat"
    assert usage.prompt_tokens == 321
    assert usage.completion_tokens == 45


async def test_plan_records_deepseek_tokens(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    day = date.today().isoformat()
    task = await _create_task(
        client, user.headers, title="记录用量", priority=2, duration=30, day=day
    )

    async def _fake(_config, _prompt, usage=None) -> object:
        if usage is not None:
            usage.model = "deepseek-chat"
            usage.prompt_tokens = 333
            usage.completion_tokens = 22
        return {
            "summary": "安排好了。",
            "blocks": [
                {
                    "task_id": task["id"],
                    "start": "09:00",
                    "duration_minutes": 30,
                    "kind": "task",
                }
            ],
        }

    monkeypatch.setattr(assistant_service, "_call_deepseek", _fake)
    response = await client.post(
        "/api/app/assistant/plan", headers=user.headers, json={"date": day}
    )
    assert response.status_code == 200, response.text

    async with SessionLocal() as db:
        row = await db.scalar(
            select(AssistantUsage)
            .where(AssistantUsage.app_user_id == user.id)
            .order_by(AssistantUsage.created_at.desc())
        )
    assert row is not None
    assert row.source == "deepseek"
    assert row.model == "deepseek-chat"
    assert row.prompt_tokens == 333
    assert row.completion_tokens == 22


async def test_standard_cohort_cannot_use_assistant(
    client: httpx.AsyncClient,
    make_user: Callable[[], Awaitable[AssistantUser]],
) -> None:
    user = await make_user()
    async with SessionLocal() as db:
        row = await db.get(AppUser, user.id)
        assert row is not None
        row.cohort = "standard"
        await db.commit()

    response = await client.post("/api/app/assistant/plan", headers=user.headers, json={})
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "ai_unavailable"
