from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_schemas import AppUserOut, TokenResponse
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
from app.services.app_sessions import issue_app_session
from app.services.oauth_settings import get_xiaomi_settings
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


@router.post("/alipay/login", response_model=TokenResponse)
async def alipay_login(
    payload: AlipayLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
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

    user, is_new_user = await _resolve_alipay_user(db, identity)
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


async def _resolve_alipay_user(
    db: AsyncSession, identity: AlipayIdentity
) -> tuple[AppUser, bool]:
    now = datetime.now(UTC)
    result = await db.execute(
        select(AppUserIdentity, AppUser)
        .join(AppUser, AppUser.id == AppUserIdentity.app_user_id)
        .where(
            AppUserIdentity.provider == "alipay",
            AppUserIdentity.provider_user_id == identity.provider_user_id,
        )
    )
    row = result.first()
    if row is not None:
        stored_identity, user = row
        stored_identity.open_id = identity.open_id
        stored_identity.raw_profile = identity.claims
        stored_identity.last_login_at = now
        await db.flush()
        return user, False

    user = AppUser(display_name="Anchor 用户")
    db.add(user)
    await db.flush()

    db.add(
        AppUserIdentity(
            app_user_id=user.id,
            provider="alipay",
            provider_user_id=identity.provider_user_id,
            open_id=identity.open_id,
            raw_profile=identity.claims,
            last_login_at=now,
        )
    )
    await db.flush()
    return user, True
