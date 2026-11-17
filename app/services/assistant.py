from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, time
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.app_user import AppUserProfile
from app.models.task import Task

LUNCH_START = 12 * 60
LUNCH_MINUTES = 60
BUFFER_MINUTES = 10


@dataclass(slots=True)
class PlanBlock:
    start: time
    duration_minutes: int
    kind: str
    title: str
    task_id: UUID | None = None


@dataclass(slots=True)
class PlanResult:
    summary: str
    blocks: list[PlanBlock]
    source: str


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _clock(minutes: int) -> time:
    return time(hour=(minutes // 60) % 24, minute=minutes % 60)


def _parse_clock(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


async def open_tasks_for(db: AsyncSession, user_id: UUID, day: date) -> list[Task]:
    result = await db.execute(
        select(Task)
        .where(
            Task.app_user_id == user_id,
            Task.scheduled_on == day,
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
        )
        .order_by(Task.priority, Task.scheduled_time, Task.position)
    )
    return list(result.scalars())


async def work_window(db: AsyncSession, user_id: UUID) -> tuple[time, time]:
    profile = await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id == user_id))
    if profile is None:
        return time(9, 0), time(18, 0)
    return profile.work_start, profile.work_end


def _ordered(tasks: list[Task]) -> list[Task]:
    return sorted(
        tasks,
        key=lambda task: (
            task.priority,
            not task.is_highlighted,
            _minutes(task.scheduled_time) if task.scheduled_time else 24 * 60,
            task.position,
        ),
    )


def heuristic_plan(tasks: list[Task], start: time, end: time) -> PlanResult:
    if not tasks:
        return PlanResult(
            summary="今天没有待办任务，可以留出整块时间做自己想做的事。",
            blocks=[],
            source="heuristic",
        )

    start_min, end_min = _minutes(start), _minutes(end)
    cursor = start_min
    lunch_done = False
    blocks: list[PlanBlock] = []
    unscheduled = 0

    for task in _ordered(tasks):
        duration = task.duration_minutes or (60 if task.priority <= 2 else 30)
        duration = max(10, min(duration, 120))
        if (
            not lunch_done
            and start_min < LUNCH_START
            and cursor <= LUNCH_START
            and cursor + duration > LUNCH_START
            and LUNCH_START + LUNCH_MINUTES <= end_min
        ):
            blocks.append(
                PlanBlock(
                    start=_clock(LUNCH_START),
                    duration_minutes=LUNCH_MINUTES,
                    kind="break",
                    title="午休",
                )
            )
            lunch_done = True
            cursor = LUNCH_START + LUNCH_MINUTES
        if cursor + duration > end_min:
            unscheduled += 1
            continue
        blocks.append(
            PlanBlock(
                start=_clock(cursor),
                duration_minutes=duration,
                kind="focus" if task.priority <= 2 else "task",
                title=task.title,
                task_id=task.id,
            )
        )
        cursor += duration + BUFFER_MINUTES

    summary = (
        f"今天有 {len(tasks)} 个待办，按优先级排进 "
        f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')}。"
        "先专注高优先级任务，再用碎片时间处理其余事项。"
    )
    if unscheduled:
        summary += f"有 {unscheduled} 个任务放不下，建议顺延到明天。"
    return PlanResult(summary=summary, blocks=blocks, source="heuristic")


def _prompt(day: date, tasks: list[Task], start: time, end: time) -> str:
    items = [
        {
            "task_id": str(task.id),
            "title": task.title,
            "priority": task.priority,
            "duration_minutes": task.duration_minutes,
            "project_id": str(task.project_id) if task.project_id else None,
        }
        for task in tasks
    ]
    return (
        "你是 Anchor 的每日计划助手。请根据用户的待办任务和工作时间，生成一份"
        "现实可执行的时间表。\n"
        f"日期：{day.isoformat()}；工作时间：{start.strftime('%H:%M')}-"
        f"{end.strftime('%H:%M')}。\n"
        f"待办任务：{json.dumps(items, ensure_ascii=False)}\n"
        "规则：\n"
        "1. 只能使用给定任务，task_id 必须原样来自列表，不得编造任务；每个任务最多出现一次。\n"
        "2. 所有时间必须落在工作时间内；若跨越 12:00，安排一个 60 分钟的午休块"
        "（kind=break，task_id=null）。\n"
        "3. 优先级 1-2 的任务优先安排为 focus（45-90 分钟）；其余 kind=task"
        "（20-45 分钟）；相邻块之间留 5-10 分钟缓冲。\n"
        "4. 最多 10 个块；放不下的任务不要硬塞。\n"
        "5. summary 用一句中文概括今天的节奏。\n"
        '只返回 JSON：{"summary": "...", "blocks": [{"task_id": "...", '
        '"start": "09:00", "duration_minutes": 60, "kind": "focus"}]}'
    )


def _parse_payload(
    payload: object, tasks: list[Task], start: time, end: time
) -> tuple[str, list[PlanBlock]] | None:
    if not isinstance(payload, dict):
        return None
    raw_blocks = payload.get("blocks")
    if not isinstance(raw_blocks, list):
        return None
    by_id = {str(task.id): task for task in tasks}
    start_min, end_min = _minutes(start), _minutes(end)
    seen: set[str] = set()
    blocks: list[PlanBlock] = []

    for raw in raw_blocks:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("kind")
        if kind not in {"focus", "task", "break"}:
            continue
        start_value = _parse_clock(raw.get("start"))
        duration = raw.get("duration_minutes")
        if start_value is None or not isinstance(duration, int):
            continue
        duration = max(10, min(duration, 180))
        if start_value < start_min or start_value + duration > end_min:
            continue
        if kind == "break":
            blocks.append(
                PlanBlock(
                    start=_clock(start_value),
                    duration_minutes=duration,
                    kind="break",
                    title="午休",
                )
            )
            continue
        task_id = raw.get("task_id")
        task = by_id.get(task_id) if isinstance(task_id, str) else None
        if task is None or str(task.id) in seen:
            continue
        seen.add(str(task.id))
        blocks.append(
            PlanBlock(
                start=_clock(start_value),
                duration_minutes=duration,
                kind=kind,
                title=task.title,
                task_id=task.id,
            )
        )

    if not blocks:
        return None
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = f"今天有 {len(tasks)} 个待办，已安排好时间线。"
    blocks.sort(key=lambda block: _minutes(block.start))
    return summary.strip()[:240], blocks


async def _call_deepseek(prompt: str) -> object | None:
    api_key = settings.deepseek_api_key.get_secret_value()
    if not api_key:
        return None
    url = f"{settings.deepseek_base_url.rstrip('/')}/chat/completions"
    body = {
        "model": settings.deepseek_model,
        "messages": [
            {"role": "system", "content": "你只输出合法 JSON，不输出多余文字。"},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
        "max_tokens": 900,
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.deepseek_timeout_seconds, trust_env=False
        ) as client:
            response = await client.post(
                url,
                json=body,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            return None
        return json.loads(content)
    except Exception:
        return None


async def generate_plan(db: AsyncSession, user_id: UUID, day: date) -> PlanResult:
    tasks = await open_tasks_for(db, user_id, day)
    start, end = await work_window(db, user_id)
    if not tasks:
        return heuristic_plan(tasks, start, end)

    payload = await _call_deepseek(_prompt(day, tasks, start, end))
    parsed = _parse_payload(payload, tasks, start, end)
    if parsed is None:
        return heuristic_plan(tasks, start, end)
    summary, blocks = parsed
    return PlanResult(summary=summary, blocks=blocks, source="deepseek")
