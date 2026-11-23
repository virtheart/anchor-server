"""付费订单的创建、支付确认与权益发放。"""

from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import BillingOrder
from app.services import ai_credits, alipay_payment, membership
from app.services.alipay_payment import AlipayPaymentError
from app.services.alipay_settings import get_alipay_settings
from app.services.billing_products import BillingProduct, get_product

logger = logging.getLogger(__name__)

ORDER_TIMEOUT_MINUTES = 15


class BillingError(Exception):
    def __init__(self, message: str, *, code: str = "billing_error", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def _new_out_trade_no() -> str:
    stamp = datetime.now(UTC).strftime("%y%m%d%H%M%S")
    return f"HB{stamp}{secrets.token_hex(3).upper()}"


async def _reuse_pending(
    db: AsyncSession, user_id: UUID, product_code: str, now: datetime
) -> BillingOrder | None:
    result = await db.execute(
        select(BillingOrder)
        .where(
            BillingOrder.app_user_id == user_id,
            BillingOrder.product_code == product_code,
            BillingOrder.status == "pending",
            BillingOrder.expires_at > now,
        )
        .order_by(BillingOrder.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def create_order(
    db: AsyncSession, user_id: UUID, product_code: str
) -> tuple[BillingOrder, str]:
    product = get_product(product_code)
    if product is None:
        raise BillingError("商品不存在", code="product_not_found", status_code=404)
    config = await get_alipay_settings(db)
    if not config.payment_configured:
        raise BillingError(
            "支付暂未开放，请稍后再试", code="payment_unavailable", status_code=503
        )

    now = datetime.now(UTC)
    order = await _reuse_pending(db, user_id, product_code, now)
    if order is None:
        for _ in range(5):
            out_trade_no = _new_out_trade_no()
            exists = await db.execute(
                select(BillingOrder.id).where(
                    BillingOrder.out_trade_no == out_trade_no
                )
            )
            if exists.scalar_one_or_none() is None:
                break
        else:
            raise BillingError("订单号生成失败，请重试", status_code=500)

        order = BillingOrder(
            out_trade_no=out_trade_no,
            app_user_id=user_id,
            product_code=product.code,
            product_name=product.name,
            product_kind=product.kind,
            amount_cents=product.amount_cents,
            credits=product.points,
            duration_days=product.duration_days,
            status="pending",
            expires_at=now + timedelta(minutes=ORDER_TIMEOUT_MINUTES),
        )
        db.add(order)
        await db.flush()

    try:
        order_str = alipay_payment.build_app_pay_order(config, order)
    except AlipayPaymentError as exc:
        await db.rollback()
        raise BillingError(exc.message, code=exc.code, status_code=503) from exc
    await db.commit()
    return order, order_str


async def get_user_order(
    db: AsyncSession, user_id: UUID, order_id: UUID
) -> BillingOrder | None:
    result = await db.execute(
        select(BillingOrder).where(
            BillingOrder.id == order_id, BillingOrder.app_user_id == user_id
        )
    )
    return result.scalar_one_or_none()


async def list_user_orders(
    db: AsyncSession, user_id: UUID, *, limit: int = 20
) -> list[BillingOrder]:
    result = await db.execute(
        select(BillingOrder)
        .where(BillingOrder.app_user_id == user_id)
        .order_by(BillingOrder.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars())


def parse_amount_cents(raw: str) -> int | None:
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    cents = value * 100
    if cents != cents.to_integral_value():
        return None
    return int(cents)


async def settle_order(
    db: AsyncSession,
    *,
    out_trade_no: str,
    trade_no: str | None,
    raw_notify: dict[str, Any],
    paid_at: datetime | None = None,
) -> tuple[BillingOrder | None, bool]:
    """把订单标记为已支付并发放权益；幂等，调用方负责提交事务。"""
    result = await db.execute(
        select(BillingOrder)
        .where(BillingOrder.out_trade_no == out_trade_no)
        .with_for_update()
    )
    order = result.scalar_one_or_none()
    if order is None:
        logger.warning("支付宝回调订单不存在: %s", out_trade_no)
        return None, False
    if order.status == "paid":
        return order, False
    if order.status != "pending":
        logger.warning("支付宝回调订单状态异常: %s -> %s", out_trade_no, order.status)
        return order, False

    order.status = "paid"
    order.alipay_trade_no = trade_no
    order.paid_at = paid_at or datetime.now(UTC)
    order.raw_notify = raw_notify

    if order.product_kind == "pro_lifetime":
        await membership.grant_membership(
            db,
            order.app_user_id,
            duration_days=order.duration_days or 36500,
            source="payment",
            billing_order_id=order.id,
            lifetime=True,
        )
        if order.credits > 0:
            await ai_credits.credit_points(
                db,
                order.app_user_id,
                order.credits,
                reason="grant",
                order_id=order.id,
                note="Pro 永久版赠送",
            )
    else:
        if order.credits <= 0:
            logger.error("支付订单没有可发放点数: %s", order.out_trade_no)
            order.status = "failed"
            return order, False
        await ai_credits.credit_points(
            db,
            order.app_user_id,
            order.credits,
            reason="purchase",
            order_id=order.id,
            note=order.product_name,
        )
    await db.flush()
    return order, True


_SYNC_ERROR_HINTS = {
    "network_error": "连接支付宝网关失败，请检查服务器出网策略或稍后重试",
    "http_error": "支付宝网关返回异常状态码，请稍后重试",
    "bad_response": "支付宝返回内容无法解析，请稍后重试",
    "bad_signature": (
        "支付宝响应验签失败：后台「支付宝公钥」应填写接口加签方式里的「支付宝公钥」，"
        "不是应用公钥"
    ),
    "bad_key": "支付宝公钥格式无效，请重新粘贴接口加签方式里的「支付宝公钥」",
    "bad_private_key": "应用私钥格式无效，请重新粘贴开放平台密钥工具生成的应用私钥",
}


async def sync_order(db: AsyncSession, order: BillingOrder) -> tuple[BillingOrder, bool]:
    """主动向支付宝查单，补偿回调丢失。"""
    config = await get_alipay_settings(db)
    if not config.payment_configured:
        raise BillingError("支付暂未开放", code="payment_unavailable", status_code=503)
    try:
        node = await alipay_payment.query_trade(config, order.out_trade_no)
    except AlipayPaymentError as exc:
        if exc.code == "ACQ.TRADE_NOT_EXIST":
            # 用户尚未在支付宝完成支付，支付宝侧还没有这笔交易，订单保持待支付。
            await db.commit()
            return order, False
        message = _SYNC_ERROR_HINTS.get(exc.code, f"支付宝查单失败：{exc.message}")
        raise BillingError(message, code=exc.code, status_code=502) from exc

    trade_status = str(node.get("trade_status") or "")
    if trade_status in ("TRADE_SUCCESS", "TRADE_FINISHED"):
        amount_cents = parse_amount_cents(str(node.get("total_amount") or ""))
        if amount_cents != order.amount_cents:
            logger.error(
                "支付宝查单金额不一致: %s, order=%s, alipay=%s",
                order.out_trade_no,
                order.amount_cents,
                amount_cents,
            )
            raise BillingError("订单金额不一致，请联系客服", code="amount_mismatch")
        paid_at = parse_alipay_time(node.get("send_pay_date"))
        settled, changed = await settle_order(
            db,
            out_trade_no=order.out_trade_no,
            trade_no=str(node.get("trade_no") or ""),
            raw_notify={"source": "trade_query", **node},
            paid_at=paid_at,
        )
        await db.commit()
        return settled or order, changed

    if trade_status == "TRADE_CLOSED" and order.status == "pending":
        order.status = "closed"
        await db.commit()
        return order, False

    await db.commit()
    return order, False


def parse_alipay_time(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def product_view(product: BillingProduct) -> dict[str, Any]:
    return {
        "code": product.code,
        "name": product.name,
        "subtitle": product.subtitle,
        "kind": product.kind,
        "amount_cents": product.amount_cents,
        "price": product.price,
        "points": product.points,
        "duration_days": product.duration_days,
        "badge": product.badge,
    }
