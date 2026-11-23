from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.core.redis import redis
from app.models.membership import MembershipRedemption, RedemptionCode
from app.services import membership as membership_service
from app.services.account_push import push_account
from app.services.membership import MembershipError
from app.services.membership_notify import notify_membership_activated

router = APIRouter(prefix="/app/membership", tags=["app-membership"])

_REDEEM_ATTEMPTS_PER_DAY = 20


class RedemptionOut(BaseModel):
    id: UUID
    code: str | None = None
    plan: str
    duration_days: int
    expires_at: datetime
    source: str
    created_at: datetime


class MembershipOut(BaseModel):
    plan: str
    plan_name: str
    active: bool
    lifetime: bool
    expires_at: datetime | None
    assistant_daily_limit: int
    pro_daily_limit: int
    assistant_used_today: int
    ai_credits: int
    free_daily_points: int
    free_points_used: int
    free_points_remaining: int
    redemptions: list[RedemptionOut]


class RedeemRequest(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class RedeemOut(BaseModel):
    membership: MembershipOut
    granted_days: int
    message: str


async def _enforce_attempt_limit(user_id: UUID) -> None:
    day = datetime.now(UTC).date().isoformat()
    key = f"membership:redeem_attempts:{user_id}:{day}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60 * 60 * 24)
    except Exception:
        return
    if count > _REDEEM_ATTEMPTS_PER_DAY:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="今天的兑换尝试次数过多，请明天再试",
        )


async def _view(db: AsyncSession, user_id: UUID) -> MembershipOut:
    state = await membership_service.membership_state(db, user_id)
    result = await db.execute(
        select(MembershipRedemption, RedemptionCode.code)
        .outerjoin(RedemptionCode, RedemptionCode.id == MembershipRedemption.code_id)
        .where(MembershipRedemption.app_user_id == user_id)
        .order_by(MembershipRedemption.created_at.desc())
        .limit(20)
    )
    redemptions = [
        RedemptionOut(
            id=item.id,
            code=code,
            plan=item.plan,
            duration_days=item.duration_days,
            expires_at=item.expires_at,
            source=item.source,
            created_at=item.created_at,
        )
        for item, code in result.all()
    ]
    return MembershipOut(
        plan=state.plan,
        plan_name=state.plan_name,
        active=state.active,
        lifetime=state.lifetime,
        expires_at=state.expires_at,
        assistant_daily_limit=state.daily_limit,
        pro_daily_limit=state.pro_daily_limit,
        assistant_used_today=state.free_points_used,
        ai_credits=state.ai_credits,
        free_daily_points=state.free_daily_points,
        free_points_used=state.free_points_used,
        free_points_remaining=state.free_points_remaining,
        redemptions=redemptions,
    )


@router.get("", response_model=MembershipOut)
async def get_membership(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> MembershipOut:
    return await _view(db, auth.user.id)


@router.post("/redeem", response_model=RedeemOut)
async def redeem(
    payload: RedeemRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> RedeemOut:
    await _enforce_attempt_limit(auth.user.id)
    try:
        result = await membership_service.redeem_code(
            db, auth.user.id, payload.code
        )
    except MembershipError as error:
        raise HTTPException(status_code=error.status_code, detail=error.detail) from error
    view = await _view(db, auth.user.id)
    # 兑换成功后同步推给该账号的其它在线设备（兑换发起端已经拿到响应体）。
    await push_account(db, auth.user.id, reason="membership_redeem")
    # 站内通知 + 绑定手机号短信 + 绑定邮箱邮件：兑换页关掉后也留得下凭证。
    await notify_membership_activated(
        db,
        user_id=auth.user.id,
        duration_days=result.redemption.duration_days,
        expires_at=result.redemption.expires_at,
    )
    return RedeemOut(
        membership=view,
        granted_days=result.redemption.duration_days,
        message="兑换成功，Pro 会员已到账",
    )
