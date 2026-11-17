"""默认关闭免打扰时段

Revision ID: b3a7d2c9f4e1
Revises: e4c2a9d6b1f7
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3a7d2c9f4e1"
down_revision: str | None = "e4c2a9d6b1f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "app_user_profiles",
        "quiet_hours_enabled",
        server_default=sa.text("false"),
        existing_type=sa.Boolean(),
        existing_nullable=False,
    )
    op.execute("UPDATE app_user_profiles SET quiet_hours_enabled = false")


def downgrade() -> None:
    op.alter_column(
        "app_user_profiles",
        "quiet_hours_enabled",
        server_default=sa.text("true"),
        existing_type=sa.Boolean(),
        existing_nullable=False,
    )
