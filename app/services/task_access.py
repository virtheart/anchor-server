from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sharing import ProjectMember
from app.models.task import Task


async def accessible_task(db: AsyncSession, user_id: UUID, task_id: UUID) -> Task:
    """任务所有者或所属项目成员可访问；已删除任务视为不存在。"""
    result = await db.execute(
        select(Task)
        .outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Task.project_id,
                ProjectMember.app_user_id == user_id,
            ),
        )
        .where(
            Task.id == task_id,
            Task.deleted_at.is_(None),
            or_(Task.app_user_id == user_id, ProjectMember.app_user_id == user_id),
        )
    )
    task = result.scalar_one_or_none()
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在"
        )
    return task
