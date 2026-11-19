from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.api.app_schemas import AppUserOut, TokenResponse
from app.api.otp_http import otp_http_error
from app.api.request_meta import get_client_ip, get_user_agent
from app.core.config import settings
from app.core.db import get_session
from app.core.security import (
    hash_app_password,
    password_needs_rehash,
    verify_password,
)
from app.models.app_user import AppUser, AppUserSession
from app.services.app_login_guard import (
    AppLoginRateLimited,
    check_login_limits,
    clear_login_failures,
    record_login_failure,
)
from app.services.app_sessions import issue_app_session
from app.services.auth_settings import (
    AppPasswordPolicyError,
    AuthPolicy,
    get_auth_policy,
    validate_app_password,
)
from app.services.email import EmailError, send_verification_code_email
from app.services.otp import (
    OtpError,
    OtpTargetError,
    discard_code,
    issue_code,
    normalize_otp_target,
    verify_code,
)
from app.services.settings import get_email_settings
from app.services.sms import SmsError, send_sms_code
from app.services.sms_settings import get_sms_settings

router = APIRouter(prefix="/auth/password", tags=["app-auth"])

CodeChannel = Literal["email", "sms"]


class PasswordLoginRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=64)
    device_name: str | None = Field(default=None, max_length=120)


class PasswordCodeRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    channel: CodeChannel = "email"


class PasswordCodeResponse(BaseModel):
    status: Literal["sent"] = "sent"
    channel: CodeChannel
    target: str
    expires_in: int
    retry_after: int


class PasswordResetRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    channel: CodeChannel = "email"
    code: str = Field(pattern=r"^\d{6}$")
    new_password: str = Field(min_length=1, max_length=64)


class PasswordUpdateRequest(BaseModel):
    new_password: str = Field(min_length=1, max_length=64)
    current_password: str | None = Field(default=None, max_length=64)


def _invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="邮箱/手机号或密码不正确",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _split_identifier(identifier: str) -> tuple[Literal["email", "phone"], str]:
    channel: Literal["email", "phone"] = "email" if "@" in identifier else "phone"
    try:
        return channel, normalize_otp_target(channel, identifier)
    except OtpTargetError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


async def _find_user(
    db: AsyncSession, channel: Literal["email", "phone"], target: str
) -> AppUser | None:
    column = AppUser.email if channel == "email" else AppUser.phone
    result = await db.execute(select(AppUser).where(column == target))
    return result.scalar_one_or_none()


def _resolve_delivery(
    user: AppUser, channel: CodeChannel, policy: AuthPolicy
) -> tuple[Literal["email", "phone"], str]:
    if channel == "sms":
        if not policy.sms_reset_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="短信验证码修改暂未启用，请使用邮箱验证码",
            )
        if not user.phone:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="该账号未绑定手机号，收不到短信验证码，请改用邮箱验证码",
            )
        return "phone", user.phone
    if not user.email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该账号未绑定邮箱，收不到邮件验证码，请改用短信验证码",
        )
    return "email", user.email


def _mask(value: str, channel: CodeChannel) -> str:
    if channel == "email":
        name, _, domain = value.partition("@")
        visible = name[:2] if len(name) > 2 else name[:1]
        return f"{visible}***@{domain}"
    return f"{value[:3]}****{value[-4:]}"


def _validate_new_password(password: str, policy: AuthPolicy) -> None:
    try:
        validate_app_password(password, policy)
    except AppPasswordPolicyError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.post("/login", response_model=TokenResponse)
async def password_login(
    payload: PasswordLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    channel, target = _split_identifier(payload.identifier)
    ip = get_client_ip(request)
    try:
        await check_login_limits(ip=ip, identifier=target)
    except AppLoginRateLimited as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc

    user = await _find_user(db, channel, target)
    if user is None or not user.password_hash:
        await record_login_failure(ip=ip, identifier=target)
        raise _invalid_credentials()
    if not verify_password(user.password_hash, payload.password):
        await record_login_failure(ip=ip, identifier=target)
        raise _invalid_credentials()
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    await clear_login_failures(ip=ip, identifier=target)
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_app_password(payload.password)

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
    )


@router.post("/codes", response_model=PasswordCodeResponse)
async def send_password_code(
    payload: PasswordCodeRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PasswordCodeResponse:
    policy = await get_auth_policy(db)
    lookup_channel, lookup_target = _split_identifier(payload.identifier)
    user = await _find_user(db, lookup_channel, lookup_target)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "暂无此账号，可能是通过微信 / 抖音 / 支付宝等第三方登录方式注册的。"
                "请返回登录页用对应方式登录，再在「个人资料」里绑定手机号或邮箱。"
            ),
        )

    otp_channel, target = _resolve_delivery(user, payload.channel, policy)
    ip = get_client_ip(request)
    try:
        code = await issue_code(channel=otp_channel, target=target, ip=ip)
    except OtpError as exc:
        raise otp_http_error(exc) from exc

    try:
        if otp_channel == "phone":
            await send_sms_code(
                await get_sms_settings(db),
                phone=target,
                code=code,
                template_key="reset",
            )
        else:
            await send_verification_code_email(
                db,
                await get_email_settings(db),
                to=target,
                code=code,
                ttl_seconds=settings.app_otp_ttl_seconds,
            )
    except (SmsError, EmailError) as exc:
        await discard_code(channel=otp_channel, target=target)
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    await db.commit()
    return PasswordCodeResponse(
        channel=payload.channel,
        target=_mask(target, payload.channel),
        expires_in=settings.app_otp_ttl_seconds,
        retry_after=settings.app_otp_cooldown_seconds,
    )


@router.post("/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    payload: PasswordResetRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    policy = await get_auth_policy(db)
    _validate_new_password(payload.new_password, policy)

    lookup_channel, lookup_target = _split_identifier(payload.identifier)
    user = await _find_user(db, lookup_channel, lookup_target)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="暂无此账号，验证码已失效，请重新获取",
        )
    otp_channel, target = _resolve_delivery(user, payload.channel, policy)

    try:
        await verify_code(channel=otp_channel, target=target, code=payload.code)
    except OtpError as exc:
        raise otp_http_error(exc) from exc

    if user.password_hash and verify_password(user.password_hash, payload.new_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="新密码不能与原密码相同"
        )

    user.password_hash = hash_app_password(payload.new_password)
    user.password_updated_at = datetime.now(UTC)
    await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.app_user_id == user.id,
            AppUserSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    await db.commit()


@router.put("", status_code=status.HTTP_204_NO_CONTENT)
async def update_password(
    payload: PasswordUpdateRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    policy = await get_auth_policy(db)
    _validate_new_password(payload.new_password, policy)

    user = auth.user
    if user.password_hash:
        if not payload.current_password or not verify_password(
            user.password_hash, payload.current_password
        ):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前密码不正确")
        if verify_password(user.password_hash, payload.new_password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="新密码不能与原密码相同"
            )

    user.password_hash = hash_app_password(payload.new_password)
    user.password_updated_at = datetime.now(UTC)
    await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.app_user_id == user.id,
            AppUserSession.id != auth.session.id,
            AppUserSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    await db.commit()
