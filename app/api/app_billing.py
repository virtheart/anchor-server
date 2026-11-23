from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth, get_optional_app_auth
from app.core.db import get_session
from app.core.redis import redis
from app.models.billing import BillingOrder
from app.services import billing
from app.services.billing_products import get_product, list_products

router = APIRouter(prefix="/app/billing", tags=["app-billing"])

_ORDER_ATTEMPTS_PER_MINUTE = 10


class ProductOut(BaseModel):
    code: str
    name: str
    subtitle: str
    kind: str
    amount_cents: int
    price: str
    points: int
    duration_days: int | None
    badge: str | None


class ProductListOut(BaseModel):
    items: list[ProductOut]


class CreateOrderRequest(BaseModel):
    product_code: str = Field(min_length=1, max_length=32)


class OrderOut(BaseModel):
    id: UUID
    out_trade_no: str
    product_code: str
    product_name: str
    product_kind: str
    amount_cents: int
    amount: str
    credits: int
    status: str
    alipay_trade_no: str | None
    paid_at: datetime | None
    expires_at: datetime
    created_at: datetime


class CreateOrderOut(BaseModel):
    order: OrderOut
    order_str: str


class OrderListOut(BaseModel):
    items: list[OrderOut]


def _order_out(order: BillingOrder) -> OrderOut:
    return OrderOut(
        id=order.id,
        out_trade_no=order.out_trade_no,
        product_code=order.product_code,
        product_name=order.product_name,
        product_kind=order.product_kind,
        amount_cents=order.amount_cents,
        amount=f"{order.amount_cents / 100:.2f}",
        credits=order.credits,
        status=order.status,
        alipay_trade_no=order.alipay_trade_no,
        paid_at=order.paid_at,
        expires_at=order.expires_at,
        created_at=order.created_at,
    )


async def _enforce_order_rate(user_id: UUID) -> None:
    key = f"billing:create:{user_id}:{datetime.now(UTC).strftime('%Y%m%d%H%M')}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 120)
    except Exception:
        return
    if count > _ORDER_ATTEMPTS_PER_MINUTE:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="下单过于频繁，请稍后再试",
        )


@router.get("/products", response_model=ProductListOut)
async def products(
    auth: Annotated[AppAuth | None, Depends(get_optional_app_auth)],
) -> ProductListOut:
    # AI 点数包只对内测分组展示；未登录或不满足分组时直接过滤。
    is_beta = auth is not None and auth.user.cohort == "beta"
    items = [
        item
        for item in list_products()
        if is_beta or item.kind != "ai_credits"
    ]
    return ProductListOut(items=[ProductOut(**billing.product_view(item)) for item in items])


@router.post("/orders", response_model=CreateOrderOut)
async def create_order(
    payload: CreateOrderRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CreateOrderOut:
    product = get_product(payload.product_code)
    if product is not None and product.kind == "ai_credits" and auth.user.cohort != "beta":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "ai_unavailable", "message": "AI 点数暂未对当前账号开放"},
        )
    await _enforce_order_rate(auth.user.id)
    try:
        order, order_str = await billing.create_order(
            db, auth.user.id, payload.product_code
        )
    except billing.BillingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return CreateOrderOut(order=_order_out(order), order_str=order_str)


@router.get("/orders", response_model=OrderListOut)
async def list_orders(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OrderListOut:
    orders = await billing.list_user_orders(db, auth.user.id)
    return OrderListOut(items=[_order_out(order) for order in orders])


@router.get("/orders/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OrderOut:
    order = await billing.get_user_order(db, auth.user.id, order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    if order.status == "pending" and order.expires_at <= datetime.now(UTC):
        order.status = "closed"
        await db.commit()
    return _order_out(order)


@router.post("/orders/{order_id}/sync", response_model=OrderOut)
async def sync_order(
    order_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OrderOut:
    order = await billing.get_user_order(db, auth.user.id, order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    try:
        order, _ = await billing.sync_order(db, order)
    except billing.BillingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return _order_out(order)
