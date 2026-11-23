"""task date ranges and daily reminder time

Revision ID: f2a5c8d1b7e3
Revises: e6b7c8d9f0a1
Create Date: 2026-11-23 14:30:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2a5c8d1b7e3"
down_revision: str | None = "e6b7c8d9f0a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("end_on", sa.Date(), nullable=True))
    op.add_column("tasks", sa.Column("daily_reminder_time", sa.Time(), nullable=True))
    op.create_check_constraint(
        "ck_tasks_end_on_after_start",
        "tasks",
        "end_on IS NULL OR (scheduled_on IS NOT NULL AND end_on >= scheduled_on)",
    )
    op.create_check_constraint(
        "ck_tasks_daily_reminder_time_requires_date",
        "tasks",
        "daily_reminder_time IS NULL OR scheduled_on IS NOT NULL",
    )
    op.create_index(
        "ix_tasks_span_range",
        "tasks",
        ["app_user_id", "scheduled_on", "end_on"],
        postgresql_where=sa.text("end_on IS NOT NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_tasks_span_range", table_name="tasks")
    op.drop_constraint("ck_tasks_daily_reminder_time_requires_date", "tasks", type_="check")
    op.drop_constraint("ck_tasks_end_on_after_start", "tasks", type_="check")
    op.drop_column("tasks", "daily_reminder_time")
    op.drop_column("tasks", "end_on")
