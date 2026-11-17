import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.request_meta import get_client_ip, get_user_agent
from app.core.config import settings
from app.core.db import get_session
from app.core.security import hash_session_token
from app.models.admin import AdminSession, AdminUser

__all__ = [
    "AdminAuth",
    "clear_auth_cookies",
    "get_client_ip",
    "get_current_auth",
    "get_user_agent",
    "require_csrf",
    "require_roles",
    "set_auth_cookies",
]


@dataclass(slots=True)
class AdminAuth:
    admin: AdminUser
    session: AdminSession


async def get_current_auth(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AdminAuth:
    token = request.cookies.get(settings.admin_session_cookie_name)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录",
            headers={"WWW-Authenticate": "Cookie"},
        )

    now = datetime.now(UTC)
    result = await db.execute(
        select(AdminSession, AdminUser)
        .join(AdminUser, AdminUser.id == AdminSession.admin_user_id)
        .where(
            AdminSession.token_hash == hash_session_token(token),
            AdminSession.revoked_at.is_(None),
            AdminSession.expires_at > now,
            AdminUser.status == "active",
        )
    )
    row = result.first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已失效，请重新登录",
            headers={"WWW-Authenticate": "Cookie"},
        )

    auth_session, admin = row
    if (now - auth_session.last_seen_at).total_seconds() > 60:
        idle_expiry = now + timedelta(minutes=settings.admin_session_idle_minutes)
        absolute_expiry = auth_session.created_at + timedelta(
            days=settings.admin_session_absolute_days
        )
        auth_session.last_seen_at = now
        if idle_expiry > auth_session.expires_at:
            auth_session.expires_at = min(idle_expiry, absolute_expiry)
        await db.commit()

    return AdminAuth(admin=admin, session=auth_session)


async def require_csrf(
    request: Request,
    auth: Annotated[AdminAuth, Depends(get_current_auth)],
) -> AdminAuth:
    cookie = request.cookies.get(settings.admin_csrf_cookie_name)
    header = request.headers.get("x-csrf-token")
    if not cookie or not header or not secrets.compare_digest(cookie, header):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败")
    return auth


def require_roles(*roles: str):
    async def dependency(auth: Annotated[AdminAuth, Depends(get_current_auth)]) -> AdminAuth:
        if auth.admin.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
        return auth

    return dependency


def cookie_secure() -> bool:
    return settings.env == "production"


def set_auth_cookies(
    response: Response,
    *,
    token: str,
    csrf_token: str,
    max_age: int,
) -> None:
    response.set_cookie(
        key=settings.admin_session_cookie_name,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=cookie_secure(),
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=settings.admin_csrf_cookie_name,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=cookie_secure(),
        samesite="lax",
        path="/",
    )


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(
        settings.admin_session_cookie_name,
        path="/",
        secure=cookie_secure(),
        samesite="lax",
    )
    response.delete_cookie(
        settings.admin_csrf_cookie_name,
        path="/",
        secure=cookie_secure(),
        samesite="lax",
    )
