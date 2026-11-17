"""task completion index for insights

Revision ID: 8f04c1d6a2b7
Revises: b939e316c779
Create Date: 2026-11-17 09:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "8f04c1d6a2b7"
down_revision: str | None = "b939e316c779"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_tasks_user_completed_at",
        "tasks",
        ["app_user_id", "completed_at"],
        unique=False,
        postgresql_where=sa.text("completed_at IS NOT NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_tasks_user_completed_at",
        table_name="tasks",
        postgresql_where=sa.text("completed_at IS NOT NULL AND deleted_at IS NULL"),
    )
