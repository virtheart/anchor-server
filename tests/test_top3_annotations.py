"""「当前焦点」的 AI 注解：只解释、不改排序。

这些用例不 mock 数据库，只把「模型调用」换成一个固定 JSON，用来确认
「保存 Top 3 → 生成注解 → 组成变化就作废重生成」这条路径是真的走通。
"""

import json
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession
from app.models.task import Task
from app.models.top3_annotation import Top3Annotation
from app.services import top3_annotations as service


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


class _User:
    def __init__(self, user_id: UUID, headers: dict[str, str]) -> None:
        self.id = user_id
        self.headers = headers


async def _create_user() -> _User:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"top3-annotation-{uuid4().hex}@example.com",
            display_name="Annotation Tester",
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
        return _User(user.id, {"Authorization": f"Bearer {token}"})


@pytest.fixture
async def user() -> AsyncIterator[_User]:
    created = await _create_user()
    try:
        yield created
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id == created.id))
            await db.commit()


@pytest.fixture
def fake_model(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """把模型换成一个固定回答的桩：reasons 覆盖每条任务，flags 一条。

    返回的 dict 让用例可以读出「这次到底有没有真的调用模型」。
    """

    state: dict[str, object] = {"calls": 0, "prompts": []}

    class _Config:
        ready = True
        model = "test-model"

    async def _fake_request(config: object, prompt: str) -> dict[str, object]:
        state["calls"] = int(state["calls"]) + 1
        state["prompts"].append(prompt)  # type: ignore[union-attr]
        ids = [line.split("id=")[1].split("，")[0] for line in prompt.splitlines() if "id=" in line]
        # 只有 Top 3 那一段带序号，候选池是「- 」开头；这里取前三条即可。
        body = {
            "reasons": [
                {"task_id": task_id, "reason": "这条拖了两天，今天再不动就来不及"}
                for task_id in ids[:3]
            ],
            "flags": ["三件加起来约 6 小时，今天只剩 90 分钟"],
        }
        return {
            "model": "test-model",
            "choices": [{"message": {"content": json.dumps(body, ensure_ascii=False)}}],
        }

    async def _fake_settings(db: object) -> _Config:
        return _Config()

    monkeypatch.setattr(service, "_request_deepseek", _fake_request)
    monkeypatch.setattr(service, "get_assistant_settings", _fake_settings)
    return state


async def _create_task(client: httpx.AsyncClient, headers: dict[str, str], title: str) -> str:
    response = await client.post(
        "/api/app/tasks",
        json={"title": title, "scheduled_on": date.today().isoformat()},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _save_top3(
    client: httpx.AsyncClient, headers: dict[str, str], task_ids: list[str]
) -> None:
    response = await client.put(
        "/api/app/top3",
        json={"date": date.today().isoformat(), "task_ids": task_ids},
        headers=headers,
    )
    assert response.status_code == 200, response.text


def test_validate_drops_unknown_and_empty() -> None:
    payload = {
        "reasons": [
            {"task_id": "keep", "reason": "  逾期两天，今天必须收尾  "},
            {"task_id": "unknown", "reason": "不该保留"},
            {"task_id": "keep2", "reason": " "},
            {"task_id": "keep", "reason": "重复的以最后一次为准"},
        ],
        "flags": ["只留两条", "只留两条", "", 123, "第二条", "第三条会被截掉"],
    }

    validated = service._validate(payload, {"keep", "keep2"})
    assert validated is not None
    reasons, flags = validated
    assert reasons == {"keep": "重复的以最后一次为准"}
    assert flags == ["只留两条", "第二条"]


def test_validate_rejects_payload_without_any_reason() -> None:
    assert service._validate({"reasons": [], "flags": []}, {"a"}) is None
    assert service._validate({"reasons": [{"task_id": "x", "reason": "不在目标里"}]}, {"a"}) is None
    assert service._validate("not a dict", {"a"}) is None


async def test_annotations_endpoint_is_disabled_when_flag_off(
    client: httpx.AsyncClient, user: _User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "top3_annotations_enabled", False)

    response = await client.get(
        "/api/app/top3/annotations",
        params={"date": date.today().isoformat()},
        headers=user.headers,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "disabled"


async def test_saving_top3_writes_annotations(
    client: httpx.AsyncClient, user: _User, fake_model: dict[str, object]
) -> None:
    ids = [
        await _create_task(client, user.headers, "写周报"),
        await _create_task(client, user.headers, "评审方案"),
    ]
    await _save_top3(client, user.headers, ids)

    response = await client.get(
        "/api/app/top3/annotations",
        params={"date": date.today().isoformat()},
        headers=user.headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert set(body["reasons"]) == set(ids)
    assert body["flags"] == ["三件加起来约 6 小时，今天只剩 90 分钟"]
    assert int(fake_model["calls"]) == 1

    # 理由被截到 40 字以内，前端不需要再截。
    assert all(len(text) <= 40 for text in body["reasons"].values())


async def test_changing_composition_regenerates_annotations(
    client: httpx.AsyncClient, user: _User, fake_model: dict[str, object]
) -> None:
    first = await _create_task(client, user.headers, "写周报")
    second = await _create_task(client, user.headers, "评审方案")
    await _save_top3(client, user.headers, [first])
    assert int(fake_model["calls"]) == 1

    # 同一批任务重新保存（哪怕顺序不变）不该重新计费。
    await _save_top3(client, user.headers, [first])
    assert int(fake_model["calls"]) == 1

    # 换一批任务：旧注解解释的是另一件事，必须作废重生成。
    await _save_top3(client, user.headers, [second])
    assert int(fake_model["calls"]) == 2

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(Top3Annotation).where(Top3Annotation.app_user_id == user.id)
            )
        ).scalars().all()
    assert len(rows) == 1
    assert set(rows[0].reasons) == {second}


async def test_failed_annotation_does_not_retry_on_read(
    client: httpx.AsyncClient, user: _User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型挂了就落 failed，重复读接口不再触发调用，避免反复计费。"""

    calls = {"count": 0}

    class _Config:
        ready = True
        model = "test-model"

    async def _boom(config: object, prompt: str) -> dict[str, object]:
        calls["count"] += 1
        raise RuntimeError("model down")

    async def _fake_settings(db: object) -> _Config:
        return _Config()

    monkeypatch.setattr(service, "_request_deepseek", _boom)
    monkeypatch.setattr(service, "get_assistant_settings", _fake_settings)

    ids = [await _create_task(client, user.headers, "写周报")]
    await _save_top3(client, user.headers, ids)
    assert calls["count"] == 1

    for _ in range(2):
        response = await client.get(
            "/api/app/top3/annotations",
            params={"date": date.today().isoformat()},
            headers=user.headers,
        )
        assert response.json()["status"] == "failed"

    assert calls["count"] == 1


async def test_annotation_of_other_user_is_not_visible(
    client: httpx.AsyncClient, user: _User, fake_model: dict[str, object]
) -> None:
    ids = [await _create_task(client, user.headers, "写周报")]
    await _save_top3(client, user.headers, ids)

    other = await _create_user()
    try:
        response = await client.get(
            "/api/app/top3/annotations",
            params={"date": date.today().isoformat()},
            headers=other.headers,
        )
        assert response.status_code == 200
        # 别人的天数还没生成；这里只关心 reasons 是空的，不能串号。
        assert response.json()["reasons"] == {}
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id == other.id))
            await db.commit()


async def test_task_list_stays_rule_sorted_when_annotations_exist(
    client: httpx.AsyncClient, user: _User, fake_model: dict[str, object]
) -> None:
    """注解只解释，不重排：保存时的顺序原样返回。"""
    ids = [
        await _create_task(client, user.headers, "第三件"),
        await _create_task(client, user.headers, "第一件"),
    ]
    await _save_top3(client, user.headers, ids)
    await client.get(
        "/api/app/top3/annotations",
        params={"date": date.today().isoformat()},
        headers=user.headers,
    )

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(Task)
                .where(Task.id.in_([UUID(item) for item in ids]))
                .order_by(Task.top3_position)
            )
        ).scalars().all()
    assert [str(row.id) for row in rows] == ids
