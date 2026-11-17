from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_tokens import AccessTokenError, decode_access_token
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserSession


@dataclass(slots=True)
class AppAuth:
    user: AppUser
    session: AppUserSession


def _unauthorized(detail: str = "访问凭证无效或已过期") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def bearer_token(header: str) -> str:
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("请先登录")
    return token.strip()


async def resolve_app_auth(db: AsyncSession, token: str) -> AppAuth:
    """REST 依赖与 WebSocket 握手共用的凭证校验。"""
    try:
        claims = decode_access_token(token)
    except AccessTokenError as exc:
        raise _unauthorized(str(exc)) from exc

    now = datetime.now(UTC)
    result = await db.execute(
        select(AppUserSession, AppUser)
        .join(AppUser, AppUser.id == AppUserSession.app_user_id)
        .where(
            AppUserSession.id == claims.session_id,
            AppUserSession.app_user_id == claims.user_id,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > now,
            AppUser.status == "active",
        )
    )
    row = result.first()
    if row is None:
        raise _unauthorized("登录已失效，请重新登录")
    app_session, user = row
    return AppAuth(user=user, session=app_session)


async def get_current_app_auth(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppAuth:
    token = bearer_token(request.headers.get("authorization", ""))
    return await resolve_app_auth(db, token)
