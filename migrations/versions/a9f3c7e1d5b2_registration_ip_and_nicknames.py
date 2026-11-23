"""registration ip and distinguishable default nicknames

Revision ID: a9f3c7e1d5b2
Revises: f2a5c8d1b7e3
Create Date: 2026-11-23 15:20:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a9f3c7e1d5b2"
down_revision: str | None = "f2a5c8d1b7e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "app_users",
        sa.Column("registration_ip", postgresql.INET(), nullable=True),
    )
    # 历史遗留的通用昵称：只改还没完成引导的账号，不动用户主动填过的值。
    # 随机后缀仅用于后台区分，不影响登录和统计口径。
    op.execute(
        """
        UPDATE app_users
        SET display_name = 'Anchor用户 ' || upper(substr(md5(id::text || random()::text), 1, 8))
        WHERE display_name = 'Anchor 用户'
          AND NOT EXISTS (
              SELECT 1 FROM app_user_profiles p
              WHERE p.app_user_id = app_users.id
                AND p.onboarding_completed_at IS NOT NULL
          )
        """
    )


def downgrade() -> None:
    # 昵称回填不可逆：无法区分历史通用名与用户主动填的同名，保留改名结果。
    op.drop_column("app_users", "registration_ip")
