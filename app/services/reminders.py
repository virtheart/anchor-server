"""任务提醒的计算、落库与调度。

前端只消费两样东西：任务上的绝对时刻 `remind_at`（本地通知排期）
和通知中心的持久记录。时区换算只在服务端做一次，避免两端各算一遍产生偏差。
"""

import asyncio
import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.app_user import AppUser, AppUserProfile
from app.models.habit import Habit, HabitCheckIn
from app.models.notification import Notification
from app.models.task import Task
from app.services.notification_hub import notification_hub

logger = logging.getLogger(__name__)

FALLBACK_TIMEZONE = "Asia/Shanghai"
ALL_DAY_REMINDER_TIME = time(9, 0)
REMINDER_OFFSETS = {
    "at_time": timedelta(0),
    "ten_minutes_before": timedelta(minutes=10),
    "one_hour_before": timedelta(hours=1),
}


def resolve_timezone(value: str) -> str:
    """校验 IANA 时区名，返回规范化后的名称。"""
    name = value.strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("时区无效") from exc
    return name


def compute_remind_at(
    scheduled_on: date | None,
    scheduled_time: time | None,
    reminder: str,
    timezone: str,
) -> datetime | None:
    if reminder == "none" or scheduled_on is None:
        return None
    offset = REMINDER_OFFSETS.get(reminder)
    if offset is None:
        return None
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(FALLBACK_TIMEZONE)
    local_moment = datetime.combine(
        scheduled_on, scheduled_time or ALL_DAY_REMINDER_TIME, tzinfo=zone
    )
    return (local_moment - offset).astimezone(UTC)


def notification_payload(notification: Notification) -> dict[str, Any]:
    return {
        "id": str(notification.id),
        "kind": notification.kind,
        "title": notification.title,
        "body": notification.body,
        "task_id": str(notification.task_id) if notification.task_id else None,
        "data": notification.data or {},
        "scheduled_for": notification.scheduled_for.isoformat(),
        "read_at": notification.read_at.isoformat() if notification.read_at else None,
        "created_at": notification.created_at.isoformat(),
    }


async def unread_count(db: AsyncSession, user_id: UUID) -> int:
    count = await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.app_user_id == user_id,
            Notification.read_at.is_(None),
        )
    )
    return int(count or 0)


async def broadcast_unread(db: AsyncSession, user_id: UUID) -> int:
    count = await unread_count(db, user_id)
    await notification_hub.publish(user_id, {"type": "unread", "unread_count": count})
    return count


async def recompute_user_reminders(
    db: AsyncSession,
    user_id: UUID,
    *,
    timezone: str | None = None,
) -> None:
    """时区变化后重算该用户所有任务的提醒时刻（调用方负责 commit）。"""
    if timezone is None:
        timezone = await db.scalar(
            select(AppUserProfile.timezone).where(AppUserProfile.app_user_id == user_id)
        )
    zone = timezone or FALLBACK_TIMEZONE
    tasks = await db.scalars(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.scheduled_on.is_not(None),
        )
    )
    for task in tasks:
        task.remind_at = compute_remind_at(
            task.scheduled_on, task.scheduled_time, task.reminder, zone
        )


async def process_due_reminders(*, now: datetime | None = None) -> int:
    """把到点的任务提醒落成通知记录，返回新插入条数。"""
    moment = now or datetime.now(UTC)
    cutoff = moment - timedelta(seconds=settings.reminder_grace_seconds)

    async with SessionLocal() as db:
        due_tasks = (
            await db.scalars(
                select(Task)
                .join(AppUser, AppUser.id == Task.app_user_id)
                .outerjoin(AppUserProfile, AppUserProfile.app_user_id == Task.app_user_id)
                .where(
                    Task.remind_at.is_not(None),
                    Task.remind_at <= moment,
                    Task.remind_at >= cutoff,
                    Task.completed_at.is_(None),
                    Task.skipped_at.is_(None),
                    Task.deleted_at.is_(None),
                    AppUser.status == "active",
                    func.coalesce(AppUserProfile.task_reminders_enabled, True).is_(True),
                )
                .order_by(Task.remind_at)
                .limit(200)
            )
        ).all()
        if not due_tasks:
            return 0

        values = [
            {
                "app_user_id": task.app_user_id,
                "task_id": task.id,
                "kind": "task_reminder",
                "title": "任务提醒",
                "body": task.title,
                "scheduled_for": task.remind_at,
                "dedupe_key": f"task_reminder:{task.id}:{task.remind_at.isoformat()}",
            }
            for task in due_tasks
        ]
        inserted = (
            await db.execute(
                pg_insert(Notification)
                .values(values)
                .on_conflict_do_nothing(
                    index_elements=[Notification.app_user_id, Notification.dedupe_key]
                )
                .returning(Notification)
            )
        ).scalars().all()
        await db.commit()

        if not inserted:
            return 0

        user_ids = {item.app_user_id for item in inserted}
        counts = dict(
            (
                await db.execute(
                    select(Notification.app_user_id, func.count(Notification.id))
                    .where(
                        Notification.app_user_id.in_(user_ids),
                        Notification.read_at.is_(None),
                    )
                    .group_by(Notification.app_user_id)
                )
            ).all()
        )
        for item in inserted:
            await notification_hub.publish(
                item.app_user_id,
                {"type": "notification", "notification": notification_payload(item)},
            )
        for user_id in user_ids:
            await notification_hub.publish(
                user_id, {"type": "unread", "unread_count": int(counts.get(user_id, 0))}
            )
        logger.info("提醒调度：新增 %s 条通知", len(inserted))
        return len(inserted)


