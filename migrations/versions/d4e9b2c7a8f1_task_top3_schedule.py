"""top 3 daily membership

Revision ID: d4e9b2c7a8f1
Revises: c3f8a1d6e2b4
Create Date: 2026-11-23 20:10:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e9b2c7a8f1"
down_revision: str | None = "c3f8a1d6e2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("top3_on", sa.Date(), nullable=True))
    op.add_column("tasks", sa.Column("top3_position", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        "ck_tasks_top3_position",
        "tasks",
        "top3_position IS NULL OR top3_position BETWEEN 1 AND 3",
    )
    op.create_index(
        "ix_tasks_user_top3",
        "tasks",
        ["app_user_id", "top3_on"],
        postgresql_where=sa.text("top3_on IS NOT NULL AND deleted_at IS NULL"),
    )
    # 旧数据只有 today_group='top3'，按原计划日期回填成当天成员。
    op.execute(
        "UPDATE tasks SET top3_on = scheduled_on, top3_position = 1 "
        "WHERE today_group = 'top3' AND scheduled_on IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_tasks_user_top3", table_name="tasks")
    op.drop_constraint("ck_tasks_top3_position", "tasks", type_="check")
    op.drop_column("tasks", "top3_position")
    op.drop_column("tasks", "top3_on")
