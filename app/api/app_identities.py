"""互联登录：已登录用户查看 / 绑定 / 解绑第三方账号。

与 `/auth/oauth/*` 的区别：那条链路面向未登录用户，靠一次性 ticket 换 token；
这里用户已经登录，授权拿到的 code 直接挂到当前账号上，不签发新会话。

约束：同一渠道（provider）一个账号只能绑一个。想换绑必须先解绑，
避免「一个 HostBox 账号挂两个微信号」这种没法解释的状态。
"""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserIdentity
from app.services.alipay_oauth import AlipayOAuthError, AlipayOAuthUnavailable
from app.services.alipay_oauth import fetch_identity as fetch_alipay_identity
from app.services.alipay_settings import get_alipay_settings
from app.services.douyin_oauth import DouyinOAuthError, DouyinOAuthUnavailable
from app.services.douyin_oauth import fetch_identity as fetch_douyin_identity
from app.services.douyin_settings import get_douyin_settings
from app.services.oauth_profile import profile_of
from app.services.wechat_oauth import WeChatOAuthError, WeChatOAuthUnavailable
from app.services.wechat_oauth import fetch_identity as fetch_wechat_identity
from app.services.wechat_settings import get_wechat_settings

router = APIRouter(prefix="/app/account/identities", tags=["app-identities"])

# 小米一键登录按手机号识别用户，本质是手机号登录，不参与互联绑定。
PROVIDER_LABELS: dict[str, str] = {
    "wechat": "微信",
    "alipay": "支付宝",
    "douyin": "抖音",
}

_PROVIDER_ORDER = ("wechat", "alipay", "douyin")


class IdentityItem(BaseModel):
    provider: str
    label: str
    nickname: str | None
    avatar_url: str | None
    bound_at: datetime
    last_login_at: datetime | None


class ProviderOption(BaseModel):
    provider: str
    label: str
    # 后台是否配置并启用了该渠道；未配置的渠道 App 侧置灰。
    available: bool


class IdentityListResponse(BaseModel):
    items: list[IdentityItem]
    providers: list[ProviderOption]


class IdentityBindRequest(BaseModel):
    auth_code: str = Field(min_length=8, max_length=4096)


def _check_provider(provider: str) -> str:
    if provider not in PROVIDER_LABELS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="不支持的登录渠道")
    return provider


async def _fetch_identity(db: AsyncSession, provider: str, auth_code: str) -> Any:
    if provider == "alipay":
        alipay_config = await get_alipay_settings(db)
        if not alipay_config.configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="支付宝登录尚未启用或未完成配置",
            )
        try:
            return await fetch_alipay_identity(alipay_config, code=auth_code)
        except AlipayOAuthUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        except AlipayOAuthError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    if provider == "douyin":
        douyin_config = await get_douyin_settings(db)
        if not douyin_config.configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="抖音登录尚未启用或未完成配置",
            )
        try:
            return await fetch_douyin_identity(douyin_config, code=auth_code)
        except DouyinOAuthUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        except DouyinOAuthError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    wechat_config = await get_wechat_settings(db)
    if not wechat_config.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="微信登录尚未启用或未完成配置",
        )
    try:
        return await fetch_wechat_identity(wechat_config, code=auth_code)
    except WeChatOAuthUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except WeChatOAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def _user_identities(db: AsyncSession, user_id: Any) -> list[AppUserIdentity]:
    rows = await db.scalars(
        select(AppUserIdentity).where(AppUserIdentity.app_user_id == user_id)
    )
    order = {provider: index for index, provider in enumerate(_PROVIDER_ORDER)}
    return sorted(rows.all(), key=lambda item: order.get(item.provider, 99))


