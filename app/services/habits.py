"""Habits 的读写与统计。

口径（与 App 的 G01–G05 对齐）：
- 打卡按用户时区落在 `local_date`，一天一行；`value` 是当天累计值，保存即覆盖。
- 完成：计数型 `value >= goal`，布尔型 `value > 0`。
- streak / best 只数「应做且做到」的连续天数：
  - every_day 每天；
  - weekdays 只数周一到周五，周末既不中断也不累加；
  - three_per_week 仍按自然日连续计（严格要求每天都做），但达成率按每周 3 次折算，
    所以「每周三次」不会因为只做 3 天就被算成 43%。
- 热力图固定最近 5 个自然周（周一起），今天那格返回 3，未来与习惯创建前返回 0。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUserProfile
from app.models.habit import Habit, HabitCheckIn
from app.services.reminders import FALLBACK_TIMEZONE

WEEK_DAYS = 7
HEATMAP_WEEKS = 5
HEATMAP_CELLS = WEEK_DAYS * HEATMAP_WEEKS
RECENT_LOGS = 3
THREE_PER_WEEK_WEIGHT = 3 / 7


@dataclass(slots=True)
class HabitLogView:
    local_date: date
    value: int
    note: str
    done: bool


@dataclass(slots=True)
class HabitView:
    id: UUID
    name: str
    icon: str
    section: str
    cadence: str
    goal: int
    unit: str
    progress: int
    done: bool
    streak: int
    best: int
    rate: int
    reminder_time: time | None
    on_calendar: bool
    heatmap: list[int]
    logs: list[HabitLogView]


@dataclass(slots=True)
class WeekDayView:
    day: date
    done: bool


@dataclass(slots=True)
class RangeView:
    completion: int
    delta: int
    series: list[float]


@dataclass(slots=True)
class _Spec:
    id: UUID
    start: date
    cadence: str


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or FALLBACK_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(FALLBACK_TIMEZONE)


async def _load_zone(db: AsyncSession, user_id: UUID) -> ZoneInfo:
    profile = await db.get(AppUserProfile, user_id)
    return _zone(profile.timezone if profile else None)


def _local_today(zone: ZoneInfo) -> date:
    return datetime.now(UTC).astimezone(zone).date()


def month_start(day: date) -> date:
    return day.replace(day=1)


def shift_month(day: date, months: int) -> date:
    base = month_start(day)
    total = base.year * 12 + (base.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def _is_required(cadence: str, day: date) -> bool:
    if cadence == "weekdays":
        return day.weekday() < 5
    return True


def _weight(cadence: str) -> float:
    return THREE_PER_WEEK_WEIGHT if cadence == "three_per_week" else 1.0


def _start_date(habit: Habit, zone: ZoneInfo) -> date:
    created = habit.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return created.astimezone(zone).date()


async def _active_habits(db: AsyncSession, user_id: UUID) -> list[Habit]:
    result = await db.execute(
        select(Habit)
        .where(Habit.app_user_id == user_id, Habit.deleted_at.is_(None))
        .order_by(Habit.created_at, Habit.id)
    )
    return list(result.scalars().all())


async def _load_rows(
    db: AsyncSession,
    user_id: UUID,
    habit_ids: list[UUID],
    *,
    start: date | None = None,
) -> list[HabitCheckIn]:
    stmt = select(HabitCheckIn).where(
        HabitCheckIn.app_user_id == user_id,
        HabitCheckIn.habit_id.in_(habit_ids),
    )
    if start is not None:
        stmt = stmt.where(HabitCheckIn.local_date >= start)
    result = await db.execute(stmt.order_by(HabitCheckIn.local_date))
    return list(result.scalars().all())


def _group(rows: list[HabitCheckIn]) -> dict[UUID, list[HabitCheckIn]]:
    grouped: dict[UUID, list[HabitCheckIn]] = {}
    for row in rows:
        grouped.setdefault(row.habit_id, []).append(row)
    return grouped


def _streak(done_dates: set[date], start: date, today: date, cadence: str) -> int:
    cursor = today
    if cursor not in done_dates:
        # 今天还没打卡不算断：从昨天开始数（今天的格子在界面上仍是可点的）。
        cursor -= timedelta(days=1)
    count = 0
    while cursor >= start:
        if _is_required(cadence, cursor):
            if cursor in done_dates:
                count += 1
            else:
                break
        cursor -= timedelta(days=1)
    return count


def _best(done_dates: set[date], start: date, today: date, cadence: str) -> int:
    best = 0
    run = 0
    cursor = start
    while cursor <= today:
        if _is_required(cadence, cursor):
            if cursor in done_dates:
                run += 1
                best = max(best, run)
            else:
                run = 0
        cursor += timedelta(days=1)
    return best


def _stats_for_range(
    specs: list[_Spec],
    done_sets: dict[UUID, set[date]],
    start: date,
    end: date,
) -> tuple[float, int]:
    """返回 (expected, done)。end 含当天。"""
    expected = 0.0
    done = 0
    cursor = start
    while cursor <= end:
        for spec in specs:
            if cursor < spec.start:
                continue
            if spec.cadence == "weekdays" and cursor.weekday() >= 5:
                continue
            expected += _weight(spec.cadence)
            if cursor in done_sets.get(spec.id, set()):
                done += 1
        cursor += timedelta(days=1)
    return expected, done


def _percent(done: float, expected: float) -> int:
    if expected <= 0:
        return 0
    return min(100, int(done * 100 / expected + 0.5))


def _ratio(done: float, expected: float) -> float:
    if expected <= 0:
        return 0.0
    return round(min(1.0, done / expected), 3)


def _heatmap(
    done_dates: set[date],
    start: date,
    today: date,
) -> list[int]:
    monday = today - timedelta(days=today.weekday())
    grid_start = monday - timedelta(days=WEEK_DAYS * (HEATMAP_WEEKS - 1))
    cells: list[int] = []
    for index in range(HEATMAP_CELLS):
        day = grid_start + timedelta(days=index)
        if day > today or day < start:
            cells.append(0)
        elif day == today:
            cells.append(3)
        elif day in done_dates:
            cells.append(2)
        else:
            cells.append(1)
    return cells


def _rate(spec: _Spec, done_sets: dict[UUID, set[date]], today: date) -> int:
    if today < spec.start:
        return 0
    expected, done = _stats_for_range([spec], done_sets, spec.start, today)
    return _percent(done, expected)


def _build_view(
    habit: Habit,
    rows: list[HabitCheckIn],
    *,
    today: date,
    start: date,
    rate: int,
) -> HabitView:
    by_date = {row.local_date: row for row in rows}
    done_dates = {row.local_date for row in rows if row.done}
    current = by_date.get(today)
    logs = [
        HabitLogView(
            local_date=row.local_date,
            value=row.value,
            note=row.note,
            done=row.done,
        )
        for row in sorted(rows, key=lambda item: item.local_date, reverse=True)[:RECENT_LOGS]
    ]
    return HabitView(
        id=habit.id,
        name=habit.name,
        icon=habit.icon,
        section=habit.section,
        cadence=habit.cadence,
        goal=habit.goal,
        unit=habit.unit,
        progress=current.value if current else 0,
        done=current.done if current else False,
        streak=_streak(done_dates, start, today, habit.cadence),
        best=_best(done_dates, start, today, habit.cadence),
        rate=rate,
        reminder_time=habit.reminder_time,
        on_calendar=habit.on_calendar,
        heatmap=_heatmap(done_dates, start, today),
        logs=logs,
    )


async def _state(
    db: AsyncSession,
    user_id: UUID,
) -> tuple[ZoneInfo, date, list[Habit], list[HabitCheckIn], dict[UUID, date]]:
    zone = await _load_zone(db, user_id)
    today = _local_today(zone)
    habits = await _active_habits(db, user_id)
    starts = {habit.id: _start_date(habit, zone) for habit in habits}
    rows = await _load_rows(db, user_id, [habit.id for habit in habits])
    return zone, today, habits, rows, starts


def _views(
    habits: list[Habit],
    rows: list[HabitCheckIn],
    starts: dict[UUID, date],
    today: date,
) -> list[HabitView]:
    grouped = _group(rows)
    done_sets = {
        habit.id: {row.local_date for row in grouped.get(habit.id, []) if row.done}
        for habit in habits
    }
    return [
        _build_view(
            habit,
            grouped.get(habit.id, []),
            today=today,
            start=starts[habit.id],
            rate=_rate(
                _Spec(id=habit.id, start=starts[habit.id], cadence=habit.cadence),
                done_sets,
                today,
            ),
        )
        for habit in habits
    ]


async def overview(
    db: AsyncSession, user_id: UUID
) -> tuple[ZoneInfo, date, int, list[WeekDayView], list[HabitView]]:
    zone, today, habits, rows, starts = await _state(db, user_id)
    views = _views(habits, rows, starts, today)
    monday = today - timedelta(days=today.weekday())
    done_days = {row.local_date for row in rows if row.done}
    week = [
        WeekDayView(
            day=monday + timedelta(days=offset), done=monday + timedelta(days=offset) in done_days
        )
        for offset in range(WEEK_DAYS)
    ]
    today_index = (HEATMAP_WEEKS - 1) * WEEK_DAYS + today.weekday()
    return zone, today, today_index, week, views


def _range_view(
    specs: list[_Spec],
    done_sets: dict[UUID, set[date]],
    *,
    buckets: list[tuple[date, date]],
    previous: tuple[date, date],
) -> RangeView:
    series: list[float] = []
    current_expected = 0.0
    current_done = 0
    for start, end in buckets:
        expected, done = _stats_for_range(specs, done_sets, start, end)
        series.append(_ratio(done, expected))
        current_expected += expected
        current_done += done
    prev_expected, prev_done = _stats_for_range(specs, done_sets, previous[0], previous[1])
    completion = _percent(current_done, current_expected)
    return RangeView(
        completion=completion,
        delta=completion - _percent(prev_done, prev_expected),
        series=series,
    )


async def stats(db: AsyncSession, user_id: UUID) -> tuple[ZoneInfo, dict[str, RangeView]]:
    zone, today, habits, rows, starts = await _state(db, user_id)
    done_sets: dict[UUID, set[date]] = {habit.id: set() for habit in habits}
    for row in rows:
        if row.done:
            done_sets[row.habit_id].add(row.local_date)
    specs = [_Spec(id=habit.id, start=starts[habit.id], cadence=habit.cadence) for habit in habits]

    week_buckets = [
        (today - timedelta(days=offset), today - timedelta(days=offset))
        for offset in range(6, -1, -1)
    ]
    week = _range_view(
        specs,
        done_sets,
        buckets=week_buckets,
        previous=(today - timedelta(days=13), today - timedelta(days=7)),
    )

    month_starts = [today - timedelta(days=6 + 7 * offset) for offset in range(11, -1, -1)]
    month_buckets = [(start, start + timedelta(days=6)) for start in month_starts]
    month = _range_view(
        specs,
        done_sets,
        buckets=month_buckets,
        previous=(month_starts[0] - timedelta(days=84), month_starts[0] - timedelta(days=1)),
    )

    year_start = shift_month(month_start(today), -11)
    year_buckets: list[tuple[date, date]] = []
    for offset in range(12):
        start = shift_month(year_start, offset)
        last = calendar.monthrange(start.year, start.month)[1]
        end = date(start.year, start.month, last)
        year_buckets.append((start, min(end, today)))
    previous_start = shift_month(year_start, -12)
    year = _range_view(
        specs,
        done_sets,
        buckets=year_buckets,
        previous=(previous_start, year_start - timedelta(days=1)),
    )

    return zone, {"week": week, "month": month, "year": year}


def _validate_goal_unit(goal: int, unit: str) -> None:
    if goal == 0 and unit != "none":
        raise ValueError("布尔型习惯不能设置单位")
    if goal > 0 and unit == "none":
        raise ValueError("计数型习惯必须选择单位")


async def create(
    db: AsyncSession,
    user_id: UUID,
    *,
    name: str,
    icon: str,
    section: str,
    cadence: str,
    goal: int,
    unit: str,
    reminder_time: time | None,
    on_calendar: bool,
) -> HabitView:
    _validate_goal_unit(goal, unit)
    habit = Habit(
        app_user_id=user_id,
        name=name,
        icon=icon,
        section=section,
        cadence=cadence,
        goal=goal,
        unit=unit,
        reminder_time=reminder_time,
        on_calendar=on_calendar,
    )
    db.add(habit)
    await db.commit()
    return await get_view(db, user_id, habit.id)


async def update(
    db: AsyncSession,
    user_id: UUID,
    habit_id: UUID,
    changes: dict[str, object],
) -> HabitView:
    habit = await _get(db, user_id, habit_id)
    for key, value in changes.items():
        setattr(habit, key, value)
    _validate_goal_unit(habit.goal, habit.unit)
    await db.commit()
    return await get_view(db, user_id, habit_id)


async def remove(db: AsyncSession, user_id: UUID, habit_id: UUID) -> None:
    habit = await _get(db, user_id, habit_id)
    habit.deleted_at = datetime.now(UTC)
    await db.commit()


async def _get(db: AsyncSession, user_id: UUID, habit_id: UUID) -> Habit:
    result = await db.execute(
        select(Habit).where(
            Habit.id == habit_id,
            Habit.app_user_id == user_id,
            Habit.deleted_at.is_(None),
        )
    )
    habit = result.scalar_one_or_none()
    if habit is None:
        raise LookupError("习惯不存在")
    return habit


async def get_view(db: AsyncSession, user_id: UUID, habit_id: UUID) -> HabitView:
    await _get(db, user_id, habit_id)
    _, today, habits, rows, starts = await _state(db, user_id)
    for view in _views(habits, rows, starts, today):
        if view.id == habit_id:
            return view
    raise LookupError("习惯不存在")


async def check_in(
    db: AsyncSession,
    user_id: UUID,
    habit_id: UUID,
    *,
    value: int,
    note: str | None,
) -> HabitView:
    habit = await _get(db, user_id, habit_id)
    if habit.goal > 0:
        if value > habit.goal:
            raise ValueError("打卡值不能超过每日目标")
    elif value > 1:
        raise ValueError("布尔型习惯只能是完成或未完成")

    zone = await _load_zone(db, user_id)
    today = _local_today(zone)
    done = value > 0 if habit.goal == 0 else value >= habit.goal
    cleaned = (note or "").strip()

    result = await db.execute(
        select(HabitCheckIn).where(
            HabitCheckIn.habit_id == habit_id,
            HabitCheckIn.local_date == today,
        )
    )
    existing = result.scalar_one_or_none()

    if value <= 0 and not cleaned:
        if existing is not None:
            await db.delete(existing)
    elif existing is None:
        db.add(
            HabitCheckIn(
                habit_id=habit_id,
                app_user_id=user_id,
                local_date=today,
                value=value,
                done=done,
                note=cleaned,
            )
        )
    else:
        existing.value = value
        existing.done = done
        existing.note = cleaned
    await db.commit()
    return await get_view(db, user_id, habit_id)
