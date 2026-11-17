from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUser
from app.models.collaboration import TaskActivity


async def record_activity(
    db: AsyncSession,
    *,
    task_id: UUID,
    actor: AppUser | None,
    kind: str,
    summary: str,
    data: dict[str, Any] | None = None,
) -> TaskActivity:
    """追加一条活动记录；不 commit，由调用方与业务写入同事务提交。"""
    item = TaskActivity(
        task_id=task_id,
        actor_id=actor.id if actor is not None else None,
        kind=kind,
        summary=summary[:240],
        data=data or {},
    )
    db.add(item)
    return item
