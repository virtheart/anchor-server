"""Insights 的统计口径与聚合。

普通任务按 completed_at 归属完成时刻；重复任务按 occurrence 的 local_date 归属完成日，
marked_at 仅保留实际操作时刻（用于近期排序和峰值时段）。统计实时聚合，不落汇总表。
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUserProfile
from app.models.task import Project, Task, TaskRecurrenceState
from app.services import task_recurrence as recurrence
from app.services.reminders import FALLBACK_TIMEZONE

WEEK_HEAT_SLOTS = 8  # 每天 8 个三小时时段
WEEKDAY_HEAT_ROWS = 5  # 热力图只统计周一到周五
TOP3_THRESHOLD = 3  # 没有 Top 3 记录的日期沿用旧口径：一天完成 >=3 件算达成

TREND_PERIODS: dict[str, int] = {
    "fourWeeks": 4,
    "threeMonths": 13,
}
YEAR_MONTHS = 12


@dataclass(slots=True)
class Completion:
    id: UUID
    title: str
    priority: int
    project_id: UUID | None
    project_name: str | None
    project_color: str | None
    completed_at: datetime
    local_date: date


def month_start(day: date) -> date:
    return day.replace(day=1)


def shift_month(day: date, months: int) -> date:
    """按自然月平移：先回到月初，再加月份（不依赖 dateutil）。"""
    base = month_start(day)
    total = base.year * 12 + (base.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def percent_change(current: int, previous: int) -> int:
    if previous <= 0:
        return 100 if current > 0 else 0
    return round((current - previous) * 100 / previous)


async def load_timezone(db: AsyncSession, user_id: UUID) -> ZoneInfo:
    profile = await db.get(AppUserProfile, user_id)
    name = profile.timezone if profile else FALLBACK_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(FALLBACK_TIMEZONE)


async def load_completions(
    db: AsyncSession,
    user_id: UUID,
    start: date,
    end: date,
    zone: ZoneInfo,
) -> list[Completion]:
    """取 [start, end) 两个本地日期之间的完成记录。"""
    start_utc = datetime.combine(start, datetime.min.time(), tzinfo=zone).astimezone(UTC)
    end_utc = datetime.combine(end, datetime.min.time(), tzinfo=zone).astimezone(UTC)
    result = await db.execute(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.completed_at.is_not(None),
            Task.completed_at >= start_utc,
            Task.completed_at < end_utc,
        )
    )
    items: list[Completion] = []
    for task in result.scalars().all():
        project: Project | None = task.project
        items.append(
            Completion(
                id=task.id,
                title=task.title,
                priority=task.priority,
                project_id=task.project_id,
                project_name=project.name if project else None,
                project_color=project.color if project else None,
                completed_at=task.completed_at.astimezone(zone),
                local_date=task.completed_at.astimezone(zone).date(),
            )
        )
    recurring_result = await db.execute(
        select(TaskRecurrenceState, Task)
        .join(Task, Task.id == TaskRecurrenceState.task_id)
        .where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            TaskRecurrenceState.status == "done",
            TaskRecurrenceState.local_date >= start,
            TaskRecurrenceState.local_date < end,
        )
    )
    for state, task in recurring_result.all():
        project: Project | None = task.project
        items.append(
            Completion(
                id=state.id,
                title=task.title,
                priority=task.priority,
                project_id=task.project_id,
                project_name=project.name if project else None,
                project_color=project.color if project else None,
                completed_at=state.marked_at.astimezone(zone),
                local_date=state.local_date,
            )
        )
    return items


def _empty_days() -> list[int]:
    return [0] * 7


async def load_top3_records(
    db: AsyncSession,
    user_id: UUID,
    start: date,
    end: date,
) -> dict[date, list[bool]]:
    """取 [start, end) 每天 Top 3 记录的完成情况：{本地日期: [是否完成, ...]}。

    只认 `top3_on` 落在区间内、且仍在 `top3` 组的任务；删除的任务不算。
    已完成的 Top 3 记录保留在组里，所以这里能判断「当天选的就是不是都做完了」。
    """
    result = await db.execute(
        select(Task.id, Task.top3_on, Task.completed_at).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.today_group == "top3",
            Task.top3_on.is_not(None),
            Task.top3_on >= start,
            Task.top3_on < end,
        )
    )
    records: dict[date, list[bool]] = {}
    rows = result.all()
    states = await recurrence.load_recurrence_states(
        db, [task_id for task_id, _, _ in rows], start=start, end=end - timedelta(days=1)
    )
    for task_id, day, completed_at in rows:
        status = recurrence.state_status(states.get(task_id, {}), day)
        records.setdefault(day, []).append(
            status == "done" if status is not None else completed_at is not None
        )
    return records


def _peak_hours(completions: list[Completion]) -> tuple[int | None, int | None, int]:
    slots = [0] * WEEK_HEAT_SLOTS
    for item in completions:
        slots[item.completed_at.hour // 3] += 1
    best = max(slots)
    if best == 0:
        return None, None, 0
    slot = slots.index(best)
    return slot * 3, slot * 3 + 3, best


def insight_key(total: int, active_days: int, peak_start: int | None) -> str:
    if total == 0:
        return "focus"
    if active_days <= 2 and total <= 4:
        return "focus"
    if peak_start is None:
        return "focus"
    if peak_start < 12:
        return "morning"
    if peak_start < 17:
        return "afternoon"
    return "evening"


def summarize_week(
    week_start: date,
    completions: list[Completion],
    *,
    today: date,
    top3_records: dict[date, list[bool]] | None = None,
) -> dict:
    days = _empty_days()
    for item in completions:
        offset = (item.local_date - week_start).days
        if 0 <= offset < 7:
            days[offset] += 1
    total = sum(days)
    active_days = sum(1 for count in days if count > 0)
    best_day = (days.index(max(days)) + 1) if total > 0 else 0
    elapsed = 7 if week_start + timedelta(days=7) <= today else (today - week_start).days + 1
    elapsed = max(1, min(7, elapsed))
    peak_start, peak_end, peak_count = _peak_hours(completions)
    return {
        "week_start": week_start,
        "week_end": week_start + timedelta(days=6),
        "tasks_done": total,
        "days": days,
        "best_day": best_day,
        "active_days": active_days,
        "top3_days": _top3_days(week_start, days, top3_records or {}),
        "top3_target": elapsed,
        "peak_start_hour": peak_start,
        "peak_end_hour": peak_end,
        "peak_count": peak_count,
        "insight_key": insight_key(total, active_days, peak_start),
    }


def _top3_days(
    week_start: date,
    days: list[int],
    records: dict[date, list[bool]],
) -> int:
    """「三件事达成」天数：当天 Top 3 全部完成的日期数。

    口径统一到 `top3_on`：某天有 Top 3 记录时，只按这些记录判断（至少一条且
    全部完成）；没有记录的日期（旧数据 / 未使用该功能）回退到旧口径——当天
    完成 >= 3 件，保证历史数据不会凭空变成 0。
    """
    achieved = 0
    for offset, done_count in enumerate(days):
        day = week_start + timedelta(days=offset)
        picked = records.get(day)
        if picked:
            if all(picked):
                achieved += 1
        elif done_count >= TOP3_THRESHOLD:
            achieved += 1
    return achieved


def current_week_start(today: date) -> date:
    return today - timedelta(days=today.weekday())


async def weekly_overview(
    db: AsyncSession,
    user_id: UUID,
    *,
    count: int,
) -> tuple[str, list[dict]]:
    zone = await load_timezone(db, user_id)
    today = datetime.now(UTC).astimezone(zone).date()
    monday = current_week_start(today)
    oldest = monday - timedelta(days=7 * count)
    completions = await load_completions(db, user_id, oldest, monday + timedelta(days=7), zone)
    top3_records = await load_top3_records(db, user_id, oldest, monday + timedelta(days=7))
    by_week: dict[date, list[Completion]] = {}
    for item in completions:
        by_week.setdefault(current_week_start(item.local_date), []).append(item)

    weeks: list[dict] = []
    for offset in range(count):
        week_start = monday - timedelta(days=7 * offset)
        summary = summarize_week(
            week_start,
            by_week.get(week_start, []),
            today=today,
            top3_records=top3_records,
        )
        previous = by_week.get(week_start - timedelta(days=7), [])
        summary["previous_tasks_done"] = len(previous)
        summary["previous_active_days"] = len({item.local_date for item in previous})
        weeks.append(summary)
    return str(zone), weeks


def _heat(
    completions: list[Completion],
    *,
    start: date,
    end: date,
) -> list[list[int]]:
    heat = [[0] * WEEK_HEAT_SLOTS for _ in range(WEEKDAY_HEAT_ROWS)]
    for item in completions:
        day = item.local_date
        if not (start <= day < end):
            continue
        weekday = day.weekday()
        if weekday >= WEEKDAY_HEAT_ROWS:
            continue
        heat[weekday][item.completed_at.hour // 3] += 1
    return heat


async def trends_overview(
    db: AsyncSession,
    user_id: UUID,
) -> tuple[str, dict[str, dict]]:
    zone = await load_timezone(db, user_id)
    today = datetime.now(UTC).astimezone(zone).date()
    monday = current_week_start(today)
    periods: dict[str, dict] = {}

    for key, weeks in TREND_PERIODS.items():
        starts = [monday - timedelta(days=7 * (weeks - 1 - i)) for i in range(weeks)]
        range_start = starts[0]
        range_end = monday + timedelta(days=7)
        previous_start = range_start - timedelta(days=7 * weeks)
        completions = await load_completions(db, user_id, previous_start, range_end, zone)
        counts = {start: 0 for start in starts}
        for item in completions:
            week = current_week_start(item.local_date)
            if week in counts:
                counts[week] += 1
        current_total = sum(counts.values())
        previous_total = sum(
            1 for item in completions if previous_start <= item.local_date < range_start
        )
        periods[key] = {
            "average": int(current_total / weeks + 0.5),
            "change_pct": percent_change(current_total, previous_total),
            "buckets": [{"start": start, "count": counts[start]} for start in starts],
            "heat": _heat(completions, start=range_start, end=range_end),
        }

    year_start = shift_month(month_start(today), -(YEAR_MONTHS - 1))
    year_end = shift_month(month_start(today), 1)
    previous_year_start = shift_month(year_start, -YEAR_MONTHS)
    completions = await load_completions(db, user_id, previous_year_start, year_end, zone)
    starts = [shift_month(year_start, i) for i in range(YEAR_MONTHS)]
    counts = {start: 0 for start in starts}
    for item in completions:
        start = month_start(item.local_date)
        if start in counts:
            counts[start] += 1
    current_total = sum(counts.values())
    previous_total = sum(
        1 for item in completions if previous_year_start <= item.local_date < year_start
    )
    span_days = (year_end - year_start).days
    periods["year"] = {
        "average": int(current_total / (span_days / 7) + 0.5),
        "change_pct": percent_change(current_total, previous_total),
        "buckets": [{"start": start, "count": counts[start]} for start in starts],
        "heat": _heat(completions, start=year_start, end=year_end),
    }
    return str(zone), periods


async def recent_completions(
    db: AsyncSession,
    user_id: UUID,
    *,
    days: int,
    limit: int,
) -> list[Completion]:
    zone = await load_timezone(db, user_id)
    today = datetime.now(UTC).astimezone(zone).date()
    start = today - timedelta(days=days - 1)
    completions = await load_completions(db, user_id, start, today + timedelta(days=1), zone)
    completions.sort(key=lambda item: item.completed_at, reverse=True)
    return completions[:limit]
