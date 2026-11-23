"""支付宝异步通知入口。"""

from __future__ import annotations

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal, get_session
from app.models.billing import BillingOrder
from app.services import billing, membership
from app.services.account_push import push_account
from app.services.alipay_payment import verify_notify
from app.services.alipay_settings import get_alipay_settings
from app.services.membership_notify import notify_membership_activated

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments/alipay", tags=["payments"])


def _ok() -> PlainTextResponse:
    return PlainTextResponse("success")


def _fail(reason: str) -> PlainTextResponse:
    logger.warning("支付宝回调处理失败：%s", reason)
    return PlainTextResponse("failure")


@router.post("/notify")
async def alipay_notify(
    request: Request,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PlainTextResponse:
    form = await request.form()
    params = {str(key): str(value) for key, value in form.items()}
    config = await get_alipay_settings(db)
    if not config.payment_configured:
        return _fail("支付未开启")
    if not verify_notify(config, params):
        return _fail("验签失败")
    if params.get("app_id") != config.app_id:
        return _fail("app_id 不匹配")
    seller_id = params.get("seller_id")
    if config.pid and seller_id and seller_id != config.pid:
        return _fail("seller_id 不匹配")

    out_trade_no = params.get("out_trade_no") or ""
    trade_status = params.get("trade_status") or ""
    if not out_trade_no:
        return _fail("缺少 out_trade_no")

    result = await db.execute(
        select(BillingOrder).where(BillingOrder.out_trade_no == out_trade_no)
    )
    order = result.scalar_one_or_none()
    if order is None:
        return _fail(f"订单不存在 {out_trade_no}")

    if trade_status in ("TRADE_SUCCESS", "TRADE_FINISHED"):
        amount_cents = billing.parse_amount_cents(params.get("total_amount") or "")
        if amount_cents != order.amount_cents:
            return _fail(
                f"金额不一致 order={order.amount_cents} alipay={amount_cents}"
            )
        settled, changed = await billing.settle_order(
            db,
            out_trade_no=out_trade_no,
            trade_no=params.get("trade_no"),
            raw_notify=params,
            paid_at=billing.parse_alipay_time(params.get("gmt_payment")),
        )
        await db.commit()
        if settled is None:
            return _fail("订单入账失败")
        if changed:
            background.add_task(_after_paid, settled.id)
        return _ok()

    if trade_status == "TRADE_CLOSED" and order.status == "pending":
        order.status = "closed"
        await db.commit()
        return _ok()

    return _ok()


async def _after_paid(order_id: UUID) -> None:
    async with SessionLocal() as db:
        order = await db.get(BillingOrder, order_id)
        if order is None:
            return
        try:
            if order.product_kind == "pro_lifetime":
                row = await membership.active_membership(db, order.app_user_id)
                if row is not None:
                    await notify_membership_activated(
                        db,
                        user_id=order.app_user_id,
                        duration_days=order.duration_days or 36500,
                        expires_at=row.expires_at,
                        lifetime=True,
                    )
            await push_account(db, order.app_user_id, reason="payment")
        except Exception:
            logger.exception("支付成功后的通知/推送失败 order=%s", order_id)
