"""任务提醒的计算、落库与调度。

前端只消费两样东西：任务上的绝对时刻 `remind_at`（本地通知排期）
和通知中心的持久记录。时区换算只在服务端做一次，避免两端各算一遍产生偏差。
"""

import asyncio
import logging
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.app_user import AppUser, AppUserProfile
from app.models.habit import Habit, HabitCheckIn
from app.models.notification import Notification
from app.models.task import Task, TaskSeries
from app.services import task_recurrence as recurrence
from app.services.notification_hub import notification_hub
from app.services.notifications import publish_notifications

logger = logging.getLogger(__name__)

FALLBACK_TIMEZONE = "Asia/Shanghai"
ALL_DAY_REMINDER_TIME = time(9, 0)
REMINDER_OFFSETS = {
    "at_time": timedelta(0),
    "ten_minutes_before": timedelta(minutes=10),
    "one_hour_before": timedelta(hours=1),
}
QuietWindow = tuple[time, time] | None


def resolve_timezone(value: str) -> str:
    """校验 IANA 时区名，返回规范化后的名称。"""
    name = value.strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("时区无效") from exc
    return name


def quiet_window_from_profile(profile: AppUserProfile | None) -> QuietWindow:
    if profile is None or not profile.quiet_hours_enabled:
        return None
    if profile.quiet_hours_start == profile.quiet_hours_end:
        return None
    return profile.quiet_hours_start, profile.quiet_hours_end


def _in_quiet_window(local_time: time, window: QuietWindow) -> bool:
    if window is None:
        return False
    start, end = window
    if start < end:
        return start <= local_time < end
    return local_time >= start or local_time < end


def quiet_shift(local: datetime, window: QuietWindow) -> datetime:
    """把落在免打扰时段的墙钟时间顺延到该时段结束。"""
    if not _in_quiet_window(local.time(), window):
        return local
    assert window is not None
    start, end = window
    if start < end:
        return datetime.combine(local.date(), end, tzinfo=local.tzinfo)
    if local.time() >= start:
        return datetime.combine(local.date() + timedelta(days=1), end, tzinfo=local.tzinfo)
    return datetime.combine(local.date(), end, tzinfo=local.tzinfo)


