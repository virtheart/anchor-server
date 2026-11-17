"""专注会话与个人页统计。

专注会话只追加；个人页三项数字全部实时聚合：
- Tasks done：`tasks.completed_at` 非空且未软删的总数。
- Day streak：按用户时区，每天只要有「完成过任务」或「完成过专注块」就算活跃；
  今天还没活动时从昨天起算，避免一天尚未结束就把连续天数清零。
- Focus：`focus_sessions.minutes` 的今日 / 累计分钟数与累计次数。
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.focus import FocusSession
from app.models.task import Task
from app.services.insights import load_timezone


class FocusTaskNotFound(Exception):
    """上报的 task_id 不属于当前用户或已删除。"""


@dataclass(slots=True)
class Summary:
    tasks_done: int
    day_streak: int
    focus_minutes_today: int
    focus_minutes_total: int
    focus_sessions_total: int
    # 今日已完成的专注会话，Today 的「你的一天」按时间段画专注块。
    today_sessions: list[FocusSession]


def _local_date(column, timezone: str):
    return func.date(func.timezone(timezone, column))


def _streak(days: set[date], today: date) -> int:
    cursor = today if today in days else today - timedelta(days=1)
    streak = 0
    while cursor in days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


async def summary(db: AsyncSession, user_id: UUID) -> tuple[ZoneInfo, Summary]:
    zone = await load_timezone(db, user_id)
    today = datetime.now(UTC).astimezone(zone).date()

    tasks_done = await db.scalar(
        select(func.count(Task.id)).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.completed_at.is_not(None),
        )
    )

    task_day_column = _local_date(Task.completed_at, zone.key)
    task_days = await db.execute(
        select(task_day_column)
        .where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.completed_at.is_not(None),
        )
        .distinct()
    )

    focus_day_column = _local_date(FocusSession.completed_at, zone.key)
    focus_rows = (
        await db.execute(
            select(focus_day_column, func.sum(FocusSession.minutes))
            .where(FocusSession.app_user_id == user_id)
            .group_by(focus_day_column)
        )
    ).all()
    focus_sessions_total = await db.scalar(
        select(func.count(FocusSession.id)).where(FocusSession.app_user_id == user_id)
    )

    today_sessions = list(
        (
            await db.scalars(
                select(FocusSession)
                .where(
                    FocusSession.app_user_id == user_id,
                    FocusSession.completed_at
                    >= datetime.combine(today, time.min, tzinfo=zone).astimezone(UTC),
                    FocusSession.completed_at
                    < datetime.combine(
                        today + timedelta(days=1), time.min, tzinfo=zone
                    ).astimezone(UTC),
                )
                .order_by(FocusSession.completed_at)
            )
        ).all()
    )

    active_days = {row[0] for row in task_days.all()} | {row[0] for row in focus_rows}
    total_minutes = sum(int(row[1]) for row in focus_rows)
    today_minutes = next((int(row[1]) for row in focus_rows if row[0] == today), 0)
    return zone, Summary(
        tasks_done=int(tasks_done or 0),
        day_streak=_streak(active_days, today),
        focus_minutes_today=today_minutes,
        focus_minutes_total=total_minutes,
        focus_sessions_total=int(focus_sessions_total or 0),
        today_sessions=today_sessions,
    )


async def record(
    db: AsyncSession,
    user_id: UUID,
    *,
    task_id: UUID | None,
    minutes: int,
) -> FocusSession:
    if task_id is not None:
        owned = await db.scalar(
            select(Task.id).where(
                Task.id == task_id,
                Task.app_user_id == user_id,
                Task.deleted_at.is_(None),
            )
        )
        if owned is None:
            raise FocusTaskNotFound

    session = FocusSession(app_user_id=user_id, task_id=task_id, minutes=minutes)
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session
