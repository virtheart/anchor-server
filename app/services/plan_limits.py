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

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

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


async def ensure_reminder_capacity(
    db: AsyncSession,
    user_id: UUID,
    *,
    exclude_task_id: UUID | None = None,
    now: datetime | None = None,
) -> None:
    """免费用户可保留的进行中提醒数量由后台「免费权益」设置决定。

    Pro 用户不受限。计数口径：未完成、未删除、触发时间在未来且带提醒的任务。
    """
    if await is_pro(db, user_id):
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

    conditions = [
        Task.app_user_id == user_id,
        Task.deleted_at.is_(None),
        Task.completed_at.is_(None),
        Task.skipped_at.is_(None),
        Task.remind_at.is_not(None),
        Task.remind_at >= (now or datetime.now(UTC)),
    ]
    if exclude_task_id is not None:
        conditions.append(Task.id != exclude_task_id)
    count = await db.scalar(select(func.count()).select_from(Task).where(*conditions))
    if (count or 0) >= limit:
        raise _rejected()
