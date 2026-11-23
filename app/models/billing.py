from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

ORDER_STATUSES = ("pending", "paid", "closed", "refunded", "failed")
PRODUCT_KINDS = ("pro_lifetime", "ai_credits")
CREDIT_REASONS = ("purchase", "consume", "refund", "grant")


class BillingOrder(Base):
    """支付宝 App 支付订单。

    金额、商品与赠送点数全部由服务端根据商品目录写入，回调只负责确认支付结果。
    """

    __tablename__ = "billing_orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'paid', 'closed', 'refunded', 'failed')",
            name="ck_billing_orders_status",
        ),
        CheckConstraint(
            "product_kind IN ('pro_lifetime', 'ai_credits')",
            name="ck_billing_orders_product_kind",
        ),
        CheckConstraint("amount_cents > 0", name="ck_billing_orders_amount"),
        CheckConstraint("credits >= 0", name="ck_billing_orders_credits"),
        Index("ix_billing_orders_user_created", "app_user_id", "created_at"),
        Index("ix_billing_orders_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    out_trade_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    product_code: Mapped[str] = mapped_column(String(32), nullable=False)
    product_name: Mapped[str] = mapped_column(String(80), nullable=False)
    product_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    credits: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    duration_days: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'pending'")
    )
    alipay_trade_no: Mapped[str | None] = mapped_column(String(64))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_notify: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AiCreditWallet(Base):
    """用户 AI 点数余额；一个用户一行。"""

    __tablename__ = "ai_credit_wallets"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_ai_credit_wallets_balance"),
        CheckConstraint("total_purchased >= 0", name="ck_ai_credit_wallets_purchased"),
        CheckConstraint("total_consumed >= 0", name="ck_ai_credit_wallets_consumed"),
    )

    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    balance: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    total_purchased: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    total_consumed: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AiCreditTransaction(Base):
    """AI 点数流水；只追加，便于对账与成本分析。"""

    __tablename__ = "ai_credit_transactions"
    __table_args__ = (
        CheckConstraint("delta <> 0", name="ck_ai_credit_transactions_delta"),
        CheckConstraint("balance_after >= 0", name="ck_ai_credit_transactions_balance"),
        CheckConstraint(
            "reason IN ('purchase', 'consume', 'refund', 'grant')",
            name="ck_ai_credit_transactions_reason",
        ),
        Index("ix_ai_credit_transactions_user_created", "app_user_id", "created_at"),
        Index("ix_ai_credit_transactions_order", "order_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str | None] = mapped_column(String(20))
    order_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("billing_orders.id", ondelete="SET NULL")
    )
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
