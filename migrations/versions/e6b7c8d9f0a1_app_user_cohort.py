"""app user cohort

Revision ID: e6b7c8d9f0a1
Revises: c3d4e5f6a7b8
Create Date: 2026-11-20 10:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e6b7c8d9f0a1"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "app_users",
        sa.Column(
            "cohort",
            sa.String(length=20),
            server_default=sa.text("'standard'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_app_users_cohort",
        "app_users",
        "cohort IN ('standard', 'beta')",
    )
    op.create_index("ix_app_users_cohort", "app_users", ["cohort"])


def downgrade() -> None:
    op.drop_index("ix_app_users_cohort", table_name="app_users")
    op.drop_constraint("ck_app_users_cohort", "app_users", type_="check")
    op.drop_column("app_users", "cohort")
