"""重复任务的纯日期规则与按日状态存取。

start_on 永远是第 1 个计划 occurrence；after_count 数的是计划次数，跳过也占一次。
日期计算不依赖数据库或当前时间， reminders / API / Insights 共用同一套规则。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete as sql_delete
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUserProfile
from app.models.task import Task, TaskRecurrenceState

RecurrenceStatus = str


@dataclass(frozen=True, slots=True)
class RecurrenceRule:
    kind: str
    start_on: date
    weekdays: tuple[int, ...] = ()
    end: str = "never"
    end_on: date | None = None
    count: int | None = None

    @classmethod
    def from_values(
        cls,
        *,
        kind: str,
        start_on: date,
        weekdays: Iterable[int] = (),
        end: str = "never",
        end_on: date | None = None,
        count: int | None = None,
    ) -> RecurrenceRule:
        return cls(kind, start_on, tuple(weekdays), end, end_on, count)

    @property
    def last_on(self) -> date | None:
        if self.end == "on_date":
            return self.end_on
        if self.end == "after_count" and self.count is not None:
            return occurrence_on(self, self.count)
        return None


def rule_for_task(task: Task) -> RecurrenceRule | None:
    if task.series_id is None or task.series is None or task.series.deleted_at is not None:
        return None
    return RecurrenceRule(
        kind=task.series.repeat_kind,
        start_on=task.series.start_on,
        weekdays=tuple(task.series.repeat_weekdays),
        end=task.series.repeat_end,
        end_on=task.series.repeat_end_on,
        count=task.series.repeat_count,
    )


def _matches(day: date, rule: RecurrenceRule) -> bool:
    if rule.kind == "daily":
        return True
    if rule.kind == "weekdays":
        return day.isoweekday() <= 5
    if rule.kind == "weekly":
        return day.isoweekday() == rule.start_on.isoweekday()
    if rule.kind == "monthly":
        # 2 月没有 31 日，该月不产生 occurrence，而不是顺延到月末。
        return day.day == rule.start_on.day
    if rule.kind == "custom":
        return day.isoweekday() in rule.weekdays
    return False


def _business_days(start: date, end: date) -> int:
    days = (end - start).days + 1
    full_weeks, remainder = divmod(days, 7)
    count = full_weeks * 5
    for offset in range(remainder):
        if (start + timedelta(days=offset)).isoweekday() <= 5:
            count += 1
    return count


def _count_matches(start: date, end: date, rule: RecurrenceRule) -> int:
    if end < start:
        return 0
    if rule.kind == "daily":
        return (end - start).days + 1
    if rule.kind == "weekdays":
        return 1 + _business_days(start + timedelta(days=1), end)
    if rule.kind == "weekly":
        return (end - start).days // 7 + 1
    if rule.kind == "monthly":
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        count = 0
        for offset in range(months):
            year, month0 = divmod(start.year * 12 + start.month - 1 + offset, 12)
            try:
                candidate = date(year, month0 + 1, rule.start_on.day)
            except ValueError:
                continue
            if candidate <= end:
                count += 1
        return count
    if rule.kind == "custom":
        return 1 + sum(
            day.isoweekday() in rule.weekdays
            for day in (
                start + timedelta(days=offset) for offset in range(1, (end - start).days + 1)
            )
        )
    return 0


def occurrence_index(rule: RecurrenceRule, on: date) -> int | None:
    """返回 on 的 1-based 计划序号；非 occurrence / 超出有效期返回 None。"""
    if rule.kind == "never" or on < rule.start_on:
        return None
    if rule.end == "on_date" and (rule.end_on is None or on > rule.end_on):
        return None
    if on == rule.start_on:
        index = 1
    elif not _matches(on, rule):
        return None
    else:
        index = _count_matches(rule.start_on, on, rule)
    if rule.end == "after_count" and (rule.count is None or index > rule.count):
        return None
    return index


def is_occurrence(rule: RecurrenceRule, on: date) -> bool:
    return occurrence_index(rule, on) is not None


def occurrence_on(rule: RecurrenceRule, index: int) -> date | None:
    """返回第 index 个计划 occurrence 的日期。"""
    if index < 1 or rule.kind == "never":
        return None
    if rule.end == "after_count" and (rule.count is None or index > rule.count):
        return None
    if index == 1:
        return rule.start_on
    if rule.kind == "monthly":
        month_number = rule.start_on.year * 12 + rule.start_on.month - 1
        remaining = index
        while remaining > 0:
            year, month0 = divmod(month_number, 12)
            try:
                candidate = date(year, month0 + 1, rule.start_on.day)
            except ValueError:
                month_number += 1
                continue
            if rule.end == "on_date" and (rule.end_on is None or candidate > rule.end_on):
                return None
            remaining -= 1
            month_number += 1
        return candidate
    wanted = index
    cursor = rule.start_on + timedelta(days=1)
    # after_count 最多 999；custom 最慢 7 天一个，daily 最快每天一个。
    for _ in range(366 * 999):
        if rule.end == "on_date" and (rule.end_on is None or cursor > rule.end_on):
            return None
        if _matches(cursor, rule):
            wanted -= 1
            if wanted == 0:
                return cursor
        cursor += timedelta(days=1)
    return None


def iter_occurrences(
    rule: RecurrenceRule,
    *,
    start: date | None = None,
    end: date | None = None,
) -> Iterator[date]:
    """迭代 [start, end] 内的计划日期；两端均包含边界。"""
    cursor = max(start or rule.start_on, rule.start_on)
    last = min(end or rule.last_on or date.max, rule.last_on or date.max)
    while cursor <= last:
        if is_occurrence(rule, cursor):
            yield cursor
        cursor += timedelta(days=1)


def next_occurrence(
    rule: RecurrenceRule,
    on_or_after: date,
    *,
    include_on: bool = False,
) -> date | None:
    cursor = max(on_or_after, rule.start_on)
    if not include_on:
        cursor += timedelta(days=1)
    last = rule.last_on
    # 无结束日期时规则本身最多 31 天必有一个（custom 至少已校验一个星期）。
    horizon = last or cursor + timedelta(days=366 * 8)
    while cursor <= horizon:
        if is_occurrence(rule, cursor):
            return cursor
        cursor += timedelta(days=1)
    return None


def latest_occurrence_on(rule: RecurrenceRule, on_or_before: date) -> date | None:
    upper = min(on_or_before, rule.last_on or on_or_before)
    cursor = upper
    horizon = rule.start_on
    while cursor >= horizon:
        if is_occurrence(rule, cursor):
            return cursor
        cursor -= timedelta(days=1)
    return None


def missed_on(
    rule: RecurrenceRule,
    before: date,
    states: Mapping[date, TaskRecurrenceState | RecurrenceStatus],
) -> date | None:
    """before 之前最近一个没有 done / skipped 的计划日期。"""
    last = min(before - timedelta(days=1), rule.last_on or before - timedelta(days=1))
    cursor = last
    while cursor >= rule.start_on:
        if is_occurrence(rule, cursor):
            state = states.get(cursor)
            status = state if isinstance(state, str) else state.status if state else None
            if status is None:
                return cursor
        cursor -= timedelta(days=1)


def state_status(
    states: Mapping[date, TaskRecurrenceState | RecurrenceStatus], on: date
) -> RecurrenceStatus | None:
    state = states.get(on)
    return state if isinstance(state, str) else state.status if state else None


async def project_completion_counts(
    db: AsyncSession, project_ids: Sequence[UUID]
) -> dict[UUID, tuple[int, int]]:
    """项目进度：普通任务看整体完成；重复任务看创建者当地最近一个计划日。

    这样重复主记录不会因 completed_at 永远为空而永久显示未完成，新一天的 occurrence
    也会自然重新计入未完成。
    """
    if not project_ids:
        return {}
    tasks = (
        await db.scalars(
            select(Task).where(Task.project_id.in_(project_ids), Task.deleted_at.is_(None))
        )
    ).all()
    profile_rows = (
        await db.execute(
            select(AppUserProfile.app_user_id, AppUserProfile.timezone).where(
                AppUserProfile.app_user_id.in_({task.app_user_id for task in tasks})
            )
        )
    ).all()
    timezones = {user_id: name for user_id, name in profile_rows}
    states = await load_recurrence_states(db, [task.id for task in tasks])
    counts: dict[UUID, list[int]] = {}
    for task in tasks:
        total, done = counts.setdefault(task.project_id, [0, 0])
        counts[task.project_id] = [total + 1, done]
        rule = rule_for_task(task)
        if rule is None:
            if task.completed_at is not None:
                counts[task.project_id][1] += 1
            continue
        try:
            zone = ZoneInfo(timezones.get(task.app_user_id) or "Asia/Shanghai")
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo("Asia/Shanghai")
        day = datetime.now(UTC).astimezone(zone).date()
        latest = latest_occurrence_on(rule, day)
        if latest is not None and state_status(states.get(task.id, {}), latest) == "done":
            counts[task.project_id][1] += 1
    return {project_id: (total, done) for project_id, (total, done) in counts.items()}


async def load_recurrence_states(
    db: AsyncSession,
    task_ids: Sequence[UUID],
    *,
    start: date | None = None,
    end: date | None = None,
) -> dict[UUID, dict[date, TaskRecurrenceState]]:
    """批量加载按日状态；start=None 表示加载全部过去，供 missed 判断使用。"""
    if not task_ids:
        return {}
    conditions = [TaskRecurrenceState.task_id.in_(task_ids)]
    if start is not None:
        conditions.append(TaskRecurrenceState.local_date >= start)
    if end is not None:
        conditions.append(TaskRecurrenceState.local_date <= end)
    rows = await db.scalars(select(TaskRecurrenceState).where(*conditions))
    loaded: dict[UUID, dict[date, TaskRecurrenceState]] = {}
    for row in rows:
        loaded.setdefault(row.task_id, {})[row.local_date] = row
    return loaded


async def upsert_recurrence_state(
    db: AsyncSession,
    task: Task,
    *,
    local_date: date,
    status: RecurrenceStatus,
    marked_at: datetime,
    timezone: str,
) -> TaskRecurrenceState:
    """按日 upsert；done / skipped 互斥，重复提交不会产生重复行。"""
    if status not in {"done", "skipped"}:
        raise ValueError("无效的重复任务状态")
    await db.execute(
        pg_insert(TaskRecurrenceState)
        .values(
            task_id=task.id,
            local_date=local_date,
            status=status,
            marked_at=marked_at,
            timezone=timezone,
        )
        .on_conflict_do_update(
            index_elements=["task_id", "local_date"],
            set_={"status": status, "marked_at": marked_at, "timezone": timezone},
        )
    )
    return await db.scalar(
        select(TaskRecurrenceState).where(
            TaskRecurrenceState.task_id == task.id,
            TaskRecurrenceState.local_date == local_date,
        )
    )


async def delete_recurrence_state(db: AsyncSession, task: Task, *, local_date: date) -> None:
    await db.execute(
        sql_delete(TaskRecurrenceState).where(
            TaskRecurrenceState.task_id == task.id,
            TaskRecurrenceState.local_date == local_date,
        )
    )
