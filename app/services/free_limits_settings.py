"""免费版权益的可配置项。

目前只有一项：免费账号每个自然日可设置的提醒数量上限（当天会响的提醒各占 1 个名额）。
默认值放在代码里作为兜底，后台修改后写入 app_settings，立即生效、无需发版。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.settings import AppSetting

FREE_LIMITS_GROUP = "free_limits"
ACTIVE_REMINDER_LIMIT_KEY = "free_limits.active_reminder_limit"

DEFAULT_ACTIVE_REMINDER_LIMIT = 12
MIN_ACTIVE_REMINDER_LIMIT = 0
MAX_ACTIVE_REMINDER_LIMIT = 1000


class FreeLimitsSettings(BaseModel):
    active_reminder_limit: int = Field(
        default=DEFAULT_ACTIVE_REMINDER_LIMIT,
        ge=MIN_ACTIVE_REMINDER_LIMIT,
        le=MAX_ACTIVE_REMINDER_LIMIT,
    )


class FreeLimitsSettingsUpdate(BaseModel):
    active_reminder_limit: int = Field(
        ge=MIN_ACTIVE_REMINDER_LIMIT,
        le=MAX_ACTIVE_REMINDER_LIMIT,
    )


class FreeLimitsSettingsView(BaseModel):
    active_reminder_limit: int
    source: str
    updated_at: datetime | None


async def get_free_limits_settings(session: AsyncSession) -> FreeLimitsSettings:
    row = await session.scalar(
        select(AppSetting).where(AppSetting.key == ACTIVE_REMINDER_LIMIT_KEY)
    )
    if row is None or row.value is None:
        return FreeLimitsSettings()
    try:
        return FreeLimitsSettings(active_reminder_limit=int(row.value))
    except (TypeError, ValueError):
        return FreeLimitsSettings()


async def get_free_limits_settings_view(
    session: AsyncSession,
) -> FreeLimitsSettingsView:
    config = await get_free_limits_settings(session)
    row = await session.scalar(
        select(AppSetting).where(AppSetting.key == ACTIVE_REMINDER_LIMIT_KEY)
    )
    updated_at = await session.scalar(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == FREE_LIMITS_GROUP)
    )
    return FreeLimitsSettingsView(
        active_reminder_limit=config.active_reminder_limit,
        source="database" if row is not None and row.value is not None else "default",
        updated_at=updated_at,
    )


async def save_free_limits_settings(
    session: AsyncSession,
    update: FreeLimitsSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[FreeLimitsSettingsView, FreeLimitsSettingsView]:
    before = await get_free_limits_settings_view(session)
    values: dict[str, Any] = {
        "key": ACTIVE_REMINDER_LIMIT_KEY,
        "group_name": FREE_LIMITS_GROUP,
        "value": update.active_reminder_limit,
        "is_secret": False,
        "updated_by": updated_by,
    }
    statement = pg_insert(AppSetting).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=[AppSetting.key],
        set_={
            "value": statement.excluded.value,
            "is_secret": statement.excluded.is_secret,
            "updated_by": statement.excluded.updated_by,
            "updated_at": func.now(),
        },
    )
    await session.execute(statement)
    await session.flush()
    after = await get_free_limits_settings_view(session)
    return after, before