def compute_remind_at(
    scheduled_on: date | None,
    scheduled_time: time | None,
    reminder: str,
    timezone: str,
    quiet_window: QuietWindow = None,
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
    local_moment = quiet_shift(local_moment, quiet_window)
    moment = local_moment - offset
    # 提前 N 分钟可能落在创建时刻之前（例如 00:57 的任务选了提前 10 分钟），
    # 这种提醒永远排不进系统通知。此时退回准点提醒，保证到点仍能叫醒用户。
    now = datetime.now(UTC)
    if moment <= now < local_moment:
        moment = local_moment
    return moment.astimezone(UTC)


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
    """时区或免打扰设置变化后重算该用户所有任务的提醒时刻（调用方负责 commit）。"""
    profile = await db.get(AppUserProfile, user_id)
    if timezone is None:
        timezone = profile.timezone if profile is not None else None
    zone = timezone or FALLBACK_TIMEZONE
    window = quiet_window_from_profile(profile)
    tasks = await db.scalars(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.scheduled_on.is_not(None),
        )
    )
    for task in tasks:
        if task.series_id is not None:
            task.remind_at = None
            continue
        task.remind_at = compute_remind_at(
            task.scheduled_on,
            task.daily_reminder_time or task.scheduled_time,
            task.reminder,
            zone,
            window,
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
                    Task.series_id.is_(None),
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

        # 重复任务：主记录没有物理 remind_at，每天按创建者时区计算虚拟 occurrence。
        recurring_rows = (
            await db.execute(
                select(
                    Task,
                    AppUserProfile.timezone,
                    AppUserProfile.quiet_hours_enabled,
                    AppUserProfile.quiet_hours_start,
                    AppUserProfile.quiet_hours_end,
                )
                .join(TaskSeries, TaskSeries.id == Task.series_id)
                .join(AppUser, AppUser.id == Task.app_user_id)
                .outerjoin(AppUserProfile, AppUserProfile.app_user_id == Task.app_user_id)
                .where(
                    Task.series_id.is_not(None),
                    TaskSeries.deleted_at.is_(None),
                    Task.reminder != "none",
                    Task.deleted_at.is_(None),
                    AppUser.status == "active",
                    func.coalesce(AppUserProfile.task_reminders_enabled, True).is_(True),
                )
                .limit(1000)
            )
        ).all()
        recurring_states = await recurrence.load_recurrence_states(
            db,
            [task.id for task, *_ in recurring_rows],
            end=moment.astimezone(UTC).date() + timedelta(days=2),
        )
        for task, timezone_name, quiet_enabled, quiet_start, quiet_end in recurring_rows:
            rule = recurrence.rule_for_task(task)
            if rule is None:
                continue
            try:
                zone = ZoneInfo(timezone_name or FALLBACK_TIMEZONE)
            except (ZoneInfoNotFoundError, ValueError):
                zone = ZoneInfo(FALLBACK_TIMEZONE)
            window = (
                (quiet_start, quiet_end) if quiet_enabled and quiet_start != quiet_end else None
            )
            states = recurring_states.get(task.id, {})
            # 免打扰可能把昨天的提醒顺延到今天，因此检查窗口覆盖的每个自然日。
            day = cutoff.astimezone(zone).date()
            last_day = moment.astimezone(zone).date()
            while day <= last_day:
                if (
                    recurrence.is_occurrence(rule, day)
                    and recurrence.state_status(states, day) is None
                ):
                    remind_at = compute_remind_at(
                        day,
                        task.scheduled_time,
                        task.reminder,
                        timezone_name or FALLBACK_TIMEZONE,
                        window,
                    )
                    if remind_at is not None and cutoff <= remind_at <= moment:
                        values.append(
                            {
                                "app_user_id": task.app_user_id,
                                "task_id": task.id,
                                "kind": "task_reminder",
                                "title": "任务提醒",
                                "body": task.title,
                                "scheduled_for": remind_at,
                                "dedupe_key": f"task_reminder:{task.id}:{day.isoformat()}",
                            }
                        )
                day += timedelta(days=1)

        # 区间任务：开始日用 Task.remind_at，后续每天在这里按用户时区算一次。
        span_rows = (
            await db.execute(
                select(
                    Task,
                    AppUserProfile.timezone,
                    AppUserProfile.quiet_hours_enabled,
                    AppUserProfile.quiet_hours_start,
                    AppUserProfile.quiet_hours_end,
                )
                .join(AppUser, AppUser.id == Task.app_user_id)
                .outerjoin(AppUserProfile, AppUserProfile.app_user_id == Task.app_user_id)
                .where(
                    Task.end_on.is_not(None),
                    Task.scheduled_on.is_not(None),
                    Task.end_on > Task.scheduled_on,
                    Task.reminder != "none",
                    Task.completed_at.is_(None),
                    Task.skipped_at.is_(None),
                    Task.deleted_at.is_(None),
                    AppUser.status == "active",
                    func.coalesce(AppUserProfile.task_reminders_enabled, True).is_(True),
                )
                .limit(500)
            )
        ).all()
        for task, timezone_name, quiet_enabled, quiet_start, quiet_end in span_rows:
            try:
                zone = ZoneInfo(timezone_name or FALLBACK_TIMEZONE)
            except (ZoneInfoNotFoundError, ValueError):
                zone = ZoneInfo(FALLBACK_TIMEZONE)
            window = (
                (quiet_start, quiet_end) if quiet_enabled and quiet_start != quiet_end else None
            )
            day = cutoff.astimezone(zone).date()
            last_day = moment.astimezone(zone).date()
            while day <= last_day:
                if task.scheduled_on < day <= task.end_on:
                    remind_at = compute_remind_at(
                        day,
                        task.daily_reminder_time or task.scheduled_time,
                        task.reminder,
                        timezone_name or FALLBACK_TIMEZONE,
                        window,
                    )
                    if remind_at is not None and cutoff <= remind_at <= moment:
                        values.append(
                            {
                                "app_user_id": task.app_user_id,
                                "task_id": task.id,
                                "kind": "task_reminder",
                                "title": "任务提醒",
                                "body": task.title,
                                "scheduled_for": remind_at,
                                "dedupe_key": (
                                    f"task_reminder:{task.id}:"
                                    f"{day.isoformat()}:{remind_at.isoformat()}"
                                ),
                            }
                        )
                day += timedelta(days=1)

        if not values:
            return 0

        inserted = (
            (
                await db.execute(
                    pg_insert(Notification)
                    .values(values)
                    .on_conflict_do_nothing(
                        index_elements=[Notification.app_user_id, Notification.dedupe_key]
                    )
                    .returning(Notification)
                )
            )
            .scalars()
            .all()
        )
        await db.commit()

        if not inserted:
            return 0

        await publish_notifications(db, list(inserted))
        logger.info("提醒调度：新增 %s 条通知", len(inserted))
        return len(inserted)


async def process_due_habit_reminders(*, now: datetime | None = None) -> int:
    """按用户时区把到点的习惯提醒落成通知记录。"""
    moment = now or datetime.now(UTC)
    grace = timedelta(seconds=settings.reminder_grace_seconds)

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(
                    Habit,
                    AppUserProfile.timezone,
                    AppUserProfile.quiet_hours_enabled,
                    AppUserProfile.quiet_hours_start,
                    AppUserProfile.quiet_hours_end,
                )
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
        for habit, timezone_name, quiet_enabled, quiet_start, quiet_end in rows:
            try:
                zone = ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, ValueError):
                zone = ZoneInfo(FALLBACK_TIMEZONE)
            local_now = moment.astimezone(zone)
            local_date = local_now.date()
            reminder_time = habit.reminder_time
            if reminder_time is None:
                continue
            window = (
                (quiet_start, quiet_end) if quiet_enabled and quiet_start != quiet_end else None
            )
            # 免打扰可能把昨晚的提醒顺延到今天，所以同时检查昨天与今天。
            for candidate_date in (local_date - timedelta(days=1), local_date):
                if habit.cadence == "weekdays" and candidate_date.weekday() >= 5:
                    continue
                scheduled_local = datetime.combine(candidate_date, reminder_time, tzinfo=zone)
                scheduled_local = quiet_shift(scheduled_local, window)
                if scheduled_local > local_now or local_now - scheduled_local > grace:
                    continue
                due.append((habit, candidate_date, scheduled_local))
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
            (
                await db.execute(
                    pg_insert(Notification)
                    .values(values)
                    .on_conflict_do_nothing(
                        index_elements=[Notification.app_user_id, Notification.dedupe_key]
                    )
                    .returning(Notification)
                )
            )
            .scalars()
            .all()
        )
        await db.commit()
        if not inserted:
            return 0

        await publish_notifications(db, list(inserted))
        logger.info("习惯提醒调度：新增 %s 条通知", len(inserted))
        return len(inserted)