async def process_due_habit_reminders(*, now: datetime | None = None) -> int:
    """按用户时区把到点的习惯提醒落成通知记录。"""
    moment = now or datetime.now(UTC)
    grace = timedelta(seconds=settings.reminder_grace_seconds)

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(Habit, AppUserProfile.timezone)
                .join(AppUserProfile, AppUserProfile.app_user_id == Habit.app_user_id)
                .join(AppUser, AppUser.id == Habit.app_user_id)
                .where(
                    Habit.reminder_time.is_not(None),
                    Habit.deleted_at.is_(None),
                    AppUser.status == "active",
                    AppUserProfile.habit_reminders_enabled.is_(True),
                )
                .limit(1000)
            )
        ).all()
        if not rows:
            return 0

        due: list[tuple[Habit, date, datetime]] = []
        for habit, timezone_name in rows:
            try:
                zone = ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, ValueError):
                zone = ZoneInfo(FALLBACK_TIMEZONE)
            local_now = moment.astimezone(zone)
            local_date = local_now.date()
            reminder_time = habit.reminder_time
            if reminder_time is None:
                continue
            if habit.cadence == "weekdays" and local_date.weekday() >= 5:
                continue
            scheduled_local = datetime.combine(local_date, reminder_time, tzinfo=zone)
            if scheduled_local > local_now or local_now - scheduled_local > grace:
                continue
            due.append((habit, local_date, scheduled_local))
        if not due:
            return 0

        habit_ids = {habit.id for habit, _, _ in due}
        checked = set(
            (
                await db.scalars(
                    select(HabitCheckIn.habit_id).where(
                        HabitCheckIn.habit_id.in_(habit_ids),
                        HabitCheckIn.local_date.in_({item[1] for item in due}),
                    )
                )
            ).all()
        )
        week_counts: dict[UUID, int] = {}
        three_per_week = [item for item in due if item[0].cadence == "three_per_week"]
        if three_per_week:
            week_start = min(item[1] for item in three_per_week)
            week_start -= timedelta(days=week_start.weekday())
            week_end = max(item[1] for item in three_per_week)
            counts = await db.execute(
                select(HabitCheckIn.habit_id, func.count(HabitCheckIn.id))
                .where(
                    HabitCheckIn.habit_id.in_({item[0].id for item in three_per_week}),
                    HabitCheckIn.local_date >= week_start,
                    HabitCheckIn.local_date <= week_end,
                    HabitCheckIn.done.is_(True),
                )
                .group_by(HabitCheckIn.habit_id)
            )
            week_counts = {habit_id: int(count) for habit_id, count in counts.all()}

        values = []
        for habit, local_date, scheduled_local in due:
            if habit.id in checked:
                continue
            if habit.cadence == "three_per_week" and week_counts.get(habit.id, 0) >= 3:
                continue
            values.append(
                {
                    "app_user_id": habit.app_user_id,
                    "kind": "habit_reminder",
                    "title": "习惯提醒",
                    "body": habit.name,
                    "scheduled_for": scheduled_local.astimezone(UTC),
                    "dedupe_key": f"habit_reminder:{habit.id}:{local_date.isoformat()}",
                    "data": {"habit_id": str(habit.id)},
                }
            )
        if not values:
            return 0

        inserted = (
            await db.execute(
                pg_insert(Notification)
                .values(values)
                .on_conflict_do_nothing(
                    index_elements=[Notification.app_user_id, Notification.dedupe_key]
                )
                .returning(Notification)
            )
        ).scalars().all()
        await db.commit()
        if not inserted:
            return 0

        user_ids = {item.app_user_id for item in inserted}
        counts = dict(
            (
                await db.execute(
                    select(Notification.app_user_id, func.count(Notification.id))
                    .where(
                        Notification.app_user_id.in_(user_ids),
                        Notification.read_at.is_(None),
                    )
                    .group_by(Notification.app_user_id)
                )
            ).all()
        )
        for item in inserted:
            await notification_hub.publish(
                item.app_user_id,
                {"type": "notification", "notification": notification_payload(item)},
            )
        for user_id in user_ids:
            await notification_hub.publish(
                user_id, {"type": "unread", "unread_count": int(counts.get(user_id, 0))}
            )
        logger.info("习惯提醒调度：新增 %s 条通知", len(inserted))
        return len(inserted)


async def run_reminder_scheduler(stop_event: asyncio.Event) -> None:
    logger.info("提醒调度器已启动，轮询间隔 %s 秒", settings.reminder_poll_seconds)
    while not stop_event.is_set():
        try:
            await process_due_reminders()
            await process_due_habit_reminders()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("提醒调度器本轮执行失败")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.reminder_poll_seconds)
        except TimeoutError:
            continue
    logger.info("提醒调度器已停止")
