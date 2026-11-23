from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class AppUserMembership(Base):
    """用户当前会员状态；没有记录或已过期即为免费方案。"""

    __tablename__ = "app_user_memberships"
    __table_args__ = (
        CheckConstraint("plan IN ('pro')", name="ck_app_user_memberships_plan"),
        CheckConstraint(
            "source IN ('redeem', 'manual', 'payment')",
            name="ck_app_user_memberships_source",
        ),
        Index("ix_app_user_memberships_expires", "expires_at"),
    )

    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    plan: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'pro'"))
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'redeem'")
    )
    lifetime: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RedemptionCode(Base):
    __tablename__ = "redemption_codes"
    __table_args__ = (
        CheckConstraint("plan IN ('pro')", name="ck_redemption_codes_plan"),
        CheckConstraint(
            "duration_days BETWEEN 1 AND 3650", name="ck_redemption_codes_duration"
        ),
        CheckConstraint(
            "max_uses BETWEEN 1 AND 100000", name="ck_redemption_codes_max_uses"
        ),
        CheckConstraint(
            "used_count >= 0 AND used_count <= max_uses",
            name="ck_redemption_codes_used_count",
        ),
        CheckConstraint(
            "status IN ('active', 'disabled')", name="ck_redemption_codes_status"
        ),
        Index("ix_redemption_codes_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    plan: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'pro'"))
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'active'")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(200))
    created_by_admin_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MembershipRedemption(Base):
    """兑换/发放流水；code_id 为空表示后台人工发放。"""

    __tablename__ = "membership_redemptions"
    __table_args__ = (
        UniqueConstraint("code_id", "app_user_id", name="uq_membership_redemptions_code_user"),
        UniqueConstraint("billing_order_id", name="uq_membership_redemptions_billing_order"),
        CheckConstraint("plan IN ('pro')", name="ck_membership_redemptions_plan"),
        CheckConstraint(
            "source IN ('redeem', 'manual', 'payment')",
            name="ck_membership_redemptions_source",
        ),
        Index("ix_membership_redemptions_user_created", "app_user_id", "created_at"),
        Index("ix_membership_redemptions_code", "code_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    code_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("redemption_codes.id", ondelete="SET NULL")
    )
    billing_order_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("billing_orders.id", ondelete="SET NULL")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    plan: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'pro'"))
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'redeem'")
    )
    created_by_admin_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
