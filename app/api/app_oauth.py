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
from app.services.display_names import display_name_for
from app.services.douyin_oauth import (
    DouyinIdentity,
    DouyinOAuthError,
    DouyinOAuthUnavailable,
)
from app.services.douyin_oauth import (
    fetch_identity as fetch_douyin_identity,
)
from app.services.douyin_settings import get_douyin_settings
from app.services.oauth_profile import profile_of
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
from app.services.wechat_oauth import (
    WeChatIdentity,
    WeChatOAuthError,
    WeChatOAuthRejected,
    WeChatOAuthUnavailable,
)
from app.services.wechat_oauth import (
    fetch_identity as fetch_wechat_identity,
)
from app.services.wechat_settings import get_wechat_settings
from app.services.xiaomi_oauth import (
    XiaomiIdentity,
    XiaomiOAuthError,
    XiaomiOAuthRejected,
    XiaomiOAuthUnavailable,
    fetch_one_click_identity,
    normalize_phone,
)

router = APIRouter(prefix="/auth/oauth", tags=["app-oauth"])

_PROVIDER_LABELS = {"alipay": "支付宝", "douyin": "抖音", "wechat": "微信"}

ProviderIdentity = AlipayIdentity | DouyinIdentity | WeChatIdentity


class XiaomiOneClickRequest(BaseModel):
    code: str = Field(min_length=8, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class OAuthProvidersResponse(BaseModel):
    xiaomi: bool
    alipay: bool
    douyin: bool
    wechat: bool = False


class AlipayAuthInfoResponse(BaseModel):
    auth_info: str


class DouyinConfigResponse(BaseModel):
    client_key: str


class WeChatConfigResponse(BaseModel):
    """客户端注册 SDK 需要的公开参数；AppSecret 永不下发。"""

    app_id: str
    universal_link: str


class AlipayLoginRequest(BaseModel):
    auth_code: str = Field(min_length=8, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class DouyinLoginRequest(BaseModel):
    auth_code: str = Field(min_length=8, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class WeChatLoginRequest(BaseModel):
    auth_code: str = Field(min_length=8, max_length=4096)
    device_name: str | None = Field(default=None, max_length=120)


class OAuthLoginResponse(BaseModel):
    """已绑定直接返回 token；未绑定只返回一次性票据，不建号。"""

    status: Literal["ok", "account_required"]
    tokens: TokenResponse | None = None
    ticket: str | None = None


class AlipayRegisterRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    device_name: str | None = Field(default=None, max_length=120)


class DouyinRegisterRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    device_name: str | None = Field(default=None, max_length=120)


class WeChatRegisterRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    device_name: str | None = Field(default=None, max_length=120)


class AlipayBindRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    channel: Literal["phone", "email"]
    target: str = Field(min_length=3, max_length=320)
    code: str = Field(pattern=r"^\d{6}$")
    device_name: str | None = Field(default=None, max_length=120)


class DouyinBindRequest(BaseModel):
    ticket: str = Field(min_length=20, max_length=200)
    channel: Literal["phone", "email"]
    target: str = Field(min_length=3, max_length=320)
    code: str = Field(pattern=r"^\d{6}$")
    device_name: str | None = Field(default=None, max_length=120)


class WeChatBindRequest(BaseModel):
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
    douyin = await get_douyin_settings(db)
    wechat = await get_wechat_settings(db)
    return OAuthProvidersResponse(
        xiaomi=xiaomi.configured,
        alipay=alipay.configured,
        douyin=douyin.configured,
        wechat=wechat.configured,
    )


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


@router.post("/alipay/login", response_model=OAuthLoginResponse)
async def alipay_login(
    payload: AlipayLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OAuthLoginResponse:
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

    return await _login_with_identity(
        db,
        request,
        provider="alipay",
        identity=identity,
        device_name=payload.device_name,
    )


@router.post("/alipay/register", response_model=TokenResponse)
async def alipay_register(
    payload: AlipayRegisterRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    return await _register_with_ticket(
        db,
        request,
        payload.ticket,
        payload.device_name,
        provider="alipay",
    )


@router.post("/alipay/bind", response_model=TokenResponse)
async def alipay_bind(
    payload: AlipayBindRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    return await _bind_with_ticket(db, request, payload, provider="alipay")


@router.get("/douyin/config", response_model=DouyinConfigResponse)
async def douyin_config(
    db: Annotated[AsyncSession, Depends(get_session)],
) -> DouyinConfigResponse:
    config = await get_douyin_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="抖音登录尚未启用或未完成配置",
        )
    return DouyinConfigResponse(client_key=config.client_key)


@router.post("/douyin/login", response_model=OAuthLoginResponse)
async def douyin_login(
    payload: DouyinLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OAuthLoginResponse:
    config = await get_douyin_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="抖音登录尚未启用或未完成配置",
        )

    try:
        identity = await fetch_douyin_identity(config, code=payload.auth_code)
    except DouyinOAuthUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except DouyinOAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _login_with_identity(
        db,
        request,
        provider="douyin",
        identity=identity,
        device_name=payload.device_name,
    )


@router.post("/douyin/register", response_model=TokenResponse)
async def douyin_register(
    payload: DouyinRegisterRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    return await _register_with_ticket(
        db,
        request,
        payload.ticket,
        payload.device_name,
        provider="douyin",
    )


@router.post("/douyin/bind", response_model=TokenResponse)
async def douyin_bind(
    payload: DouyinBindRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    return await _bind_with_ticket(db, request, payload, provider="douyin")


@router.get("/wechat/config", response_model=WeChatConfigResponse)
async def wechat_config(
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WeChatConfigResponse:
    config = await get_wechat_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="微信登录尚未启用或未完成配置",
        )
    return WeChatConfigResponse(
        app_id=config.app_id,
        universal_link=config.universal_link,
    )


@router.post("/wechat/login", response_model=OAuthLoginResponse)
async def wechat_login(
    payload: WeChatLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OAuthLoginResponse:
    config = await get_wechat_settings(db)
    if not config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="微信登录尚未启用或未完成配置",
        )

    try:
        identity = await fetch_wechat_identity(config, code=payload.auth_code)
    except WeChatOAuthUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except WeChatOAuthRejected as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except WeChatOAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _login_with_identity(
        db,
        request,
        provider="wechat",
        identity=identity,
        device_name=payload.device_name,
    )


@router.post("/wechat/register", response_model=TokenResponse)
async def wechat_register(
    payload: WeChatRegisterRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    return await _register_with_ticket(
        db,
        request,
        payload.ticket,
        payload.device_name,
        provider="wechat",
    )


@router.post("/wechat/bind", response_model=TokenResponse)
async def wechat_bind(
    payload: WeChatBindRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    return await _bind_with_ticket(db, request, payload, provider="wechat")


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

    try:
        phone = normalize_phone(identity)
    except OtpTargetError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="小米账号未返回手机号",
        )

    client_ip = get_client_ip(request)
    user, is_new_user = await _resolve_user(db, identity, phone, registration_ip=client_ip)
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    issued = await issue_app_session(
        db,
        user,
        device_name=payload.device_name,
        ip=client_ip,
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


async def _login_with_identity(
    db: AsyncSession,
    request: Request,
    *,
    provider: str,
    identity: ProviderIdentity,
    device_name: str | None,
) -> OAuthLoginResponse:
    row = await _find_identity(db, provider, identity.provider_user_id)
    if row is None:
        ticket = await _issue_identity_ticket(
            provider=provider,
            provider_user_id=identity.provider_user_id,
            open_id=identity.open_id,
            user_id=identity.user_id,
            claims=identity.claims,
        )
        return OAuthLoginResponse(status="account_required", ticket=ticket)

    stored, user = row
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")

    _touch_identity(
        stored,
        provider=provider,
        open_id=identity.open_id,
        claims=identity.claims,
        now=datetime.now(UTC),
    )
    issued = await issue_app_session(
        db,
        user,
        device_name=device_name,
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return OAuthLoginResponse(
        status="ok",
        tokens=_token_response(issued, user, is_new_user=False),
    )


async def _register_with_ticket(
    db: AsyncSession,
    request: Request,
    ticket: str,
    device_name: str | None,
    *,
    provider: str,
) -> TokenResponse:
    account = await _read_identity_ticket(ticket, provider=provider)
    label = _PROVIDER_LABELS[provider]
    now = datetime.now(UTC)
    client_ip = get_client_ip(request)
    row = await _find_identity(db, provider, account.provider_user_id)
    if row is not None:
        stored, user = row
        if user.status != "active":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被停用")
        _touch_identity(
            stored,
            provider=provider,
            open_id=account.open_id,
            claims=account.claims,
            now=now,
        )
        issued = await issue_app_session(
            db,
            user,
            device_name=device_name,
            ip=client_ip,
            user_agent=get_user_agent(request),
        )
        await db.commit()
        await consume_ticket(ticket)
        return _token_response(issued, user, is_new_user=False)

    user = AppUser(
        display_name=display_name_for(provider, account.claims),
        registration_ip=client_ip,
    )
    db.add(user)
    await db.flush()
    db.add(_identity_row(user.id, account, now))
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"该{label}账号已注册，请直接登录",
        ) from exc

    issued = await issue_app_session(
        db,
        user,
        device_name=device_name,
        ip=client_ip,
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await consume_ticket(ticket)
    return _token_response(issued, user, is_new_user=True)


async def _bind_with_ticket(
    db: AsyncSession,
    request: Request,
    payload: AlipayBindRequest | DouyinBindRequest | WeChatBindRequest,
    *,
    provider: str,
) -> TokenResponse:
    account = await _read_identity_ticket(payload.ticket, provider=provider)
    label = _PROVIDER_LABELS[provider]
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
    row = await _find_identity(db, provider, account.provider_user_id)
    if row is not None:
        stored, owner = row
        if owner.id != user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"该{label}账号已绑定其他 Anchor 账号",
            )
        _touch_identity(
            stored,
            provider=provider,
            open_id=account.open_id,
            claims=account.claims,
            now=now,
        )
    else:
        db.add(_identity_row(user.id, account, now))

    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"该{label}账号已绑定其他 Anchor 账号",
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


async def _resolve_user(
    db: AsyncSession,
    identity: XiaomiIdentity,
    phone: str,
    *,
    registration_ip: str | None,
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
        user = AppUser(
            phone=phone,
            display_name=display_name_for("xiaomi", identity.claims),
            registration_ip=registration_ip,
        )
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


async def _find_identity(
    db: AsyncSession, provider: str, provider_user_id: str
) -> tuple[AppUserIdentity, AppUser] | None:
    """按 (provider, provider_user_id) 精确查找。

    provider 必须参与条件：不同渠道的 openid 值可能相同，不能跨渠道复用。
    """

    result = await db.execute(
        select(AppUserIdentity, AppUser)
        .join(AppUser, AppUser.id == AppUserIdentity.app_user_id)
        .where(
            AppUserIdentity.provider == provider,
            AppUserIdentity.provider_user_id == provider_user_id,
        )
    )
    return result.first()


def _touch_identity(
    stored: AppUserIdentity,
    *,
    provider: str,
    open_id: str | None,
    claims: dict[str, object],
    now: datetime,
) -> None:
    if open_id:
        stored.open_id = open_id
    nickname, avatar_url = profile_of(provider, claims)
    if nickname:
        stored.nickname = nickname
    if avatar_url:
        stored.avatar_url = avatar_url
    stored.raw_profile = claims
    stored.last_login_at = now


def _identity_row(user_id: UUID, account: PendingOAuthAccount, now: datetime) -> AppUserIdentity:
    nickname, avatar_url = profile_of(account.provider, account.claims)
    return AppUserIdentity(
        app_user_id=user_id,
        provider=account.provider,
        provider_user_id=account.provider_user_id,
        open_id=account.open_id,
        nickname=nickname,
        avatar_url=avatar_url,
        raw_profile=account.claims,
        last_login_at=now,
    )


async def _issue_identity_ticket(
    *,
    provider: str,
    provider_user_id: str,
    open_id: str | None,
    user_id: str | None,
    claims: dict[str, object],
) -> str:
    try:
        return await issue_ticket(
            PendingOAuthAccount(
                provider=provider,
                provider_user_id=provider_user_id,
                open_id=open_id,
                user_id=user_id,
                claims=claims,
            )
        )
    except OAuthTicketUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


async def _read_identity_ticket(ticket: str, *, provider: str) -> PendingOAuthAccount:
    try:
        account = await read_ticket(ticket)
    except OAuthTicketUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OAuthTicketInvalid as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if account.provider != provider:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="登录信息与当前登录方式不匹配",
        )
    return account


def _token_response(issued: IssuedSession, user: AppUser, *, is_new_user: bool) -> TokenResponse:
    return TokenResponse(
        access_token=issued.access_token,
        expires_in=issued.expires_in,
        refresh_token=issued.refresh_token,
        refresh_expires_in=issued.refresh_expires_in,
        user=AppUserOut.model_validate(user),
        is_new_user=is_new_user,
    )
