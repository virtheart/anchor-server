import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession
from app.models.membership import AppUserMembership
from app.models.task import Task

ZONE = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class InsightTestUser:
    id: UUID
    headers: dict[str, str]


async def _create_user(timezone: str = "Asia/Shanghai", *, pro: bool = True) -> InsightTestUser:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"insights-test-{uuid4().hex}@example.com",
            display_name="Insights Tester",
        )
        db.add(user)
        await db.flush()
        db.add(
            AppUserProfile(
                app_user_id=user.id,
                age=28,
                gender="other",
                focus_areas=["work"],
                work_start=time(9),
                work_end=time(18),
                energy_peak="morning",
                timezone=timezone,
                notifications_opt_in=True,
                task_reminders_enabled=True,
                onboarding_completed_at=datetime.now(UTC),
            )
        )
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        if pro:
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
        return InsightTestUser(
            id=user.id,
            headers={"Authorization": f"Bearer {token}"},
        )


async def _delete_user(user: InsightTestUser) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.commit()


@pytest.fixture
async def user() -> AsyncIterator[InsightTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


@pytest.fixture
async def other_user() -> AsyncIterator[InsightTestUser]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created)


def _monday(zone: ZoneInfo = ZONE) -> date:
    today = datetime.now(UTC).astimezone(zone).date()
    return today - timedelta(days=today.weekday())


def _local(day: date, hour: int, minute: int = 0, zone: ZoneInfo = ZONE) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=zone)


