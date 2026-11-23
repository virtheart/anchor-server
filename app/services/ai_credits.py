"""AI 点数钱包与每日免费额度。

计费规则：
- 免费用户每天有固定点数（默认 5 点），先扣免费额度；
- 免费额度用完后扣购买的 AI 点数；
- 模型失败降级为规则结果时退还本次点数；
- 1 个点数对应一次标准调用，不同功能按权重扣点。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import redis
from app.models.billing import AiCreditTransaction, AiCreditWallet

logger = logging.getLogger(__name__)

AI_KIND_COSTS: dict[str, int] = {
    "plan": 2,
    "chat": 1,
    "breakdown": 1,
    "brain_dump": 2,
    "rebalance": 3,
}

_FREE_KEY = "assistant:free:{user_id}:{day}"
_REFUND_FREE_SCRIPT = """
local value = tonumber(redis.call('GET', KEYS[1]) or '0')
value = math.max(0, value - tonumber(ARGV[1]))
redis.call('SET', KEYS[1], value, 'KEEPTTL')
return value
"""


class InsufficientCredits(Exception):
    def __init__(self, balance: int) -> None:
        super().__init__("AI 点数不足")
        self.balance = balance


@dataclass(slots=True)
class QuotaCharge:
    user_id: UUID
    kind: str
    points: int
    source: str
    day: date

    async def refund(self, db: AsyncSession) -> None:
        """模型没有真正产出时退还本次点数。"""
        if self.points <= 0:
            return
        if self.source == "free":
            await _refund_free(self.user_id, self.day, self.points)
            return
        await refund_points(
            db,
            self.user_id,
            self.points,
            kind=self.kind,
            note="模型降级退还",
        )


def kind_cost(kind: str) -> int:
    return AI_KIND_COSTS.get(kind, 1)


def _free_key(user_id: UUID, day: date) -> str:
    return _FREE_KEY.format(user_id=user_id, day=day.isoformat())


async def free_daily_used(user_id: UUID, day: date) -> int:
    try:
        value = await redis.get(_free_key(user_id, day))
    except Exception:
        logger.warning("读取 AI 免费额度失败", exc_info=True)
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def _refund_free(user_id: UUID, day: date, points: int) -> None:
    try:
        await redis.eval(
            _REFUND_FREE_SCRIPT,
            1,
            _free_key(user_id, day),
            points,
        )
    except Exception:
        logger.warning("退还 AI 免费额度失败", exc_info=True)


async def _ensure_wallet(
    db: AsyncSession, user_id: UUID, *, for_update: bool
) -> AiCreditWallet:
    await db.execute(
        pg_insert(AiCreditWallet)
        .values(app_user_id=user_id)
        .on_conflict_do_nothing(index_elements=[AiCreditWallet.app_user_id])
    )
    statement = select(AiCreditWallet).where(AiCreditWallet.app_user_id == user_id)
    if for_update:
        statement = statement.with_for_update()
    wallet = (await db.execute(statement)).scalar_one()
    return wallet


async def wallet_balance(db: AsyncSession, user_id: UUID) -> int:
    result = await db.execute(
        select(AiCreditWallet.balance).where(AiCreditWallet.app_user_id == user_id)
    )
    return int(result.scalar_one_or_none() or 0)


async def credit_points(
    db: AsyncSession,
    user_id: UUID,
    points: int,
    *,
    reason: str = "purchase",
    order_id: UUID | None = None,
    note: str | None = None,
) -> AiCreditWallet:
    if points <= 0:
        raise ValueError("点数必须大于 0")
    wallet = await _ensure_wallet(db, user_id, for_update=True)
    wallet.balance += points
    if reason in ("purchase", "grant"):
        wallet.total_purchased += points
    db.add(
        AiCreditTransaction(
            app_user_id=user_id,
            delta=points,
            balance_after=wallet.balance,
            reason=reason,
            order_id=order_id,
            note=note,
        )
    )
    await db.flush()
    return wallet


async def consume_points(
    db: AsyncSession,
    user_id: UUID,
    points: int,
    *,
    kind: str,
    note: str | None = None,
) -> AiCreditWallet:
    if points <= 0:
        raise ValueError("点数必须大于 0")
    wallet = await _ensure_wallet(db, user_id, for_update=True)
    if wallet.balance < points:
        raise InsufficientCredits(wallet.balance)
    wallet.balance -= points
    wallet.total_consumed += points
    db.add(
        AiCreditTransaction(
            app_user_id=user_id,
            delta=-points,
            balance_after=wallet.balance,
            reason="consume",
            kind=kind,
            note=note,
        )
    )
    await db.flush()
    return wallet


async def refund_points(
    db: AsyncSession,
    user_id: UUID,
    points: int,
    *,
    kind: str | None = None,
    note: str | None = None,
) -> AiCreditWallet:
    if points <= 0:
        raise ValueError("点数必须大于 0")
    wallet = await _ensure_wallet(db, user_id, for_update=True)
    wallet.balance += points
    db.add(
        AiCreditTransaction(
            app_user_id=user_id,
            delta=points,
            balance_after=wallet.balance,
            reason="refund",
            kind=kind,
            note=note,
        )
    )
    await db.flush()
    return wallet


async def consume_quota(
    db: AsyncSession,
    user_id: UUID,
    kind: str,
    day: date,
    *,
    free_limit: int,
) -> QuotaCharge:
    cost = kind_cost(kind)
    if free_limit > 0:
        key = _free_key(user_id, day)
        try:
            used = await redis.incrby(key, cost)
            if used == cost:
                await redis.expire(key, 60 * 60 * 48)
            if used <= free_limit:
                return QuotaCharge(
                    user_id=user_id, kind=kind, points=cost, source="free", day=day
                )
            # 超出免费额度：撤回本次占用的免费点数，改扣付费点数。
            await redis.decrby(key, cost)
        except Exception:
            # Redis 不可用时不让 AI 完全不可用；此时按免费额度放行。
            logger.warning("AI 免费额度计数失败，按免费额度放行", exc_info=True)
            return QuotaCharge(
                user_id=user_id, kind=kind, points=cost, source="free", day=day
            )

    try:
        await consume_points(db, user_id, cost, kind=kind)
    except InsufficientCredits as exc:
        raise InsufficientCredits(exc.balance) from exc
    return QuotaCharge(
        user_id=user_id, kind=kind, points=cost, source="credits", day=day
    )


async def quota_snapshot(
    db: AsyncSession,
    user_id: UUID,
    day: date,
    *,
    free_limit: int,
) -> dict[str, int]:
    used = await free_daily_used(user_id, day)
    remaining = max(0, free_limit - used)
    balance = await wallet_balance(db, user_id)
    return {
        "free_daily_points": free_limit,
        "free_points_used": min(used, free_limit),
        "free_points_remaining": remaining,
        "ai_credits": balance,
    }
