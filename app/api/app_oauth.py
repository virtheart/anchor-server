from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_schemas import AppUserOut, TokenResponse
from app.api.otp_http import otp_http_error
from app.api.request_meta import get_client_ip, get_user_agent
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserIdentity
from app.services.alipay_oauth import (
    AlipayIdentity,
    AlipayOAuthError,
    AlipayOAuthUnavailable,
    build_auth_info,
    fetch_identity,
)
from app.services.alipay_settings import get_alipay_settings
from app.services.app_sessions import IssuedSession, issue_app_session
from app.services.auth_settings import get_auth_policy
from app.services.oauth_settings import get_xiaomi_settings
from app.services.oauth_tickets import (
    OAuthTicketInvalid,
    OAuthTicketUnavailable,
    PendingOAuthAccount,
    consume_ticket,
    issue_ticket,
    read_ticket,
)
from app.services.otp import OtpError, OtpTargetError, normalize_otp_target, verify_code
from app.services.xiaomi_oauth import (
    XiaomiIdentity,
    XiaomiOAuthError,
    XiaomiOAuthRejected,
    XiaomiOAuthUnavailable,
    fetch_one_click_identity,
    normalize_phone,
)

router = APIRouter(prefix="/auth/oauth", tags=["app-oauth"])


class XiaomiOneClickRequest(BaseModel):
    code: str = Field(min_length=8, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class OAuthProvidersResponse(BaseModel):
    xiaomi: bool
    alipay: bool
    wechat: bool = False


class AlipayAuthInfoResponse(BaseModel):
    auth_info: str


class AlipayLoginRequest(BaseModel):
    auth_code: str = Field(min_length=8, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class AlipayLoginResponse(BaseModel):
    """已绑定直接返回 token；未绑定只返回一次性票据，不建号。"""

    status: Literal["ok", "account_required"]
    tokens: TokenResponse | None = None
    ticket: str | None = None


class AlipayRegisterRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    device_name: str | None = Field(default=None, max_length=120)


class AlipayBindRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    channel: Literal["phone", "email"]
    target: str = Field(min_length=3, max_length=320)
    code: str = Field(pattern=r"^\d{6}$")
    device_name: str | None = Field(default=None, max_length=120)


@router.get("/providers", response_model=OAuthProvidersResponse)
async def oauth_providers(
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OAuthProvidersResponse:
    xiaomi = await get_xiaomi_settings(db)
    alipay = await get_alipay_settings(db)
    return OAuthProvidersResponse(xiaomi=xiaomi.configured, alipay=alipay.configured)


@router.post("/alipay/auth-info", response_model=AlipayAuthInfoResponse)
async def alipay_auth_info(
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AlipayAuthInfoResponse:
    config = await get_alipay_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="支付宝登录尚未启用或未完成配置",
        )
    try:
        auth_info = build_auth_info(config)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="支付宝应用私钥格式不正确",
        ) from exc
    return AlipayAuthInfoResponse(auth_info=auth_info)


@router.post("/alipay/login", response_model=AlipayLoginResponse)
async def alipay_login(
    payload: AlipayLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AlipayLoginResponse:
    config = await get_alipay_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="支付宝登录尚未启用或未完成配置",
        )

    try:
        identity = await fetch_identity(config, code=payload.auth_code)
    except AlipayOAuthUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except AlipayOAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    row = await _find_alipay_identity(db, identity.provider_user_id)
    if row is None:
        ticket = await _issue_alipay_ticket(identity)
        return AlipayLoginResponse(status="account_required", ticket=ticket)

    stored, user = row
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    _touch_identity(
        stored,
        open_id=identity.open_id,
        claims=identity.claims,
        now=datetime.now(UTC),
    )
    issued = await issue_app_session(
        db,
        user,
        device_name=payload.device_name,
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return AlipayLoginResponse(
        status="ok",
        tokens=_token_response(issued, user, is_new_user=False),
    )


@router.post("/alipay/register", response_model=TokenResponse)
async def alipay_register(
    payload: AlipayRegisterRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    account = await _read_alipay_ticket(payload.ticket)
    now = datetime.now(UTC)
    row = await _find_alipay_identity(db, account.provider_user_id)
    if row is not None:
        stored, user = row
        if user.status != "active":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")
        _touch_identity(
            stored,
            open_id=account.open_id,
            claims=account.claims,
            now=now,
        )
        issued = await issue_app_session(
            db,
            user,
            device_name=payload.device_name,
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()
        await consume_ticket(payload.ticket)
        return _token_response(issued, user, is_new_user=False)

    user = AppUser(display_name="Anchor 用户")
    db.add(user)
    await db.flush()
    db.add(_alipay_identity_row(user.id, account, now))
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该支付宝账号已注册，请直接登录",
        ) from exc

    issued = await issue_app_session(
        db,
        user,
        device_name=payload.device_name,
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await consume_ticket(payload.ticket)
    return _token_response(issued, user, is_new_user=True)


@router.post("/alipay/bind", response_model=TokenResponse)
async def alipay_bind(
    payload: AlipayBindRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    account = await _read_alipay_ticket(payload.ticket)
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
        raise otp_http_error(exc) from exc

    if payload.channel == "phone":
        result = await db.execute(select(AppUser).where(AppUser.phone == target))
    else:
        result = await db.execute(select(AppUser).where(AppUser.email == target))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="未找到该账号，请确认邮箱或手机号，或选择注册新账号",
        )
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    now = datetime.now(UTC)
    row = await _find_alipay_identity(db, account.provider_user_id)
    if row is not None:
        stored, owner = row
        if owner.id != user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="该支付宝账号已绑定其他 Anchor 账号",
            )
        _touch_identity(
            stored,
            open_id=account.open_id,
            claims=account.claims,
            now=now,
        )
    else:
        db.add(_alipay_identity_row(user.id, account, now))

    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该支付宝账号已绑定其他 Anchor 账号",
        ) from exc

    issued = await issue_app_session(
        db,
        user,
        device_name=payload.device_name,
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await consume_ticket(payload.ticket)
    return _token_response(issued, user, is_new_user=False)


@router.post("/xiaomi/one-click", response_model=TokenResponse)
async def xiaomi_one_click(
    payload: XiaomiOneClickRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    config = await get_xiaomi_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="小米一键登录尚未启用或未完成配置",
        )

    try:
        identity = await fetch_one_click_identity(config, code=payload.code)
    except XiaomiOAuthUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except XiaomiOAuthRejected as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except XiaomiOAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    phone = normalize_phone(identity)
    if not phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="小米账号未返回手机号",
        )

    user, is_new_user = await _resolve_user(db, identity, phone)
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


async def _resolve_user(
    db: AsyncSession, identity: XiaomiIdentity, phone: str
) -> tuple[AppUser, bool]:
    now = datetime.now(UTC)
    result = await db.execute(
        select(AppUserIdentity, AppUser)
        .join(AppUser, AppUser.id == AppUserIdentity.app_user_id)
        .where(
            AppUserIdentity.provider == "xiaomi",
            AppUserIdentity.provider_user_id == identity.provider_user_id,
        )
    )
    row = result.first()
    if row is not None:
        stored_identity, user = row
        stored_identity.open_id = identity.open_id
        stored_identity.union_id = identity.union_id
        stored_identity.raw_profile = identity.claims
        stored_identity.last_login_at = now
        await db.flush()
        return user, False

    result = await db.execute(select(AppUser).where(AppUser.phone == phone))
    user = result.scalar_one_or_none()
    is_new_user = user is None
    if user is None:
        user = AppUser(phone=phone, display_name="Anchor 用户")
        db.add(user)
        await db.flush()

    db.add(
        AppUserIdentity(
            app_user_id=user.id,
            provider="xiaomi",
            provider_user_id=identity.provider_user_id,
            open_id=identity.open_id,
            union_id=identity.union_id,
            raw_profile=identity.claims,
            last_login_at=now,
        )
    )
    await db.flush()
    return user, is_new_user


async def _find_alipay_identity(
    db: AsyncSession, provider_user_id: str
) -> tuple[AppUserIdentity, AppUser] | None:
    """按 (provider='alipay', provider_user_id) 精确查找。

    provider 必须参与条件：不同渠道的 openid 值可能相同，不能跨渠道复用。
    """

    result = await db.execute(
        select(AppUserIdentity, AppUser)
        .join(AppUser, AppUser.id == AppUserIdentity.app_user_id)
        .where(
            AppUserIdentity.provider == "alipay",
            AppUserIdentity.provider_user_id == provider_user_id,
        )
    )
    return result.first()


def _touch_identity(
    stored: AppUserIdentity,
    *,
    open_id: str | None,
    claims: dict[str, object],
    now: datetime,
) -> None:
    if open_id:
        stored.open_id = open_id
    stored.raw_profile = claims
    stored.last_login_at = now


def _alipay_identity_row(
    user_id: UUID, account: PendingOAuthAccount, now: datetime
) -> AppUserIdentity:
    return AppUserIdentity(
        app_user_id=user_id,
        provider="alipay",
        provider_user_id=account.provider_user_id,
        open_id=account.open_id,
        raw_profile=account.claims,
        last_login_at=now,
    )


async def _issue_alipay_ticket(identity: AlipayIdentity) -> str:
    try:
        return await issue_ticket(
            PendingOAuthAccount(
                provider="alipay",
                provider_user_id=identity.provider_user_id,
                open_id=identity.open_id,
                user_id=identity.user_id,
                claims=identity.claims,
            )
        )
    except OAuthTicketUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


async def _read_alipay_ticket(ticket: str) -> PendingOAuthAccount:
    try:
        account = await read_ticket(ticket)
    except OAuthTicketUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OAuthTicketInvalid as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if account.provider != "alipay":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="登录信息与当前登录方式不匹配",
        )
    return account


def _token_response(
    issued: IssuedSession, user: AppUser, *, is_new_user: bool
) -> TokenResponse:
    return TokenResponse(
        access_token=issued.access_token,
        expires_in=issued.expires_in,
        refresh_token=issued.refresh_token,
        refresh_expires_in=issued.refresh_expires_in,
        user=AppUserOut.model_validate(user),
        is_new_user=is_new_user,
    )
