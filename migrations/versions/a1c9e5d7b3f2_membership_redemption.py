"""membership and redemption codes

Revision ID: a1c9e5d7b3f2
Revises: 8d2e6f4a1c37
Create Date: 2026-11-17 18:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a1c9e5d7b3f2"
down_revision: str | None = "8d2e6f4a1c37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_user_memberships",
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("plan", sa.String(length=20), server_default=sa.text("'pro'"), nullable=False),
        sa.Column(
            "source", sa.String(length=20), server_default=sa.text("'redeem'"), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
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
        sa.CheckConstraint("plan IN ('pro')", name="ck_app_user_memberships_plan"),
        sa.CheckConstraint(
            "source IN ('redeem', 'manual', 'payment')",
            name="ck_app_user_memberships_source",
        ),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("app_user_id"),
    )
    op.create_index(
        "ix_app_user_memberships_expires", "app_user_memberships", ["expires_at"]
    )

    op.create_table(
        "redemption_codes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("plan", sa.String(length=20), server_default=sa.text("'pro'"), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("max_uses", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("used_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "status", sa.String(length=20), server_default=sa.text("'active'"), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("created_by_admin_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("plan IN ('pro')", name="ck_redemption_codes_plan"),
        sa.CheckConstraint(
            "duration_days BETWEEN 1 AND 3650", name="ck_redemption_codes_duration"
        ),
        sa.CheckConstraint("max_uses BETWEEN 1 AND 100000", name="ck_redemption_codes_max_uses"),
        sa.CheckConstraint(
            "used_count >= 0 AND used_count <= max_uses",
            name="ck_redemption_codes_used_count",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')", name="ck_redemption_codes_status"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_admin_id"], ["admin_users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
    )
    op.create_index(
        "ix_redemption_codes_status_created", "redemption_codes", ["status", "created_at"]
    )

    op.create_table(
        "membership_redemptions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("code_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("plan", sa.String(length=20), server_default=sa.text("'pro'"), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "source", sa.String(length=20), server_default=sa.text("'redeem'"), nullable=False
        ),
        sa.Column("created_by_admin_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("plan IN ('pro')", name="ck_membership_redemptions_plan"),
        sa.CheckConstraint(
            "source IN ('redeem', 'manual', 'payment')",
            name="ck_membership_redemptions_source",
        ),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["code_id"], ["redemption_codes.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["created_by_admin_id"], ["admin_users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_id", "app_user_id", name="uq_membership_redemptions_code_user"),
    )
    op.create_index(
        "ix_membership_redemptions_user_created",
        "membership_redemptions",
        ["app_user_id", "created_at"],
    )
    op.create_index("ix_membership_redemptions_code", "membership_redemptions", ["code_id"])


def downgrade() -> None:
    op.drop_index("ix_membership_redemptions_code", table_name="membership_redemptions")
    op.drop_index(
        "ix_membership_redemptions_user_created", table_name="membership_redemptions"
    )
    op.drop_table("membership_redemptions")
    op.drop_index("ix_redemption_codes_status_created", table_name="redemption_codes")
    op.drop_table("redemption_codes")
    op.drop_index("ix_app_user_memberships_expires", table_name="app_user_memberships")
    op.drop_table("app_user_memberships")
