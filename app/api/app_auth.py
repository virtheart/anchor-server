from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.api.app_profile import AppMeOut, load_me
from app.api.app_schemas import AppUserOut, TokenResponse
from app.api.request_meta import get_client_ip, get_user_agent
from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import get_session
from app.core.security import generate_session_token, hash_session_token
from app.models.app_user import AppUser, AppUserSession
from app.services.app_sessions import issue_app_session
from app.services.auth_settings import get_auth_policy
from app.services.email import EmailError, send_verification_code_email
from app.services.otp import (
    OtpCooldown,
    OtpError,
    OtpInvalid,
    OtpRateLimited,
    OtpTargetError,
    OtpUnavailable,
    discard_code,
    issue_code,
    normalize_otp_target,
    verify_code,
)
from app.services.settings import get_email_settings
from app.services.sms import SmsError, send_sms_code
from app.services.sms_settings import get_sms_settings

router = APIRouter(prefix="/auth", tags=["app-auth"])

OtpChannel = Literal["phone", "email"]


class SendCodeRequest(BaseModel):
    channel: OtpChannel
    target: str = Field(min_length=3, max_length=320)


class SendCodeResponse(BaseModel):
    status: Literal["sent"] = "sent"
    channel: OtpChannel
    target: str
    expires_in: int
    retry_after: int


class LoginRequest(BaseModel):
    channel: OtpChannel
    target: str = Field(min_length=3, max_length=320)
    code: str = Field(pattern=r"^\d{6}$")
    device_name: str | None = Field(default=None, max_length=120)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=200)


def _otp_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (OtpCooldown, OtpRateLimited)):
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, OtpUnavailable):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, OtpTargetError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    if isinstance(exc, OtpInvalid):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="验证码校验失败")


@router.post("/codes", response_model=SendCodeResponse)
async def send_code(
    payload: SendCodeRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SendCodeResponse:
    try:
        target = normalize_otp_target(payload.channel, payload.target)
    except OtpTargetError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if payload.channel == "phone" and not (await get_auth_policy(db)).sms_login_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="短信验证码登录暂未启用，请使用邮箱登录",
        )

    ip = get_client_ip(request)
    try:
        code = await issue_code(channel=payload.channel, target=target, ip=ip)
    except OtpError as exc:
        raise _otp_http_error(exc) from exc

    try:
        if payload.channel == "phone":
            sms_config = await get_sms_settings(db)
            await send_sms_code(sms_config, phone=target, code=code)
        else:
            email_config = await get_email_settings(db)
            await send_verification_code_email(
                db,
                email_config,
                to=target,
                code=code,
                ttl_seconds=settings.app_otp_ttl_seconds,
            )
    except (SmsError, EmailError) as exc:
        await discard_code(channel=payload.channel, target=target)
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    await db.commit()
    return SendCodeResponse(
        channel=payload.channel,
        target=target,
        expires_in=settings.app_otp_ttl_seconds,
        retry_after=settings.app_otp_cooldown_seconds,
    )


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    if payload.channel == "phone" and not (await get_auth_policy(db)).sms_login_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="短信验证码登录暂未启用，请使用邮箱登录",
        )

    try:
        target = normalize_otp_target(payload.channel, payload.target)
        await verify_code(channel=payload.channel, target=target, code=payload.code)
    except OtpTargetError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except OtpError as exc:
        raise _otp_http_error(exc) from exc

    if payload.channel == "phone":
        result = await db.execute(select(AppUser).where(AppUser.phone == target))
    else:
        result = await db.execute(select(AppUser).where(AppUser.email == target))
    user = result.scalar_one_or_none()
    is_new_user = user is None

    if user is None:
        user = AppUser(
            phone=target if payload.channel == "phone" else None,
            email=target if payload.channel == "email" else None,
            display_name="Anchor 用户",
        )
        db.add(user)
        await db.flush()

    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    issued = await issue_app_session(
        db,
        user,
        device_name=payload.device_name,
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()

    return TokenResponse(
        access_token=issued.access_token,
        expires_in=issued.expires_in,
        refresh_token=issued.refresh_token,
        refresh_expires_in=issued.refresh_expires_in,
        user=AppUserOut.model_validate(user),
        is_new_user=is_new_user,
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    payload: RefreshRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    old_hash = hash_session_token(payload.refresh_token)
    result = await db.execute(
        select(AppUserSession, AppUser)
        .join(AppUser, AppUser.id == AppUserSession.app_user_id)
        .where(
            AppUserSession.refresh_token_hash == old_hash,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > datetime.now(UTC),
        )
    )
    row = result.first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="刷新凭证已失效，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    app_session, user = row
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    now = datetime.now(UTC)
    new_refresh_token = generate_session_token()
    rotated = await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.id == app_session.id,
            AppUserSession.refresh_token_hash == old_hash,
            AppUserSession.revoked_at.is_(None),
        )
        .values(
            refresh_token_hash=hash_session_token(new_refresh_token),
            last_seen_at=now,
        )
    )
    if rotated.rowcount != 1:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="刷新凭证已失效，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    await db.commit()

    access_token, expires_in = create_access_token(user_id=user.id, session_id=app_session.id)
    remaining = int((app_session.expires_at - now).total_seconds())
    return TokenResponse(
        access_token=access_token,
        expires_in=expires_in,
        refresh_token=new_refresh_token,
        refresh_expires_in=max(remaining, 0),
        user=AppUserOut.model_validate(user),
    )


@router.get("/me", response_model=AppMeOut)
async def me(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppMeOut:
    return await load_me(db, auth.user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    auth.session.revoked_at = datetime.now(UTC)
    await db.commit()
