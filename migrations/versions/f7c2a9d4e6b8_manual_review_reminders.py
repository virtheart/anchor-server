"""人工审核超时提醒：进入人工时刻与提醒发送记录

Revision ID: f7c2a9d4e6b8
Revises: e7a3c1d5b9f2
Create Date: 2026-11-23 18:30:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f7c2a9d4e6b8"
down_revision: str | None = "e7a3c1d5b9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "content_reviews",
        sa.Column("manual_entered_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 存量仍停在人工阶段的单：用 updated_at 兜底（stage 改成 manual 时会写它），
    # 否则部署后这些老单永远不会被扫到提醒。
    op.execute(
        """
        UPDATE content_reviews
        SET manual_entered_at = updated_at
        WHERE status = 'pending' AND stage = 'manual' AND manual_entered_at IS NULL
        """
    )
    op.create_index(
        "ix_content_reviews_manual_wait",
        "content_reviews",
        ["status", "stage", "manual_entered_at"],
        unique=False,
    )

    op.create_table(
        "moderation_reminders",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuidv7()"),
        ),
        sa.Column(
            "review_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("content_reviews.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column(
            "recipient_admin_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("recipient_email", sa.String(length=320), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'sent'"),
        ),
        sa.Column("waited_minutes", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(length=300), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "level IN ('reviewer', 'admin')", name="ck_moderation_reminders_level"
        ),
        sa.CheckConstraint(
            "status IN ('sent', 'failed', 'skipped')",
            name="ck_moderation_reminders_status",
        ),
        sa.UniqueConstraint(
            "review_id",
            "level",
            "recipient_admin_id",
            name="uq_moderation_reminders_once",
        ),
    )
    op.create_index(
        "ix_moderation_reminders_status",
        "moderation_reminders",
        ["status", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_moderation_reminders_status", table_name="moderation_reminders")
    op.drop_table("moderation_reminders")
    op.drop_index("ix_content_reviews_manual_wait", table_name="content_reviews")
    op.drop_column("content_reviews", "manual_entered_at")
