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


def _ai_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": "ai_unavailable", "message": "AI 助手暂未对当前账号开放"},
    )


async def require_beta_cohort(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
) -> AppAuth:
    """AI 能力只对后台标记为内测分组的账号开放。"""
    if auth.user.cohort != "beta":
        raise _ai_unavailable()
    return auth


async def get_optional_app_auth(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppAuth | None:
    """匿名可访问的接口用它区分登录用户；凭证无效时按未登录处理。"""
    if not request.headers.get("authorization", "").strip():
        return None
    try:
        return await get_current_app_auth(request, db)
    except HTTPException:
        return None
