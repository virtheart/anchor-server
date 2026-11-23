from __future__ import annotations

import logging
import time
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.app_user import AppUserProfile
from app.models.task import Task
from app.models.top3_annotation import Top3Annotation
from app.services.assistant import _parse_deepseek_response, _request_deepseek
from app.services.assistant_settings import get_assistant_settings

logger = logging.getLogger(__name__)

FALLBACK_TIMEZONE = "Asia/Shanghai"
REASON_MAX_CHARS = 40
FLAG_MAX_CHARS = 40
MAX_FLAGS = 2
MAX_CANDIDATES = 12
ADVANCE_DAYS = 7


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or FALLBACK_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(FALLBACK_TIMEZONE)


def _minutes(value: object) -> int:
    hour = getattr(value, "hour", 0)
    minute = getattr(value, "minute", 0)
    return int(hour) * 60 + int(minute)


async def get_annotations(
    db: AsyncSession, user_id: UUID, day: date
) -> Top3Annotation | None:
    return await db.scalar(
        select(Top3Annotation).where(
            Top3Annotation.app_user_id == user_id,
            Top3Annotation.day == day,
        )
    )


async def ensure_annotations(
    db: AsyncSession, user_id: UUID, day: date
) -> Top3Annotation | None:
    """按天生成注解；同一用户同一天最多真正调用一次模型。

    先用唯一约束「占位」：插入成功的一方负责调用模型，冲突的一方直接拿
    已有记录返回。失败也会落一行（status=failed），当天不再重试，避免重复计费。
    """
    if not settings.top3_annotations_enabled:
        return None

    existing = await get_annotations(db, user_id, day)
    if existing is not None:
        return existing

    result = await db.execute(
        pg_insert(Top3Annotation)
        .values(app_user_id=user_id, day=day, status="pending")
        .on_conflict_do_nothing(index_elements=["app_user_id", "day"])
    )
    # rowcount 要在 commit 之前取：提交后游标关闭，再读会拿到 -1。
    claimed = result.rowcount == 1
    await db.commit()
    row = await get_annotations(db, user_id, day)
    if row is None:
        return None
    if not claimed:
        # 别的请求已经认领了这一天，直接复用它的结果。
        return row

    await _generate(db, row)
    return row


async def invalidate_if_changed(
    db: AsyncSession, user_id: UUID, day: date, task_ids: set[UUID]
) -> bool:
    """Top 3 组成变了就作废当天的注解，否则旧理由会解释一批已经不存在的任务。

    同一批任务重新排序不作废：理由说的是「为什么是它」，与顺序无关。
    """
    if not settings.top3_annotations_enabled:
        return False
    row = await get_annotations(db, user_id, day)
    if row is None:
        return False
    same_tasks = set(row.reasons or {}) == {str(task_id) for task_id in task_ids}
    if same_tasks and row.status in {"ready", "pending"}:
        return False
    await db.delete(row)
    return True


async def prewarm_annotations(user_id: UUID, day: date) -> None:
    """供 BackgroundTasks 调用：自带 session，失败只记日志，不影响主流程。"""
    if not settings.top3_annotations_enabled:
        return
    try:
        async with SessionLocal() as db:
            await ensure_annotations(db, user_id, day)
    except Exception:
        logger.exception("top3 annotations prewarm failed user=%s day=%s", user_id, day)