async def _create_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    title: str,
    *,
    project_id: str | None = None,
    priority: int = 4,
) -> UUID:
    payload: dict[str, object] = {"title": title, "priority": priority}
    if project_id is not None:
        payload["project_id"] = project_id
    response = await client.post("/api/app/tasks", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


async def _complete(task_id: UUID, moment: datetime) -> None:
    async with SessionLocal() as db:
        task = await db.get(Task, task_id)
        assert task is not None
        task.completed_at = moment.astimezone(UTC)
        await db.commit()


async def _create_project(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await client.post(
        "/api/app/projects",
        headers=headers,
        json={"name": "Studio", "color": "purple", "icon": "rocket"},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _completed_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    title: str,
    moment: datetime,
    *,
    project_id: str | None = None,
    priority: int = 4,
) -> UUID:
    task_id = await _create_task(client, headers, title, project_id=project_id, priority=priority)
    await _complete(task_id, moment)
    return task_id


async def _weeks(client: httpx.AsyncClient, headers: dict[str, str], count: int = 4) -> dict:
    response = await client.get("/api/app/insights/weeks", headers=headers, params={"count": count})
    assert response.status_code == 200, response.text
    return response.json()


async def _put_top3(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    day: date,
    task_ids: list[UUID],
) -> None:
    response = await client.put(
        "/api/app/top3",
        headers=headers,
        json={"date": day.isoformat(), "task_ids": [str(item) for item in task_ids]},
    )
    assert response.status_code == 200, response.text


async def test_weekly_insights_count_recurring_completions_by_occurrence_date(
    client: httpx.AsyncClient,
    user: InsightTestUser,
) -> None:
    previous_monday = _monday() - timedelta(days=7)
    response = await client.post(
        "/api/app/tasks",
        headers=user.headers,
        json={
            "title": "每日复盘",
            "scheduled_on": previous_monday.isoformat(),
            "repeat_kind": "daily",
        },
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]
    for offset in (0, 1):
        day = previous_monday + timedelta(days=offset)
        completed = await client.patch(
            f"/api/app/tasks/{task_id}",
            headers=user.headers,
            json={"done": True, "on": day.isoformat()},
        )
        assert completed.status_code == 200, completed.text

    data = await _weeks(client, user.headers)
    week = data["weeks"][1]
    assert week["week_start"] == previous_monday.isoformat()
    assert week["tasks_done"] == 2
    assert week["days"] == [1, 1, 0, 0, 0, 0, 0]
    assert week["active_days"] == 2


async def test_weekly_overview_counts_only_real_completions(
    client: httpx.AsyncClient,
    user: InsightTestUser,
    other_user: InsightTestUser,
) -> None:
    monday = _monday()
    project_id = await _create_project(client, user.headers)

    await _completed_task(
        client, user.headers, "周一方案", _local(monday, 9), project_id=project_id, priority=1
    )
    for hour in (10, 14, 15):
        await _completed_task(
            client, user.headers, f"周二任务 {hour}", _local(monday + timedelta(days=1), hour)
        )
    await _completed_task(
        client,
        user.headers,
        "周三晚饭后",
        _local(monday + timedelta(days=2), 20),
        project_id=project_id,
    )

    # 上一周：两条同一天完成，只算 2 个完成、1 个活跃日。
    previous_friday = monday - timedelta(days=3)
    await _completed_task(client, user.headers, "上周 A", _local(previous_friday, 9))
    await _completed_task(client, user.headers, "上周 B", _local(previous_friday, 11))

    # 完成后又取消 / 删除的任务都不应计入。
    reopened = await _create_task(client, user.headers, "被重新打开")
    await _complete(reopened, _local(monday + timedelta(days=1), 16))
    response = await client.patch(
        f"/api/app/tasks/{reopened}", headers=user.headers, json={"done": False}
    )
    assert response.status_code == 200, response.text

    removed = await _completed_task(
        client, user.headers, "被删除", _local(monday + timedelta(days=1), 11)
    )
    response = await client.delete(f"/api/app/tasks/{removed}", headers=user.headers)
    assert response.status_code == 204, response.text

    # 另一个用户的完成记录不能串进当前账号。
    await _completed_task(
        client,
        other_user.headers,
        "别人的任务",
        _local(monday + timedelta(days=1), 12),
    )

    data = await _weeks(client, user.headers)
    assert data["timezone"] == "Asia/Shanghai"
    week = data["weeks"][0]
    assert week["week_start"] == monday.isoformat()
    assert week["week_end"] == (monday + timedelta(days=6)).isoformat()
    assert week["tasks_done"] == 5
    assert week["days"] == [1, 3, 1, 0, 0, 0, 0]
    assert week["best_day"] == 2
    assert week["active_days"] == 3
    assert week["top3_days"] == 1
    today = datetime.now(UTC).astimezone(ZONE).date()
    assert week["top3_target"] == (today - monday).days + 1
    assert week["peak_start_hour"] == 9
    assert week["peak_end_hour"] == 12
    assert week["peak_count"] == 2
    assert week["insight_key"] == "morning"
    assert week["previous_tasks_done"] == 2
    assert week["previous_active_days"] == 1

    previous = data["weeks"][1]
    assert previous["week_start"] == (monday - timedelta(days=7)).isoformat()
    assert previous["tasks_done"] == 2
    assert previous["days"] == [0, 0, 0, 0, 2, 0, 0]

    response = await client.get(
        "/api/app/insights/weeks", headers=user.headers, params={"count": 9}
    )
    assert response.status_code == 422


async def test_weekly_top3_days_use_day_top3_records(
    client: httpx.AsyncClient,
    user: InsightTestUser,
) -> None:
    monday = _monday()
    # 周一只选了 2 件 Top 3，且都完成：旧口径（完成 >=3 件）会漏掉这一天。
    picked = [await _create_task(client, user.headers, f"周一重点 {i}") for i in range(2)]
    await _put_top3(client, user.headers, monday, picked)
    for hour, task_id in zip((9, 11), picked, strict=True):
        await _complete(task_id, _local(monday, hour))

    data = await _weeks(client, user.headers)
    assert data["weeks"][0]["top3_days"] == 1


async def test_weekly_top3_days_require_all_picks_done(
    client: httpx.AsyncClient,
    user: InsightTestUser,
) -> None:
    monday = _monday()
    # 周一 Top 3 选了 2 件只完成 1 件；另有 2 件普通完成凑满 3 件。
    # 有 Top 3 记录时以记录为准，不能再用「完成 >=3 件」判定。
    picked = [await _create_task(client, user.headers, f"周一重点 {i}") for i in range(2)]
    await _put_top3(client, user.headers, monday, picked)
    await _complete(picked[0], _local(monday, 9))
    for hour in (10, 11):
        await _completed_task(client, user.headers, f"周一普通 {hour}", _local(monday, hour))

    data = await _weeks(client, user.headers)
    assert data["weeks"][0]["top3_days"] == 0


async def test_weekly_overview_converts_utc_to_profile_timezone(
    client: httpx.AsyncClient,
) -> None:
    kiribati = ZoneInfo("Pacific/Kiritimati")
    account = await _create_user(timezone="Pacific/Kiritimati")
    try:
        monday = _monday(kiribati)
        # UTC 周日中午 = 当地周一凌晨，必须落在本周周一而不是上一周。
        moment = datetime.combine(monday - timedelta(days=1), time(11), tzinfo=UTC)
        await _completed_task(client, account.headers, "跨时区完成", moment)

        data = await _weeks(client, account.headers)
        week = data["weeks"][0]
        assert data["timezone"] == "Pacific/Kiritimati"
        assert week["tasks_done"] == 1
        assert week["days"] == [1, 0, 0, 0, 0, 0, 0]
    finally:
        await _delete_user(account)


async def test_trends_period_buckets_and_heatmap(
    client: httpx.AsyncClient,
    user: InsightTestUser,
) -> None:
    monday = _monday()
    await _completed_task(client, user.headers, "本周二", _local(monday + timedelta(days=1), 9))
    await _completed_task(client, user.headers, "本周三", _local(monday + timedelta(days=2), 10))
    await _completed_task(
        client,
        user.headers,
        "五周前",
        _local(monday - timedelta(days=35) + timedelta(days=2), 10),
    )
    month = datetime.now(UTC).astimezone(ZONE).date().replace(day=1)
    eleven_months = date(
        (month.year * 12 + month.month - 1 - 11) // 12,
        (month.year * 12 + month.month - 1 - 11) % 12 + 1,
        1,
    ) + timedelta(days=1)
    await _completed_task(client, user.headers, "十一个月前", _local(eleven_months, 10))

    response = await client.get("/api/app/insights/trends", headers=user.headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["timezone"] == "Asia/Shanghai"

    four = data["four_weeks"]
    assert sum(bucket["count"] for bucket in four["buckets"]) == 2
    assert len(four["buckets"]) == 4
    assert four["average"] == 1
    assert four["change_pct"] == 100
    assert four["heat"][1][3] == 1
    assert four["heat"][2][3] == 1

    three = data["three_months"]
    assert len(three["buckets"]) == 13
    assert sum(bucket["count"] for bucket in three["buckets"]) == 3
    assert three["heat"][2][3] == 2

    year = data["year"]
    assert len(year["buckets"]) == 12
    assert sum(bucket["count"] for bucket in year["buckets"]) == 4
    starts = [bucket["start"] for bucket in year["buckets"]]
    assert starts == sorted(starts)
    assert starts[-1] == month.isoformat()


async def test_completions_endpoint_orders_and_limits(
    client: httpx.AsyncClient,
    user: InsightTestUser,
    other_user: InsightTestUser,
) -> None:
    project_id = await _create_project(client, user.headers)
    now = datetime.now(UTC)
    await _completed_task(
        client,
        user.headers,
        "一天前",
        now - timedelta(days=1),
        project_id=project_id,
        priority=2,
    )
    await _completed_task(client, user.headers, "三天前", now - timedelta(days=3))
    await _completed_task(client, user.headers, "四十天前", now - timedelta(days=40))
    await _completed_task(client, other_user.headers, "别人的", now - timedelta(days=1))

    response = await client.get(
        "/api/app/insights/completions", headers=user.headers, params={"days": 30}
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["title"] for item in items] == ["一天前", "三天前"]
    assert items[0]["project_id"] == project_id
    assert items[0]["project_name"] == "Studio"
    assert items[0]["project_color"] == "purple"
    assert items[0]["priority"] == 2
    assert items[1]["project_id"] is None

    response = await client.get(
        "/api/app/insights/completions",
        headers=user.headers,
        params={"days": 365, "limit": 1},
    )
    assert [item["title"] for item in response.json()["items"]] == ["一天前"]


async def test_empty_insights_for_new_account(
    client: httpx.AsyncClient,
    user: InsightTestUser,
) -> None:
    data = await _weeks(client, user.headers)
    week = data["weeks"][0]
    assert week["tasks_done"] == 0
    assert week["days"] == [0] * 7
    assert week["best_day"] == 0
    assert week["active_days"] == 0
    assert week["peak_start_hour"] is None
    assert week["peak_count"] == 0
    assert week["insight_key"] == "focus"

    response = await client.get("/api/app/insights/trends", headers=user.headers)
    assert response.status_code == 200, response.text
    trends = response.json()
    for key in ("four_weeks", "three_months", "year"):
        assert trends[key]["average"] == 0
        assert trends[key]["change_pct"] == 0
        assert all(cell == 0 for row in trends[key]["heat"] for cell in row)

    response = await client.get("/api/app/insights/completions", headers=user.headers)
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


async def test_completed_at_is_cleared_when_task_reopened(
    client: httpx.AsyncClient,
    user: InsightTestUser,
) -> None:
    task_id = await _create_task(client, user.headers, "临时完成")
    response = await client.patch(
        f"/api/app/tasks/{task_id}", headers=user.headers, json={"done": True}
    )
    assert response.status_code == 200, response.text
    async with SessionLocal() as db:
        task = await db.scalar(select(Task).where(Task.id == task_id))
        assert task is not None
        assert task.completed_at is not None
        task.completed_at = datetime.now(UTC)
        await db.commit()

    assert (await _weeks(client, user.headers))["weeks"][0]["tasks_done"] == 1

    response = await client.patch(
        f"/api/app/tasks/{task_id}", headers=user.headers, json={"done": False}
    )
    assert response.status_code == 200, response.text
    assert (await _weeks(client, user.headers))["weeks"][0]["tasks_done"] == 0


async def test_free_plan_limits_history_and_advanced_stats(
    client: httpx.AsyncClient,
) -> None:
    free = await _create_user(pro=False)
    try:
        for path in ("/api/app/insights/weeks", "/api/app/insights/trends"):
            response = await client.get(path, headers=free.headers)
            assert response.status_code == 403, response.text
            assert response.json()["detail"]["code"] == "pro_required"

        # 完成记录仍可读取，但历史天数被截断到 7 天。
        response = await client.get(
            "/api/app/insights/completions",
            headers=free.headers,
            params={"days": 90},
        )
        assert response.status_code == 200, response.text
        assert response.json()["items"] == []
    finally:
        await _delete_user(free)
