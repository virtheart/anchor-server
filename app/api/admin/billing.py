from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.app_user import AppUser
from app.models.billing import BillingOrder
from app.services import billing
from app.services.audit import record_audit

router = APIRouter(prefix="/billing", tags=["admin-billing"])

_READERS = require_roles("superadmin", "admin", "support", "analyst")
_WRITERS = ("superadmin", "admin")


class OrderItem(BaseModel):
    id: UUID
    out_trade_no: str
    alipay_trade_no: str | None
    app_user_id: UUID
    user_display_name: str | None
    user_phone: str | None
    user_email: str | None
    product_code: str
    product_name: str
    product_kind: str
    amount_cents: int
    amount: str
    credits: int
    status: str
    paid_at: datetime | None
    expires_at: datetime
    created_at: datetime


class OrderList(BaseModel):
    items: list[OrderItem]
    total: int
    page: int
    page_size: int


class OrderDetail(OrderItem):
    duration_days: int | None
    raw_notify: dict[str, Any] | None


def _item(order: BillingOrder, user: AppUser | None) -> OrderItem:
    return OrderItem(
        id=order.id,
        out_trade_no=order.out_trade_no,
        alipay_trade_no=order.alipay_trade_no,
        app_user_id=order.app_user_id,
        user_display_name=user.display_name if user else None,
        user_phone=user.phone if user else None,
        user_email=user.email if user else None,
        product_code=order.product_code,
        product_name=order.product_name,
        product_kind=order.product_kind,
        amount_cents=order.amount_cents,
        amount=f"{order.amount_cents / 100:.2f}",
        credits=order.credits,
        status=order.status,
        paid_at=order.paid_at,
        expires_at=order.expires_at,
        created_at=order.created_at,
    )


@router.get("/orders", response_model=OrderList)
async def list_orders(
    auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    product_code: str | None = None,
    q: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> OrderList:
    conditions = []
    if status_filter:
        conditions.append(BillingOrder.status == status_filter)
    if product_code:
        conditions.append(BillingOrder.product_code == product_code)
    if q:
        pattern = f"%{q.strip()}%"
        conditions.append(
            or_(
                BillingOrder.out_trade_no.ilike(pattern),
                BillingOrder.alipay_trade_no.ilike(pattern),
                AppUser.display_name.ilike(pattern),
                AppUser.phone.ilike(pattern),
                AppUser.email.ilike(pattern),
            )
        )

    base = (
        select(BillingOrder, AppUser)
        .outerjoin(AppUser, AppUser.id == BillingOrder.app_user_id)
        .where(*conditions)
    )
    count_stmt = (
        select(func.count())
        .select_from(BillingOrder)
        .outerjoin(AppUser, AppUser.id == BillingOrder.app_user_id)
        .where(*conditions)
    )
    total = int((await db.execute(count_stmt)).scalar_one())
    rows = (
        await db.execute(
            base.order_by(BillingOrder.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return OrderList(
        items=[_item(order, user) for order, user in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


async def _get_order(db: AsyncSession, order_id: UUID) -> tuple[BillingOrder, AppUser | None]:
    row = (
        await db.execute(
            select(BillingOrder, AppUser)
            .outerjoin(AppUser, AppUser.id == BillingOrder.app_user_id)
            .where(BillingOrder.id == order_id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    return row[0], row[1]


@router.get("/orders/{order_id}", response_model=OrderDetail)
async def get_order(
    order_id: UUID,
    auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OrderDetail:
    order, user = await _get_order(db, order_id)
    base = _item(order, user).model_dump()
    return OrderDetail(
        **base,
        duration_days=order.duration_days,
        raw_notify=order.raw_notify,
    )


@router.post("/orders/{order_id}/sync", response_model=OrderDetail)
async def sync_order(
    order_id: UUID,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_roles(*_WRITERS))],
    db: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[None, Depends(require_csrf)],
) -> OrderDetail:
    order, _user = await _get_order(db, order_id)
    try:
        order, changed = await billing.sync_order(db, order)
    except billing.BillingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    if changed:
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="billing.sync_order",
            target_type="billing_order",
            target_id=str(order.id),
            after={"out_trade_no": order.out_trade_no, "status": order.status},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()
    order, user = await _get_order(db, order_id)
    base = _item(order, user).model_dump()
    return OrderDetail(
        **base,
        duration_days=order.duration_days,
        raw_notify=order.raw_notify,
    )
