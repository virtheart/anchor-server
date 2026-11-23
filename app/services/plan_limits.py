"""Free / Pro 权益门控。

免费版限制：
- 进行中的提醒数量上限可在后台「免费权益」调整，默认 12；
- 只能查看最近 7 天历史；
- 高级统计（周报与趋势）需要 Pro；
- 项目协作邀请需要 Pro。

Pro 为一次买断，`active_membership` 对 lifetime 成员始终返回记录。
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUserProfile
from app.models.task import Task
from app.services import free_limits_settings, membership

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


async def _active_reminder_slots(
    db: AsyncSession,
    user_id: UUID,
    *,
    exclude_task_id: UUID | None,
    moment: datetime,
) -> int:
    """单日任务每个 1 个名额；区间任务从今天起每天各 1 个名额（不含开始日）。"""
    conditions = [
        Task.app_user_id == user_id,
        Task.deleted_at.is_(None),
        Task.completed_at.is_(None),
        Task.skipped_at.is_(None),
        Task.remind_at.is_not(None),
        Task.remind_at >= moment,
    ]
    if exclude_task_id is not None:
        conditions.append(Task.id != exclude_task_id)
    count = await db.scalar(select(func.count()).select_from(Task).where(*conditions)) or 0

    profile = await db.get(AppUserProfile, user_id)
    timezone_name = profile.timezone if profile is not None else None
    try:
        zone = ZoneInfo(timezone_name or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("Asia/Shanghai")
    today = moment.astimezone(zone).date()

    span_tasks = await db.scalars(
        select(Task).where(
            Task.app_user_id == user_id,
            Task.end_on.is_not(None),
            Task.reminder != "none",
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
        )
    )
    for task in span_tasks:
        if task.id == exclude_task_id or task.scheduled_on is None:
            continue
        if task.end_on is None or task.end_on < today:
            continue
        first = max(task.scheduled_on + timedelta(days=1), today)
        if first <= task.end_on:
            count += (task.end_on - first).days + 1
    return count


async def ensure_reminder_capacity(
    db: AsyncSession,
    user_id: UUID,
    *,
    exclude_task_id: UUID | None = None,
    now: datetime | None = None,
    additional: int = 1,
) -> None:
    """免费用户可保留的进行中提醒数量由后台「免费权益」设置决定。

    Pro 用户不受限。[additional] 是本次操作要新增的名额数，跨天任务每天算 1 个。
    """
    if await is_pro(db, user_id):
        return
    if additional <= 0:
        return

    config = await free_limits_settings.get_free_limits_settings(db)
    limit = config.active_reminder_limit

    def _rejected() -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "reminder_limit_reached",
                "limit": limit,
                "message": (f"免费版最多同时保留 {limit} 个进行中的提醒，开通 Pro 后可无限设置"),
            },
        )

    if limit <= 0:
        raise _rejected()

    moment = now or datetime.now(UTC)
    used = await _active_reminder_slots(db, user_id, exclude_task_id=exclude_task_id, moment=moment)
    if used + additional > limit:
        raise _rejected()
