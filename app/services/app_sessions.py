from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.security import generate_session_token, hash_session_token
from app.models.app_user import AppUser, AppUserSession


@dataclass(frozen=True, slots=True)
class IssuedSession:
    session: AppUserSession
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_in: int


async def issue_app_session(
    db: AsyncSession,
    user: AppUser,
    *,
    device_name: str | None,
    ip: str | None,
    user_agent: str | None,
) -> IssuedSession:
    now = datetime.now(UTC)
    refresh_token = generate_session_token()
    device_label = (device_name or user_agent or "未知设备").strip()[:120] or "未知设备"
    if device_name or user_agent:
        # 同一设备重新登录时只保留最新会话，避免“设备数”随登录次数增长。
        await db.execute(
            update(AppUserSession)
            .where(
                AppUserSession.app_user_id == user.id,
                AppUserSession.device_name == device_label,
                AppUserSession.revoked_at.is_(None),
                AppUserSession.expires_at > now,
            )
            .values(revoked_at=now)
        )
    app_session = AppUserSession(
        app_user_id=user.id,
        refresh_token_hash=hash_session_token(refresh_token),
        device_name=device_label,
        ip=ip,
        user_agent=user_agent,
        expires_at=now + timedelta(days=settings.app_refresh_token_days),
    )
    user.last_login_at = now
    db.add(app_session)
    await db.flush()

    access_token, expires_in = create_access_token(
        user_id=user.id,
        session_id=app_session.id,
    )
    return IssuedSession(
        session=app_session,
        access_token=access_token,
        expires_in=expires_in,
        refresh_token=refresh_token,
        refresh_expires_in=settings.app_refresh_token_days * 86400,
    )
