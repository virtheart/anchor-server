from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    clear_auth_cookies,
    get_client_ip,
    get_current_auth,
    get_user_agent,
    require_csrf,
    set_auth_cookies,
)
from app.core.config import settings
from app.core.db import get_session
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
    normalize_email,
    verify_password,
)
from app.models.admin import AdminSession, AdminUser
from app.services.audit import record_audit
from app.services.login_guard import (
    LoginRateLimited,
    check_login_limits,
    clear_login_failures,
    record_login_failure,
)

router = APIRouter(prefix="/auth", tags=["admin-auth"])

_DUMMY_HASH = hash_password("AnchorDummyPassword!2026")


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class AdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    display_name: str
    role: str
    last_login_at: datetime | None


class MeResponse(BaseModel):
    admin: AdminOut
    session_expires_at: datetime


@router.post("/login", response_model=MeResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> MeResponse:
    email = normalize_email(str(payload.email))
    ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    try:
        await check_login_limits(ip=ip, email=email)
    except LoginRateLimited as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc

    result = await db.execute(select(AdminUser).where(AdminUser.email == email))
    admin = result.scalar_one_or_none()

    if admin is None:
        verify_password(_DUMMY_HASH, payload.password)
    if (
        admin is None
        or admin.status != "active"
        or not verify_password(admin.password_hash, payload.password)
    ):
        await record_login_failure(ip=ip, email=email)
        await record_audit(
            db,
            admin_user_id=admin.id if admin else None,
            action="auth.login_failed",
            target_type="admin_user",
            target_id=str(admin.id) if admin else email,
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="邮箱或密码错误",
        )

    now = datetime.now(UTC)
    await clear_login_failures(ip=ip, email=email)
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    expires_at = now + timedelta(minutes=settings.admin_session_idle_minutes)
    admin.last_login_at = now
    db.add(
        AdminSession(
            admin_user_id=admin.id,
            token_hash=hash_session_token(token),
            ip=ip,
            user_agent=user_agent,
            expires_at=expires_at,
        )
    )
    await record_audit(
        db,
        admin_user_id=admin.id,
        action="auth.login",
        target_type="admin_user",
        target_id=str(admin.id),
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()

    set_auth_cookies(
        response,
        token=token,
        csrf_token=csrf_token,
        max_age=settings.admin_session_idle_minutes * 60,
    )
    return MeResponse(
        admin=AdminOut.model_validate(admin),
        session_expires_at=expires_at,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    auth.session.revoked_at = datetime.now(UTC)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="auth.logout",
        target_type="admin_user",
        target_id=str(auth.admin.id),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    clear_auth_cookies(response)


@router.get("/me", response_model=MeResponse)
async def me(auth: Annotated[AdminAuth, Depends(get_current_auth)]) -> MeResponse:
    return MeResponse(
        admin=AdminOut.model_validate(auth.admin),
        session_expires_at=auth.session.expires_at,
    )