async def process_due_briefs(*, now: datetime | None = None) -> int:
    """按用户时区生成早间简报与晚间回顾，每天各一条。"""
    moment = now or datetime.now(UTC)
    grace = timedelta(seconds=settings.reminder_grace_seconds)

    async with SessionLocal() as db:
        profiles = (
            await db.scalars(
                select(AppUserProfile)
                .join(AppUser, AppUser.id == AppUserProfile.app_user_id)
                .where(
                    AppUser.status == "active",
                    or_(
                        AppUserProfile.morning_brief_enabled.is_(True),
                        AppUserProfile.evening_review_enabled.is_(True),
                    ),
                )
                .limit(1000)
            )
        ).all()
        if not profiles:
            return 0

        due: list[tuple[AppUserProfile, str, date, datetime]] = []
        for profile in profiles:
            try:
                zone = ZoneInfo(profile.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                zone = ZoneInfo(FALLBACK_TIMEZONE)
            local_now = moment.astimezone(zone)
            local_date = local_now.date()
            candidates = (
                ("morning_brief", profile.morning_brief_enabled, profile.morning_brief_time),
                ("evening_review", profile.evening_review_enabled, profile.evening_review_time),
            )
            for kind, enabled, brief_time in candidates:
                if not enabled:
                    continue
                scheduled_local = datetime.combine(local_date, brief_time, tzinfo=zone)
                if scheduled_local > local_now or local_now - scheduled_local > grace:
                    continue
                due.append((profile, kind, local_date, scheduled_local))
        if not due:
            return 0

        tasks = (
            await db.scalars(
                select(Task).where(
                    Task.app_user_id.in_({item[0].app_user_id for item in due}),
                    Task.scheduled_on <= max(item[2] for item in due),
                    Task.deleted_at.is_(None),
                )
            )
        ).all()
        states = await recurrence.load_recurrence_states(
            db,
            [task.id for task in tasks],
            start=min(item[2] for item in due),
            end=max(item[2] for item in due),
        )
        stats: dict[tuple[UUID, date], tuple[int, int]] = {}
        for task in tasks:
            rule = recurrence.rule_for_task(task)
            if rule is None and task.end_on is None and task.scheduled_on is None:
                continue
            for profile, _, local_date, _ in due:
                if task.app_user_id != profile.app_user_id:
                    continue
                if rule is not None:
                    planned = recurrence.is_occurrence(rule, local_date)
                else:
                    planned = task.scheduled_on is not None and (
                        local_date >= task.scheduled_on
                        and (task.end_on is None or local_date <= task.end_on)
                    )
                if not planned:
                    continue
                status = (
                    recurrence.state_status(states.get(task.id, {}), local_date)
                    if rule is not None
                    else None
                )
                if status == "skipped" or (rule is None and task.skipped_at is not None):
                    continue
                total, done = stats.get((task.app_user_id, local_date), (0, 0))
                completed = status == "done" if rule is not None else task.completed_at is not None
                stats[(task.app_user_id, local_date)] = (
                    total + 1,
                    done + int(completed),
                )

        values = []
        for profile, kind, local_date, scheduled_local in due:
            total, done = stats.get((profile.app_user_id, local_date), (0, 0))
            open_count = total - done
            if kind == "morning_brief":
                title = "今日简报"
                if total == 0:
                    body = "今天还没有安排，给自己留一点空白。"
                elif open_count == 0:
                    body = f"今天安排了 {total} 项任务，已全部完成。"
                else:
                    body = f"今天有 {open_count} 项待办，已完成 {done} 项。"
            else:
                title = "晚间回顾"
                if total == 0:
                    body = "今天没有安排任务，睡前花一分钟规划明天吧。"
                elif open_count == 0:
                    body = f"今天完成了 {done} 项任务，收工。"
                else:
                    body = f"今天完成 {done} 项，还有 {open_count} 项待办，明天继续。"
            values.append(
                {
                    "app_user_id": profile.app_user_id,
                    "kind": kind,
                    "title": title,
                    "body": body,
                    "scheduled_for": scheduled_local.astimezone(UTC),
                    "dedupe_key": f"{kind}:{local_date.isoformat()}",
                    "data": {"brief_date": local_date.isoformat()},
                }
            )
        if not values:
            return 0

        inserted = (
            (
                await db.execute(
                    pg_insert(Notification)
                    .values(values)
                    .on_conflict_do_nothing(
                        index_elements=[Notification.app_user_id, Notification.dedupe_key]
                    )
                    .returning(Notification)
                )
            )
            .scalars()
            .all()
        )
        await db.commit()
        if not inserted:
            return 0

        await publish_notifications(db, list(inserted))
        logger.info("简报调度：新增 %s 条通知", len(inserted))
        return len(inserted)


async def run_reminder_scheduler(stop_event: asyncio.Event) -> None:
    logger.info("提醒调度器已启动，轮询间隔 %s 秒", settings.reminder_poll_seconds)
    while not stop_event.is_set():
        try:
            await process_due_reminders()
            await process_due_habit_reminders()
            await process_due_briefs()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("提醒调度器本轮执行失败")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.reminder_poll_seconds)
        except TimeoutError:
            continue
    logger.info("提醒调度器已停止")
