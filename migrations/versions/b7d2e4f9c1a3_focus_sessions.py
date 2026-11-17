"""focus sessions

Revision ID: b7d2e4f9c1a3
Revises: a3f9c5d8e2b1
Create Date: 2026-11-17 16:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d2e4f9c1a3"
down_revision: str | None = "a3f9c5d8e2b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "focus_sessions",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=True),
        sa.Column("minutes", sa.SmallInteger(), nullable=False),
        sa.Column(
            "completed_at",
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
        sa.CheckConstraint(
            "minutes BETWEEN 1 AND 240",
            name="ck_focus_sessions_minutes",
        ),
        sa.ForeignKeyConstraint(
            ["app_user_id"],
            ["app_users.id"],
            name="fk_focus_sessions_app_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name="fk_focus_sessions_task",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_focus_sessions_user_completed",
        "focus_sessions",
        ["app_user_id", "completed_at"],
    )
    op.create_index("ix_focus_sessions_task", "focus_sessions", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_focus_sessions_task", table_name="focus_sessions")
    op.drop_index("ix_focus_sessions_user_completed", table_name="focus_sessions")
    op.drop_table("focus_sessions")
