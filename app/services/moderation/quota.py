"""月度限额与预算：统一按 UTC+8 自然月统计。

口径（与规划一致）：
- 计次以「建单」为准，被拒也计次 —— 被拒的提交同样花了阿里云的钱，
  不计次等于给刷量开口子；只有 `cancelled`（系统故障、被新提交顶掉）不计次。
- 阶段 1 本地拦截不建单，因此天然不计次。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.moderation import ContentReview, ModerationCall
from app.services.moderation.settings import ModerationSettings

# 限额与预算统一按北京时间自然月，跨时区用户看到的「下月 1 日恢复」都是北京时间零点。
CN_TZ = timezone(timedelta(hours=8))


def month_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    """返回当前自然月的 [起, 止)，两端都是 UTC 时间。"""
    current = (now or datetime.now(UTC)).astimezone(CN_TZ)
    start_local = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    days = calendar.monthrange(start_local.year, start_local.month)[1]
    end_local = start_local + timedelta(days=days)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class QuotaState:
    used: int
    limit: int
    resets_at: datetime
    window_start: datetime

    @property
    def unlimited(self) -> bool:
        return self.limit <= 0

    @property
    def remaining(self) -> int | None:
        return None if self.unlimited else max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        return not self.unlimited and self.used >= self.limit


async def count_reviews(
    session: AsyncSession,
    *,
    app_user_id: UUID,
    target: str,
    window: tuple[datetime, datetime],
) -> int:
    start, end = window
    statement = select(func.count(ContentReview.id)).where(
        ContentReview.app_user_id == app_user_id,
        ContentReview.target == target,
        ContentReview.created_at >= start,
        ContentReview.created_at < end,
        ContentReview.status != "cancelled",
    )
    return int((await session.execute(statement)).scalar_one())


async def quota_state(
    session: AsyncSession,
    *,
    app_user_id: UUID,
    target: str,
    config: ModerationSettings,
    now: datetime | None = None,
) -> QuotaState:
    window = month_window(now)
    limit = (
        config.avatar_monthly_limit
        if target == "avatar"
        else config.display_name_monthly_limit
    )
    used = await count_reviews(session, app_user_id=app_user_id, target=target, window=window)
    return QuotaState(used=used, limit=limit, resets_at=window[1], window_start=window[0])


async def month_cost_micros(session: AsyncSession, *, now: datetime | None = None) -> int:
    start, end = month_window(now)
    statement = select(func.coalesce(func.sum(ModerationCall.cost_micros), 0)).where(
        ModerationCall.created_at >= start,
        ModerationCall.created_at < end,
        ModerationCall.billed.is_(True),
    )
    return int((await session.execute(statement)).scalar_one())


async def budget_exceeded(
    session: AsyncSession, config: ModerationSettings, *, now: datetime | None = None
) -> bool:
    if config.monthly_budget_micros <= 0:
        return False
    return await month_cost_micros(session, now=now) >= config.monthly_budget_micros
