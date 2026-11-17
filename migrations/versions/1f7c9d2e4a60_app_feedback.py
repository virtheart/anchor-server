"""app feedback

Revision ID: 1f7c9d2e4a60
Revises: 5a1d7c3e9b42
Create Date: 2026-11-17 15:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "1f7c9d2e4a60"
down_revision: str | None = "5a1d7c3e9b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_feedback",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column(
            "category", sa.String(length=20), server_default=sa.text("'other'"), nullable=False
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("contact", sa.String(length=200), nullable=True),
        sa.Column("page", sa.String(length=120), nullable=True),
        sa.Column("app_version", sa.String(length=40), nullable=True),
        sa.Column("platform", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), server_default=sa.text("'open'"), nullable=False),
        sa.Column("admin_note", sa.Text(), nullable=True),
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
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "category IN ('bug', 'idea', 'other')",
            name="ck_app_feedback_category",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'in_progress', 'resolved', 'closed')",
            name="ck_app_feedback_status",
        ),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_app_feedback_status_created",
        "app_feedback",
        ["status", "created_at"],
    )
    op.create_index(
        "ix_app_feedback_user_created",
        "app_feedback",
        ["app_user_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_app_feedback_user_created", table_name="app_feedback")
    op.drop_index("ix_app_feedback_status_created", table_name="app_feedback")
    op.drop_table("app_feedback")
