"""Free / Pro 权益门控。

免费版限制：
- 进行中的提醒数量上限可在后台「免费权益」调整，默认 12；
- 只能查看最近 7 天历史；
- 高级统计（周报与趋势）需要 Pro；
- 项目协作邀请需要 Pro。

Pro 为一次买断，`active_membership` 对 lifetime 成员始终返回记录。
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUserProfile
from app.models.task import Task
from app.services import free_limits_settings, membership
from app.services import task_recurrence as recurrence

FREE_HISTORY_DAYS = 7

PRO_REQUIRED_MESSAGE = "该功能需要 HostBox Pro，可在 App 内一次买断开通"


def free_history_start(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)) - timedelta(days=FREE_HISTORY_DAYS)


def pro_required(feature: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "pro_required",
            "feature": feature,
            "message": PRO_REQUIRED_MESSAGE,
        },
    )


async def is_pro(db: AsyncSession, user_id: UUID) -> bool:
    return await membership.active_membership(db, user_id) is not None


async def ensure_pro(db: AsyncSession, user_id: UUID, feature: str) -> None:
    if not await is_pro(db, user_id):
        raise pro_required(feature)


async def _user_zone(db: AsyncSession, user_id: UUID) -> ZoneInfo:
    profile = await db.get(AppUserProfile, user_id)
    timezone_name = profile.timezone if profile is not None else None
    try:
        return ZoneInfo(timezone_name or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Shanghai")


async def _daily_reminder_counts(
    db: AsyncSession,
    user_id: UUID,
    *,
    days: set[date],
    exclude_task_id: UUID | None,
    zone: ZoneInfo,
    moment: datetime,
) -> dict[date, int]:
    """每个自然日独立计数：当天要响的提醒各占 1 个名额。"""
    counts: dict[date, int] = {day: 0 for day in days}
    # 免打扰顺延可能把区间任务开始日的提醒挪到次日；同一条提醒当天只算一次。
    counted: set[tuple[UUID, date]] = set()

    single_tasks = await db.scalars(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
            Task.series_id.is_(None),
            Task.remind_at.is_not(None),
            Task.remind_at >= moment,
        )
    )
    for task in single_tasks:
        if task.id == exclude_task_id or task.remind_at is None:
            continue
        day = task.remind_at.astimezone(zone).date()
        if day in counts:
            counts[day] += 1
            counted.add((task.id, day))

    span_tasks = await db.scalars(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.end_on.is_not(None),
            Task.scheduled_on.is_not(None),
            Task.reminder != "none",
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
        )
    )
    for task in span_tasks:
        if task.id == exclude_task_id or task.scheduled_on is None or task.end_on is None:
            continue
        for day in days:
            if (task.id, day) in counted:
                continue
            if task.scheduled_on < day <= task.end_on:
                counts[day] += 1
    recurring_tasks = await db.scalars(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.series_id.is_not(None),
            Task.deleted_at.is_(None),
            Task.reminder != "none",
        )
    )
    recurring_tasks = recurring_tasks.all()
    recurring_states = await recurrence.load_recurrence_states(
        db,
        [task.id for task in recurring_tasks],
        start=min(days),
        end=max(days),
    )
    for task in recurring_tasks:
        if task.id == exclude_task_id:
            continue
        rule = recurrence.rule_for_task(task)
        if rule is None:
            continue
        states = recurring_states.get(task.id, {})
        for day in days:
            if recurrence.is_occurrence(rule, day) and recurrence.state_status(states, day) is None:
                counts[day] += 1
    return counts


async def ensure_reminder_capacity(
    db: AsyncSession,
    user_id: UUID,
    *,
    days: set[date],
    exclude_task_id: UUID | None = None,
    now: datetime | None = None,
) -> None:
    """免费额度按自然日计算；区间任务的每一天各占当天 1 个名额，不在创建时预扣。

    Pro 用户不受限。
    """
    if await is_pro(db, user_id) or not days:
        return

    config = await free_limits_settings.get_free_limits_settings(db)
    limit = config.active_reminder_limit

    def _rejected(day: date) -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "reminder_limit_reached",
                "limit": limit,
                "day": day.isoformat(),
                "message": (
                    f"免费版每天最多 {limit} 个提醒，"
                    f"{day.isoformat()} 当天名额已用完，开通 Pro 后可无限设置"
                ),
            },
        )

    moment = now or datetime.now(UTC)
    zone = await _user_zone(db, user_id)
    today = moment.astimezone(zone).date()
    target_days = {day for day in days if day >= today}
    if not target_days:
        return
    if limit <= 0:
        raise _rejected(min(target_days))

    counts = await _daily_reminder_counts(
        db,
        user_id,
        days=target_days,
        exclude_task_id=exclude_task_id,
        zone=zone,
        moment=moment,
    )
    for day in sorted(target_days):
        if counts[day] >= limit:
            raise _rejected(day)
