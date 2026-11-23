from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.core.security import hash_password, normalize_email
from app.models.admin import AdminSession, AdminUser
from app.services.audit import record_audit

router = APIRouter(prefix="/admins", tags=["admin-admins"])

_READERS = require_roles("superadmin", "admin")
Role = Literal["superadmin", "admin", "support", "analyst", "moderator"]
AdminStatus = Literal["active", "disabled"]


class AdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    display_name: str
    role: str
    status: str
    last_login_at: datetime | None
    created_at: datetime


class AdminListOut(BaseModel):
    items: list[AdminOut]


class AdminCreateIn(BaseModel):
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)
    role: Role = "admin"


class AdminUpdateIn(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    role: Role | None = None
    status: AdminStatus | None = None


class PasswordResetIn(BaseModel):
    password: str = Field(min_length=8, max_length=128)


def _require_superadmin(auth: AdminAuth) -> None:
    if auth.admin.role != "superadmin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="只有超级管理员可以操作"
        )


async def _active_superadmins(db: AsyncSession, *, exclude: UUID | None = None) -> int:
    query = select(func.count()).select_from(AdminUser).where(
        AdminUser.role == "superadmin", AdminUser.status == "active"
    )
    if exclude is not None:
        query = query.where(AdminUser.id != exclude)
    return int((await db.execute(query)).scalar_one())


async def _revoke_sessions(db: AsyncSession, admin_id: UUID) -> None:
    await db.execute(
        update(AdminSession)
        .where(
            AdminSession.admin_user_id == admin_id,
            AdminSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )


@router.get("", response_model=AdminListOut)
async def list_admins(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AdminListOut:
    rows = (
        await db.execute(select(AdminUser).order_by(AdminUser.created_at))
    ).scalars()
    return AdminListOut(items=[AdminOut.model_validate(row) for row in rows])


@router.post("", response_model=AdminOut, status_code=status.HTTP_201_CREATED)
async def create_admin(
    payload: AdminCreateIn,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AdminOut:
    _require_superadmin(auth)
    email = normalize_email(str(payload.email))
    exists = await db.execute(select(AdminUser.id).where(AdminUser.email == email))
    if exists.first() is not None:
        raise HTTPException(status_code=409, detail="该邮箱已存在管理员账号")

    admin = AdminUser(
        email=email,
        display_name=payload.display_name.strip(),
        password_hash=hash_password(payload.password),
        role=payload.role,
        status="active",
    )
    db.add(admin)
    await db.flush()
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="admin.create",
        target_type="admin_user",
        target_id=str(admin.id),
        after={"email": admin.email, "role": admin.role},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await db.refresh(admin)
    return AdminOut.model_validate(admin)


@router.patch("/{admin_id}", response_model=AdminOut)
async def update_admin(
    admin_id: UUID,
    payload: AdminUpdateIn,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AdminOut:
    _require_superadmin(auth)
    admin = await db.get(AdminUser, admin_id)
    if admin is None:
        raise HTTPException(status_code=404, detail="管理员不存在")
    if admin.id == auth.admin.id and (
        payload.role is not None or payload.status is not None
    ):
        raise HTTPException(status_code=400, detail="不能修改自己的角色或状态")

    before = {"display_name": admin.display_name, "role": admin.role, "status": admin.status}
    if payload.display_name is not None:
        admin.display_name = payload.display_name.strip()
    if payload.role is not None and payload.role != admin.role:
        if admin.role == "superadmin" and await _active_superadmins(
            db, exclude=admin.id
        ) == 0:
            raise HTTPException(status_code=400, detail="至少保留一位启用的超级管理员")
        admin.role = payload.role
        await _revoke_sessions(db, admin.id)
    if payload.status is not None and payload.status != admin.status:
        if (
            payload.status == "disabled"
            and admin.role == "superadmin"
            and await _active_superadmins(db, exclude=admin.id) == 0
        ):
            raise HTTPException(status_code=400, detail="至少保留一位启用的超级管理员")
        admin.status = payload.status
        if payload.status == "disabled":
            await _revoke_sessions(db, admin.id)

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="admin.update",
        target_type="admin_user",
        target_id=str(admin.id),
        before=before,
        after={"display_name": admin.display_name, "role": admin.role, "status": admin.status},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await db.refresh(admin)
    return AdminOut.model_validate(admin)


@router.post("/{admin_id}/password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    admin_id: UUID,
    payload: PasswordResetIn,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    _require_superadmin(auth)
    admin = await db.get(AdminUser, admin_id)
    if admin is None:
        raise HTTPException(status_code=404, detail="管理员不存在")
    admin.password_hash = hash_password(payload.password)
    admin.password_changed_at = datetime.now(UTC)
    await _revoke_sessions(db, admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="admin.password_reset",
        target_type="admin_user",
        target_id=str(admin.id),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()


@router.delete("/{admin_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin(
    admin_id: UUID,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    _require_superadmin(auth)
    admin = await db.get(AdminUser, admin_id)
    if admin is None:
        raise HTTPException(status_code=404, detail="管理员不存在")
    if admin.id == auth.admin.id:
        raise HTTPException(status_code=400, detail="不能删除自己的账号")
    if admin.role == "superadmin" and await _active_superadmins(
        db, exclude=admin.id
    ) == 0:
        raise HTTPException(status_code=400, detail="至少保留一位启用的超级管理员")

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="admin.delete",
        target_type="admin_user",
        target_id=str(admin.id),
        before={"email": admin.email, "role": admin.role},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.delete(admin)
    await db.commit()
