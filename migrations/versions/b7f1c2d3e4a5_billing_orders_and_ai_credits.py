"""billing orders, lifetime membership and ai credits

Revision ID: b7f1c2d3e4a5
Revises: a3f1c7d9e2b4
Create Date: 2026-11-19 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7f1c2d3e4a5"
down_revision: str | None = "a3f1c7d9e2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "billing_orders",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("out_trade_no", sa.String(length=64), nullable=False),
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_code", sa.String(length=32), nullable=False),
        sa.Column("product_name", sa.String(length=80), nullable=False),
        sa.Column("product_kind", sa.String(length=20), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("credits", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("alipay_trade_no", sa.String(length=64), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_notify", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'paid', 'closed', 'refunded', 'failed')",
            name="ck_billing_orders_status",
        ),
        sa.CheckConstraint(
            "product_kind IN ('pro_lifetime', 'ai_credits')",
            name="ck_billing_orders_product_kind",
        ),
        sa.CheckConstraint("amount_cents > 0", name="ck_billing_orders_amount"),
        sa.CheckConstraint("credits >= 0", name="ck_billing_orders_credits"),
        sa.ForeignKeyConstraint(
            ["app_user_id"], ["app_users.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("out_trade_no"),
    )
    op.create_index(
        "ix_billing_orders_user_created",
        "billing_orders",
        ["app_user_id", "created_at"],
    )
    op.create_index(
        "ix_billing_orders_status_created",
        "billing_orders",
        ["status", "created_at"],
    )

    op.create_table(
        "ai_credit_wallets",
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("balance", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "total_purchased", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "total_consumed", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("balance >= 0", name="ck_ai_credit_wallets_balance"),
        sa.CheckConstraint(
            "total_purchased >= 0", name="ck_ai_credit_wallets_purchased"
        ),
        sa.CheckConstraint(
            "total_consumed >= 0", name="ck_ai_credit_wallets_consumed"
        ),
        sa.ForeignKeyConstraint(
            ["app_user_id"], ["app_users.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("app_user_id"),
    )

    op.create_table(
        "ai_credit_transactions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("balance_after", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=20), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("delta <> 0", name="ck_ai_credit_transactions_delta"),
        sa.CheckConstraint(
            "balance_after >= 0", name="ck_ai_credit_transactions_balance"
        ),
        sa.CheckConstraint(
            "reason IN ('purchase', 'consume', 'refund', 'grant')",
            name="ck_ai_credit_transactions_reason",
        ),
        sa.ForeignKeyConstraint(
            ["app_user_id"], ["app_users.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["order_id"], ["billing_orders.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ai_credit_transactions_user_created",
        "ai_credit_transactions",
        ["app_user_id", "created_at"],
    )
    op.create_index(
        "ix_ai_credit_transactions_order",
        "ai_credit_transactions",
        ["order_id"],
    )

    op.add_column(
        "app_user_memberships",
        sa.Column(
            "lifetime",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "membership_redemptions",
        sa.Column(
            "billing_order_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
    )
    op.create_foreign_key(
        "fk_membership_redemptions_billing_order",
        "membership_redemptions",
        "billing_orders",
        ["billing_order_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_unique_constraint(
        "uq_membership_redemptions_billing_order",
        "membership_redemptions",
        ["billing_order_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_membership_redemptions_billing_order",
        "membership_redemptions",
        type_="unique",
    )
    op.drop_constraint(
        "fk_membership_redemptions_billing_order",
        "membership_redemptions",
        type_="foreignkey",
    )
    op.drop_column("membership_redemptions", "billing_order_id")
    op.drop_column("app_user_memberships", "lifetime")

    op.drop_index(
        "ix_ai_credit_transactions_order", table_name="ai_credit_transactions"
    )
    op.drop_index(
        "ix_ai_credit_transactions_user_created",
        table_name="ai_credit_transactions",
    )
    op.drop_table("ai_credit_transactions")
    op.drop_table("ai_credit_wallets")
    op.drop_index("ix_billing_orders_status_created", table_name="billing_orders")
    op.drop_index("ix_billing_orders_user_created", table_name="billing_orders")
    op.drop_table("billing_orders")
