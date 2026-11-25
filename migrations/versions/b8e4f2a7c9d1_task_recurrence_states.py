"""一个重复系列一个主任务，按日保存完成 / 跳过状态

Revision ID: b8e4f2a7c9d1
Revises: f7c2a9d4e6b8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b8e4f2a7c9d1"
down_revision: str | None = "f7c2a9d4e6b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_recurrence_states",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuidv7()"),
        ),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("marked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "status IN ('done', 'skipped')", name="ck_task_recurrence_states_status"
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("task_id", "local_date", name="uq_task_recurrence_states_task_date"),
    )
    op.create_index(
        "ix_task_recurrence_states_task_date",
        "task_recurrence_states",
        ["task_id", "local_date"],
    )
    op.drop_constraint("uq_tasks_series_occurrence", "tasks", type_="unique")
    op.drop_constraint("uq_tasks_series_occurrence_on", "tasks", type_="unique")

    # 当前 Top3 > 最早未完成 > 最新。同一 series 的旧 occurrence 不物理删除，
    # 完成 / 跳过先迁到 canonical Task 的状态表，历史操作时刻保持不变。
    op.execute(
        """
        WITH ranked AS (
            SELECT t.id, t.series_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY t.series_id
                       ORDER BY
                           CASE WHEN t.today_group = 'top3' AND t.top3_on = CURRENT_DATE
                                THEN 0 ELSE 1 END,
                           CASE WHEN t.today_group = 'top3' AND t.top3_on = CURRENT_DATE
                                THEN COALESCE(t.top3_position, 999) ELSE 0 END,
                           CASE WHEN t.completed_at IS NULL AND t.skipped_at IS NULL
                                THEN 0 ELSE 1 END,
                           t.occurrence_on NULLS LAST,
                           t.created_at DESC,
                           t.id
                   ) AS rank
            FROM tasks t
            JOIN task_series s ON s.id = t.series_id
            WHERE t.series_id IS NOT NULL AND t.deleted_at IS NULL
        ), canonical AS (
            SELECT id AS task_id, series_id FROM ranked WHERE rank = 1
        )
        INSERT INTO task_recurrence_states (task_id, local_date, status, marked_at, timezone)
        SELECT c.task_id, t.occurrence_on,
               CASE WHEN t.completed_at IS NOT NULL THEN 'done' ELSE 'skipped' END,
               COALESCE(t.completed_at, t.skipped_at), s.timezone
        FROM tasks t
        JOIN canonical c ON c.series_id = t.series_id
        JOIN task_series s ON s.id = t.series_id
        WHERE t.deleted_at IS NULL
          AND t.occurrence_on IS NOT NULL
          AND (t.completed_at IS NOT NULL OR t.skipped_at IS NOT NULL)
        ON CONFLICT (task_id, local_date) DO UPDATE
        SET status = EXCLUDED.status,
            marked_at = EXCLUDED.marked_at,
            timezone = EXCLUDED.timezone
        """
    )
    op.execute(
        """
        WITH ranked AS (
            SELECT t.id, t.series_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY t.series_id
                       ORDER BY
                           CASE WHEN t.today_group = 'top3' AND t.top3_on = CURRENT_DATE
                                THEN 0 ELSE 1 END,
                           CASE WHEN t.today_group = 'top3' AND t.top3_on = CURRENT_DATE
                                THEN COALESCE(t.top3_position, 999) ELSE 0 END,
                           CASE WHEN t.completed_at IS NULL AND t.skipped_at IS NULL
                                THEN 0 ELSE 1 END,
                           t.occurrence_on NULLS LAST,
                           t.created_at DESC,
                           t.id
                   ) AS rank
            FROM tasks t
            WHERE t.series_id IS NOT NULL AND t.deleted_at IS NULL
        )
        UPDATE tasks t
        SET completed_at = NULL, skipped_at = NULL, remind_at = NULL
        FROM ranked r
        WHERE t.id = r.id AND r.rank = 1
        """
    )
    op.execute(
        """
        WITH ranked AS (
            SELECT t.id, t.series_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY t.series_id
                       ORDER BY
                           CASE WHEN t.today_group = 'top3' AND t.top3_on = CURRENT_DATE
                                THEN 0 ELSE 1 END,
                           CASE WHEN t.today_group = 'top3' AND t.top3_on = CURRENT_DATE
                                THEN COALESCE(t.top3_position, 999) ELSE 0 END,
                           CASE WHEN t.completed_at IS NULL AND t.skipped_at IS NULL
                                THEN 0 ELSE 1 END,
                           t.occurrence_on NULLS LAST,
                           t.created_at DESC,
                           t.id
                   ) AS rank
            FROM tasks t
            WHERE t.series_id IS NOT NULL AND t.deleted_at IS NULL
        )
        UPDATE tasks t
        SET deleted_at = now(), updated_at = now()
        FROM ranked r
        WHERE t.id = r.id AND r.rank > 1
        """
    )


def downgrade() -> None:
    # 状态表仍可通过任务 occurrence 字段追溯；回退不删除任何任务物理行。
    op.drop_index("ix_task_recurrence_states_task_date", table_name="task_recurrence_states")
    op.drop_table("task_recurrence_states")