async def _list_response(db: AsyncSession, user_id: Any) -> IdentityListResponse:
    identities = await _user_identities(db, user_id)
    alipay = await get_alipay_settings(db)
    douyin = await get_douyin_settings(db)
    wechat = await get_wechat_settings(db)
    available = {
        "wechat": wechat.configured,
        "alipay": alipay.configured,
        "douyin": douyin.configured,
    }
    return IdentityListResponse(
        items=[
            IdentityItem(
                provider=item.provider,
                label=PROVIDER_LABELS.get(item.provider, item.provider),
                nickname=item.nickname,
                avatar_url=item.avatar_url,
                bound_at=item.created_at,
                last_login_at=item.last_login_at,
            )
            for item in identities
        ],
        providers=[
            ProviderOption(
                provider=provider,
                label=PROVIDER_LABELS[provider],
                available=available[provider],
            )
            for provider in _PROVIDER_ORDER
        ],
    )


@router.get("", response_model=IdentityListResponse)
async def list_identities(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IdentityListResponse:
    return await _list_response(db, auth.user.id)


@router.post("/{provider}/bind", response_model=IdentityListResponse)
async def bind_identity(
    provider: str,
    payload: IdentityBindRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IdentityListResponse:
    provider = _check_provider(provider)
    label = PROVIDER_LABELS[provider]
    identity = await _fetch_identity(db, provider, payload.auth_code)

    owner = await db.scalar(
        select(AppUserIdentity).where(
            AppUserIdentity.provider == provider,
            AppUserIdentity.provider_user_id == identity.provider_user_id,
        )
    )
    if owner is not None:
        if owner.app_user_id != auth.user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"该{label}账号已绑定其他 HostBox 账号",
            )
        # 重复授权同一个账号：当作已绑定成功，顺便刷新资料。
        await _refresh_claims(owner, identity, db)
        await db.commit()
        return await _list_response(db, auth.user.id)

    current = await db.scalar(
        select(AppUserIdentity).where(
            AppUserIdentity.app_user_id == auth.user.id,
            AppUserIdentity.provider == provider,
        )
    )
    if current is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"当前账号已绑定其他{label}账号，请先解绑",
        )

    nickname, avatar_url = profile_of(provider, identity.claims)
    db.add(
        AppUserIdentity(
            app_user_id=auth.user.id,
            provider=provider,
            provider_user_id=identity.provider_user_id,
            open_id=identity.open_id,
            union_id=identity.user_id if provider == "wechat" else None,
            nickname=nickname,
            avatar_url=avatar_url,
            raw_profile=identity.claims,
        )
    )
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"该{label}账号已绑定其他 HostBox 账号",
        ) from exc

    await db.commit()
    return await _list_response(db, auth.user.id)


async def _refresh_claims(
    stored: AppUserIdentity, identity: Any, db: AsyncSession
) -> None:
    nickname, avatar_url = profile_of(stored.provider, identity.claims)
    if identity.open_id:
        stored.open_id = identity.open_id
    if nickname:
        stored.nickname = nickname
    if avatar_url:
        stored.avatar_url = avatar_url
    stored.raw_profile = identity.claims
    db.add(stored)


@router.delete("/{provider}", response_model=IdentityListResponse)
async def unbind_identity(
    provider: str,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IdentityListResponse:
    provider = _check_provider(provider)
    label = PROVIDER_LABELS[provider]
    stored = await db.scalar(
        select(AppUserIdentity).where(
            AppUserIdentity.app_user_id == auth.user.id,
            AppUserIdentity.provider == provider,
        )
    )
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"尚未绑定{label}"
        )

    remaining = await _user_identities(db, auth.user.id)
    others = [item for item in remaining if item.id != stored.id]
    if not _has_other_login(auth.user, others):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="这是账号唯一的登录方式，请先设置登录密码或绑定手机号、邮箱",
        )

    await db.delete(stored)
    await db.commit()
    return await _list_response(db, auth.user.id)


def _has_other_login(user: AppUser, others: list[AppUserIdentity]) -> bool:
    return bool(user.password_hash or user.phone or user.email or others)
