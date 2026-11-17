from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserSession
from app.services.audit import record_audit

router = APIRouter(prefix="/app-users", tags=["admin-app-users"])


class AppUserListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    phone: str | None
    email: str | None
    display_name: str
    avatar_url: str | None
    status: str
    last_login_at: datetime | None
    created_at: datetime
    active_sessions: int


class AppUserList(BaseModel):
    items: list[AppUserListItem]
    total: int


class AppUserStatusUpdate(BaseModel):
    status: Literal["active", "disabled"]


async def _active_session_count(db: AsyncSession, user_id: UUID) -> int:
    now = datetime.now(UTC)
    result = await db.execute(
        select(func.count())
        .select_from(AppUserSession)
        .where(
            AppUserSession.app_user_id == user_id,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > now,
        )
    )
    return int(result.scalar_one())


@router.get("", response_model=AppUserList)
async def list_app_users(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin", "support", "analyst"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    query: Annotated[str | None, Query(max_length=120)] = None,
    status_filter: Annotated[Literal["active", "disabled"] | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AppUserList:
    filters = []
    if query and query.strip():
        pattern = f"%{query.strip()}%"
        filters.append(
            or_(
                AppUser.phone.ilike(pattern),
                AppUser.email.ilike(pattern),
                AppUser.display_name.ilike(pattern),
            )
        )
    if status_filter:
        filters.append(AppUser.status == status_filter)

    total_result = await db.execute(
        select(func.count()).select_from(AppUser).where(*filters)
    )
    total = int(total_result.scalar_one())

    result = await db.execute(
        select(AppUser)
        .where(*filters)
        .order_by(AppUser.last_login_at.desc().nulls_last(), AppUser.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    users = list(result.scalars())
    counts: dict[UUID, int] = {}
    if users:
        now = datetime.now(UTC)
        count_result = await db.execute(
            select(AppUserSession.app_user_id, func.count())
            .where(
                AppUserSession.app_user_id.in_([user.id for user in users]),
                AppUserSession.revoked_at.is_(None),
                AppUserSession.expires_at > now,
            )
            .group_by(AppUserSession.app_user_id)
        )
        counts = {user_id: int(count) for user_id, count in count_result.all()}

    items = [
        AppUserListItem(
            id=user.id,
            phone=user.phone,
            email=user.email,
            display_name=user.display_name,
            avatar_url=user.avatar_url,
            status=user.status,
            last_login_at=user.last_login_at,
            created_at=user.created_at,
            active_sessions=counts.get(user.id, 0),
        )
        for user in users
    ]
    return AppUserList(items=items, total=total)


@router.patch("/{user_id}", response_model=AppUserListItem)
async def update_app_user_status(
    user_id: UUID,
    payload: AppUserStatusUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppUserListItem:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")

    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if user.status == payload.status:
        return AppUserListItem(
            id=user.id,
            phone=user.phone,
            email=user.email,
            display_name=user.display_name,
            avatar_url=user.avatar_url,
            status=user.status,
            last_login_at=user.last_login_at,
            created_at=user.created_at,
            active_sessions=await _active_session_count(db, user.id),
        )

    before = {"status": user.status}
    user.status = payload.status
    if payload.status == "disabled":
        await db.execute(
            update(AppUserSession)
            .where(
                AppUserSession.app_user_id == user.id,
                AppUserSession.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action=f"app_user.{'disabled' if payload.status == 'disabled' else 'enabled'}",
        target_type="app_user",
        target_id=str(user.id),
        before=before,
        after={"status": payload.status},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()

    return AppUserListItem(
        id=user.id,
        phone=user.phone,
        email=user.email,
        display_name=user.display_name,
        avatar_url=user.avatar_url,
        status=user.status,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        active_sessions=await _active_session_count(db, user.id),
    )


@router.delete("/{user_id}/sessions", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_app_user_sessions(
    user_id: UUID,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if auth.admin.role not in ("superadmin", "admin", "support"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    now = datetime.now(UTC)
    result = await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.app_user_id == user.id,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > now,
        )
        .values(revoked_at=now)
    )
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_user.sessions.revoked",
        target_type="app_user",
        target_id=str(user.id),
        after={"revoked": int(result.rowcount or 0)},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
