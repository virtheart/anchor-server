"""任务提醒默认改为到点

Revision ID: c8f4a1d7e2b9
Revises: b3a7d2c9f4e1
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8f4a1d7e2b9"
down_revision: str | None = "b3a7d2c9f4e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("task_series", "tasks"):
        op.alter_column(
            table,
            "reminder",
            server_default=sa.text("'at_time'"),
            existing_type=sa.String(length=24),
            existing_nullable=False,
        )


def downgrade() -> None:
    for table in ("task_series", "tasks"):
        op.alter_column(
            table,
            "reminder",
            server_default=sa.text("'ten_minutes_before'"),
            existing_type=sa.String(length=24),
            existing_nullable=False,
        )