async def _generate(db: AsyncSession, row: Top3Annotation) -> None:
    started = time.perf_counter()
    config = await get_assistant_settings(db)
    reasons: dict[str, str] = {}
    flags: list[str] = []
    status = "failed"
    error: str | None = None

    if not config.ready:
        status, error = "skipped", "assistant_not_ready"
    else:
        targets = await _top3_tasks(db, row.app_user_id, row.day)
        candidates = await _candidate_tasks(
            db, row.app_user_id, row.day, exclude={task.id for task in targets}
        )
        if not targets:
            # 当天还没有手动 Top 3 时，按规则候选的前三条预生成，供空态使用。
            ranked = _rule_sorted(candidates, row.day)
            targets = ranked[:3]
            target_ids = {task.id for task in targets}
            candidates = [task for task in candidates if task.id not in target_ids]
        if not targets:
            status, error = "skipped", "no_targets"
        else:
            profile = await db.get(AppUserProfile, row.app_user_id)
            free_minutes = await _free_minutes(db, row.app_user_id, row.day, profile)
            prompt = _prompt(row.day, targets, candidates, free_minutes)
            try:
                raw = await _request_deepseek(config, prompt)
                parsed = _parse_deepseek_response(raw, None, config.model)
                validated = _validate(parsed, {str(task.id) for task in targets})
                if validated is None:
                    status, error = "failed", "invalid_output"
                else:
                    reasons, flags = validated
                    status = "ready"
            except httpx.TimeoutException:
                status, error = "failed", "timeout"
            except Exception:
                status, error = "failed", "call_failed"

    row.status = status
    row.reasons = reasons
    row.flags = flags
    row.model = config.model
    row.error = error
    row.latency_ms = int((time.perf_counter() - started) * 1000)
    await db.commit()
    log = logger.warning if status in {"failed", "skipped"} else logger.info
    log(
        "top3 annotations user=%s day=%s status=%s latency_ms=%s model=%s error=%s",
        row.app_user_id,
        row.day,
        row.status,
        row.latency_ms,
        row.model,
        row.error,
    )


async def _top3_tasks(db: AsyncSession, user_id: UUID, day: date) -> list[Task]:
    result = await db.execute(
        select(Task)
        .where(
            or_(Task.app_user_id == user_id, Task.assignee_user_id == user_id),
            Task.top3_on == day,
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
        )
        .order_by(Task.top3_position.asc().nulls_last(), Task.position)
        .limit(3)
    )
    return list(result.scalars())


async def _candidate_tasks(
    db: AsyncSession, user_id: UUID, day: date, *, exclude: set[UUID]
) -> list[Task]:
    result = await db.execute(
        select(Task)
        .where(
            or_(Task.app_user_id == user_id, Task.assignee_user_id == user_id),
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
            or_(
                Task.scheduled_on.is_(None),
                Task.scheduled_on <= day + timedelta(days=ADVANCE_DAYS),
            ),
        )
        .order_by(Task.priority, Task.scheduled_time.asc().nulls_last(), Task.position)
        .limit(MAX_CANDIDATES + 3)
    )
    return [task for task in result.scalars() if task.id not in exclude]


def _rule_sorted(tasks: list[Task], day: date) -> list[Task]:
    """按 App 侧的分层规则排序，只为「没有手动 Top 3」时挑出前三条。"""

    def rank(task: Task) -> tuple[int, int, int, int, int]:
        end = task.end_on or task.scheduled_on
        if end is not None and end < day:
            return (
                0,
                -(day - end).days,
                task.priority,
                _minutes(task.scheduled_time),
                task.position,
            )
        covers = task.scheduled_on is not None and task.scheduled_on <= day and (
            task.end_on is None or task.end_on >= day
        )
        if covers and task.scheduled_time is not None:
            return (1, _minutes(task.scheduled_time), task.priority, 0, task.position)
        if covers:
            return (2, task.priority, _minutes(task.scheduled_time), 0, task.position)
        if task.scheduled_on is None:
            return (3, 999, task.priority, 0, task.position)
        return (3, (task.scheduled_on - day).days, task.priority, 0, task.position)

    return sorted(tasks, key=rank)


