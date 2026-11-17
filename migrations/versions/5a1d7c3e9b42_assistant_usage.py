"""assistant usage

Revision ID: 5a1d7c3e9b42
Revises: 4b958163bab4
Create Date: 2026-11-17 14:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5a1d7c3e9b42"
down_revision: str | None = "4b958163bab4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "assistant_usage",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("model", sa.String(length=80), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('plan', 'chat', 'breakdown', 'brain_dump', 'rebalance')",
            name="ck_assistant_usage_kind",
        ),
        sa.CheckConstraint(
            "source IN ('deepseek', 'heuristic')",
            name="ck_assistant_usage_source",
        ),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_assistant_usage_user_created",
        "assistant_usage",
        ["app_user_id", "created_at"],
    )
    op.create_index(
        "ix_assistant_usage_kind_created",
        "assistant_usage",
        ["kind", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_assistant_usage_kind_created", table_name="assistant_usage")
    op.drop_index("ix_assistant_usage_user_created", table_name="assistant_usage")
    op.drop_table("assistant_usage")
