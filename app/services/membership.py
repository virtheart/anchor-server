import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUser
from app.models.membership import AppUserMembership, MembershipRedemption, RedemptionCode
from app.services import ai_credits
from app.services.assistant_settings import get_assistant_settings

PLAN_FREE = "free"
PLAN_PRO = "pro"

PLAN_NAMES = {PLAN_FREE: "Anchor Free", PLAN_PRO: "Anchor Pro"}

_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_CODE_LENGTH = 12


class MembershipError(Exception):
    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


@dataclass(slots=True)
class MembershipState:
    plan: str
    plan_name: str
    active: bool
    lifetime: bool
    expires_at: datetime | None
    daily_limit: int
    pro_daily_limit: int
    ai_credits: int
    free_daily_points: int
    free_points_used: int
    free_points_remaining: int


@dataclass(slots=True)
class RedeemResult:
    state: MembershipState
    redemption: MembershipRedemption


def normalize_code(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", raw.upper())


def generate_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))


async def active_membership(
    db: AsyncSession, user_id: UUID, *, now: datetime | None = None
) -> AppUserMembership | None:
    row = await db.get(AppUserMembership, user_id)
    if row is None:
        return None
    if row.lifetime:
        return row
    if row.expires_at <= (now or datetime.now(UTC)):
        return None
    return row


async def membership_state(
    db: AsyncSession, user_id: UUID, *, now: datetime | None = None
) -> MembershipState:
    membership = await active_membership(db, user_id, now=now)
    plan = PLAN_PRO if membership is not None else PLAN_FREE
    assistant = await get_assistant_settings(db)
    day = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    free_limit = assistant.free_daily_points
    used = await assistant_used_today(user_id, day)
    balance = await ai_credits.wallet_balance(db, user_id)
    return MembershipState(
        plan=plan,
        plan_name=PLAN_NAMES[plan],
        active=membership is not None,
        lifetime=bool(membership.lifetime) if membership is not None else False,
        expires_at=membership.expires_at if membership is not None else None,
        daily_limit=free_limit,
        pro_daily_limit=assistant.pro_daily_limit,
        ai_credits=balance,
        free_daily_points=free_limit,
        free_points_used=min(used, free_limit),
        free_points_remaining=max(0, free_limit - used),
    )


async def assistant_used_today(user_id: UUID, day: date) -> int:
    return await ai_credits.free_daily_used(user_id, day)


async def grant_membership(
    db: AsyncSession,
    user_id: UUID,
    *,
    duration_days: int,
    source: str,
    code_id: UUID | None = None,
    admin_id: UUID | None = None,
    billing_order_id: UUID | None = None,
    lifetime: bool = False,
    now: datetime | None = None,
) -> AppUserMembership:
    """发放/顺延会员；调用方负责提交事务。"""
    if lifetime:
        duration_days = 36500
    elif duration_days < 1 or duration_days > 3650:
        raise MembershipError("会员时长必须在 1-3650 天之间")
    moment = now or datetime.now(UTC)
    # 锁住用户行，串行化同一用户的并发发放，避免会员到期时间互相覆盖。
    locked = await db.execute(
        select(AppUser.id).where(AppUser.id == user_id).with_for_update()
    )
    if locked.scalar_one_or_none() is None:
        raise MembershipError("用户不存在", 404)

    membership = await db.get(AppUserMembership, user_id)
    if membership is not None and membership.lifetime:
        expires_at = membership.expires_at
    elif lifetime:
        expires_at = moment + timedelta(days=36500)
    else:
        base = moment
        if membership is not None and membership.expires_at > moment:
            base = membership.expires_at
        expires_at = base + timedelta(days=duration_days)
    if membership is None:
        membership = AppUserMembership(
            app_user_id=user_id,
            plan=PLAN_PRO,
            source=source,
            lifetime=lifetime,
            expires_at=expires_at,
        )
        db.add(membership)
    else:
        membership.plan = PLAN_PRO
        membership.source = source
        membership.lifetime = membership.lifetime or lifetime
        membership.expires_at = expires_at
    db.add(
        MembershipRedemption(
            code_id=code_id,
            billing_order_id=billing_order_id,
            app_user_id=user_id,
            plan=PLAN_PRO,
            duration_days=duration_days,
            expires_at=expires_at,
            source=source,
            created_by_admin_id=admin_id,
        )
    )
    await db.flush()
    return membership


async def redeem_code(
    db: AsyncSession,
    user_id: UUID,
    raw_code: str,
    *,
    now: datetime | None = None,
) -> RedeemResult:
    code_value = normalize_code(raw_code)
    if not code_value:
        raise MembershipError("请输入兑换码", 422)
    moment = now or datetime.now(UTC)
    result = await db.execute(
        select(RedemptionCode)
        .where(RedemptionCode.code == code_value)
        .with_for_update()
    )
    code = result.scalar_one_or_none()
    if code is None:
        raise MembershipError("兑换码不存在", 404)
    if code.status != "active":
        raise MembershipError("该兑换码已停用")
    if code.expires_at is not None and code.expires_at <= moment:
        raise MembershipError("该兑换码已过期")

    used = await db.execute(
        select(MembershipRedemption.id).where(
            MembershipRedemption.code_id == code.id,
            MembershipRedemption.app_user_id == user_id,
        )
    )
    if used.scalar_one_or_none() is not None:
        raise MembershipError("你已使用过该兑换码", 409)
    if code.used_count >= code.max_uses:
        raise MembershipError("该兑换码已被用完")

    await grant_membership(
        db,
        user_id,
        duration_days=code.duration_days,
        source="redeem",
        code_id=code.id,
        now=moment,
    )
    code.used_count += 1
    await db.commit()
    state = await membership_state(db, user_id, now=moment)
    redemption = (
        await db.execute(
            select(MembershipRedemption)
            .where(
                MembershipRedemption.code_id == code.id,
                MembershipRedemption.app_user_id == user_id,
            )
            .order_by(MembershipRedemption.created_at.desc())
            .limit(1)
        )
    ).scalar_one()
    return RedeemResult(state=state, redemption=redemption)