async def _free_minutes(
    db: AsyncSession, user_id: UUID, day: date, profile: AppUserProfile | None
) -> int | None:
    if profile is None:
        return None
    zone = _zone(profile.timezone)
    if datetime.now(UTC).astimezone(zone).date() != day:
        return None
    window = _minutes(profile.work_end) - _minutes(profile.work_start)
    if window <= 0:
        return None
    result = await db.execute(
        select(Task).where(
            or_(Task.app_user_id == user_id, Task.assignee_user_id == user_id),
            Task.scheduled_on == day,
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
        )
    )
    reserved = 0
    for task in result.scalars():
        if task.scheduled_time is None:
            continue
        reserved += task.duration_minutes or (60 if task.priority <= 2 else 30)
    return max(0, window - reserved)


def _overdue_days(task: Task, day: date) -> int:
    end = task.end_on or task.scheduled_on
    if end is None or end >= day:
        return 0
    return (day - end).days


def _task_line(task: Task, day: date) -> str:
    parts = [f"id={task.id}", f"标题={task.title}"]
    if task.scheduled_time is not None:
        parts.append(f"时间={task.scheduled_time.strftime('%H:%M')}")
    parts.append(f"优先级=P{task.priority}")
    overdue = _overdue_days(task, day)
    if overdue:
        parts.append(f"逾期={overdue}天")
    if task.project is not None and task.project.due_on is not None:
        parts.append(f"项目截止={task.project.due_on.isoformat()}")
    if task.repeat_kind != "never" or task.series_id is not None:
        parts.append("重复任务")
    return "，".join(parts)


def _prompt(
    day: date,
    targets: list[Task],
    candidates: list[Task],
    free_minutes: int | None,
) -> str:
    lines = [
        "你是任务排序的注解员。排序已由规则决定，你只解释，不要重排或增删任务。",
        f"日期：{day.isoformat()}",
        "今天的 Top 3（顺序即优先级）：",
    ]
    for index, task in enumerate(targets, start=1):
        lines.append(f"{index}. {_task_line(task, day)}")
    lines.append("候选池（未被选中的当天或近期任务，仅作上下文，不要注解）：")
    if candidates:
        for task in candidates:
            lines.append(f"- {_task_line(task, day)}")
    else:
        lines.append("- 无")
    if free_minutes is not None:
        lines.append(f"今日工作时段剩余可用约 {free_minutes} 分钟。")
    lines.extend(
        [
            '只输出 JSON：{"reasons":[{"task_id":"...","reason":"..."}],"flags":["..."]}',
            "要求：",
            "- reasons 覆盖上面每一条 Top 3，每条一句中文，不超过 40 字，"
            "说清「为什么是它」，不要写排序说明。",
            "- flags 是 0–2 条整体体检提示，只在必要时写：时间总量明显超出、"
            "三件同类、有更该做的事被漏掉；没有就返回 []。",
            "- task_id 必须原样使用上面给出的 id，不要输出其他任务。",
        ]
    )
    return "\n".join(lines)


def _clean_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    if len(text) < 2:
        return None
    return text[:limit]


def _validate(
    payload: object, target_ids: set[str]
) -> tuple[dict[str, str], list[str]] | None:
    """校验结构化输出；无效条目直接丢弃，一个有效理由都没有就不写入。"""
    if not isinstance(payload, dict):
        return None
    raw_reasons = payload.get("reasons")
    raw_flags = payload.get("flags", [])
    if not isinstance(raw_reasons, list) or not isinstance(raw_flags, list):
        return None

    reasons: dict[str, str] = {}
    for item in raw_reasons:
        if not isinstance(item, dict):
            continue
        task_id = item.get("task_id")
        if not isinstance(task_id, str) or task_id not in target_ids:
            continue
        clean = _clean_text(item.get("reason"), REASON_MAX_CHARS)
        if clean is None:
            continue
        reasons[task_id] = clean
    if not reasons:
        return None

    flags: list[str] = []
    for item in raw_flags:
        clean = _clean_text(item, FLAG_MAX_CHARS)
        if clean is None:
            continue
        if clean not in flags:
            flags.append(clean)
        if len(flags) >= MAX_FLAGS:
            break
    return reasons, flags
