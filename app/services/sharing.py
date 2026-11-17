from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUser
from app.models.sharing import ProjectMember
from app.models.task import Project

ROLE_RANK = {"viewer": 1, "editor": 2, "owner": 3}


@dataclass(slots=True)
class ProjectAccess:
    project: Project
    role: str
    member: ProjectMember | None


def forbidden(detail: str = "没有权限执行此操作") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def project_not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")


def has_role(role: str, minimum: str) -> bool:
    return ROLE_RANK.get(role, 0) >= ROLE_RANK[minimum]


async def project_access(
    db: AsyncSession,
    user_id: UUID,
    project_id: UUID,
    *,
    minimum: str | None = None,
) -> ProjectAccess:
    project = await db.scalar(
        select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
    )
    if project is None:
        raise project_not_found()

    member = await db.scalar(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.app_user_id == user_id,
        )
    )
    if project.app_user_id == user_id:
        role = "owner"
    elif member is not None:
        role = member.role
    else:
        # 不是成员时统一 404，避免泄露项目是否存在。
        raise project_not_found()

    if minimum is not None and not has_role(role, minimum):
        raise forbidden("当前角色没有该操作权限")
    return ProjectAccess(project=project, role=role, member=member)


async def accessible_projects(
    db: AsyncSession, user_id: UUID
) -> list[tuple[Project, str]]:
    result = await db.execute(
        select(Project, ProjectMember.role)
        .outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Project.id,
                ProjectMember.app_user_id == user_id,
            ),
        )
        .where(
            Project.deleted_at.is_(None),
            or_(Project.app_user_id == user_id, ProjectMember.app_user_id == user_id),
        )
        .order_by(Project.position, Project.created_at)
    )
    return [
        (project, role or ("owner" if project.app_user_id == user_id else "viewer"))
        for project, role in result.all()
    ]


async def project_member_ids(db: AsyncSession, project_id: UUID) -> set[UUID]:
    result = await db.execute(
        select(ProjectMember.app_user_id).where(ProjectMember.project_id == project_id)
    )
    return {user_id for user_id in result.scalars()}


async def assignee_allowed(
    db: AsyncSession, task_user_id: UUID, project_id: UUID | None, assignee_id: UUID
) -> bool:
    if project_id is None:
        return assignee_id == task_user_id
    return assignee_id in await project_member_ids(db, project_id)


async def task_write_access(
    db: AsyncSession, user_id: UUID, task_user_id: UUID, project_id: UUID | None
) -> bool:
    if task_user_id == user_id:
        return True
    if project_id is None:
        return False
    try:
        access = await project_access(db, user_id, project_id, minimum="editor")
    except HTTPException:
        return False
    return access.role in {"owner", "editor"}


async def task_read_access(
    db: AsyncSession, user_id: UUID, task_user_id: UUID, project_id: UUID | None
) -> bool:
    if task_user_id == user_id:
        return True
    if project_id is None:
        return False
    try:
        await project_access(db, user_id, project_id)
    except HTTPException:
        return False
    return True


async def member_users(db: AsyncSession, project_id: UUID) -> list[tuple[ProjectMember, AppUser]]:
    role_rank = case(
        (ProjectMember.role == "owner", 3),
        (ProjectMember.role == "editor", 2),
        else_=1,
    )
    result = await db.execute(
        select(ProjectMember, AppUser)
        .join(AppUser, AppUser.id == ProjectMember.app_user_id)
        .where(ProjectMember.project_id == project_id)
        .order_by(role_rank.desc(), ProjectMember.joined_at)
    )
    return list(result.all())
