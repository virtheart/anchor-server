"""notification kinds, payload and preference flags

Revision ID: d5b9f3a7c2e1
Revises: c4e8a1d7f2b6
Create Date: 2026-11-17 21:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d5b9f3a7c2e1"
down_revision: str | None = "c4e8a1d7f2b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = (
    "'task_reminder', 'habit_reminder', 'project_invitation', "
    "'invitation_accepted', 'invitation_declined', 'member_removed', 'task_assigned'"
)


def upgrade() -> None:
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "habit_reminders_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "project_activity_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "notifications",
        sa.Column(
            "data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint("ck_notifications_kind", "notifications", f"kind IN ({_KINDS})")


def downgrade() -> None:
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    # 旧约束只接受任务提醒，回退前清掉其他类型，避免约束校验失败。
    op.execute("DELETE FROM notifications WHERE kind <> 'task_reminder'")
    op.create_check_constraint(
        "ck_notifications_kind", "notifications", "kind IN ('task_reminder')"
    )
    op.drop_column("notifications", "data")
    op.drop_column("app_user_profiles", "project_activity_enabled")
    op.drop_column("app_user_profiles", "habit_reminders_enabled")
