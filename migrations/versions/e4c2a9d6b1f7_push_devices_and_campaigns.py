"""getui push devices and admin campaigns

Revision ID: e4c2a9d6b1f7
Revises: a1c9e5d7b3f2
Create Date: 2026-11-17 22:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e4c2a9d6b1f7"
down_revision: str | None = "a1c9e5d7b3f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = (
    "task_reminder",
    "habit_reminder",
    "project_invitation",
    "invitation_accepted",
    "invitation_declined",
    "member_removed",
    "task_assigned",
    "comment_added",
    "morning_brief",
    "evening_review",
)


def upgrade() -> None:
    op.create_table(
        "app_device_tokens",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=20), server_default=sa.text("'getui'"), nullable=False),
        sa.Column("client_id", sa.String(length=160), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("device_name", sa.String(length=120), nullable=True),
        sa.Column("push_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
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
        sa.CheckConstraint("platform IN ('android', 'ios')", name="ck_app_device_tokens_platform"),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("client_id", name="uq_app_device_tokens_client_id"),
    )
    op.create_index(
        "ix_app_device_tokens_user",
        "app_device_tokens",
        ["app_user_id", "updated_at"],
    )

    op.create_table(
        "push_campaigns",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("title", sa.String(length=100), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("target", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("user_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("cid_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("sent_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("target IN ('all', 'users')", name="ck_push_campaigns_target"),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'partial', 'failed')",
            name="ck_push_campaigns_status",
        ),
        sa.ForeignKeyConstraint(["admin_user_id"], ["admin_users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_push_campaigns_created", "push_campaigns", ["created_at"])

    kinds = ", ".join(f"'{kind}'" for kind in (*_KINDS, "announcement"))
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint("ck_notifications_kind", "notifications", f"kind IN ({kinds})")


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'announcement'")
    kinds = ", ".join(f"'{kind}'" for kind in _KINDS)
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint("ck_notifications_kind", "notifications", f"kind IN ({kinds})")
    op.drop_index("ix_push_campaigns_created", table_name="push_campaigns")
    op.drop_table("push_campaigns")
    op.drop_index("ix_app_device_tokens_user", table_name="app_device_tokens")
    op.drop_table("app_device_tokens")
