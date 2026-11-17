"""notification preferences and daily briefs

Revision ID: 8d2e6f4a1c37
Revises: 1f7c9d2e4a60
Create Date: 2026-11-17 16:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8d2e6f4a1c37"
down_revision: str | None = "1f7c9d2e4a60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = (
    "task_reminder",
    "habit_reminder",
    "project_invitation",
    "invitation_accepted",
    "invitation_declined",
    "member_removed",
    "task_assigned",
    "comment_added",
    "morning_brief",
    "evening_review",
)
_PREVIOUS_KINDS = (
    "task_reminder",
    "habit_reminder",
    "project_invitation",
    "invitation_accepted",
    "invitation_declined",
    "member_removed",
    "task_assigned",
    "comment_added",
)


def upgrade() -> None:
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "mentions_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "comments_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "assigned_to_me_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "quiet_hours_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "quiet_hours_start",
            sa.Time(),
            server_default=sa.text("'22:00:00'"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "quiet_hours_end",
            sa.Time(),
            server_default=sa.text("'08:00:00'"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "morning_brief_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "morning_brief_time",
            sa.Time(),
            server_default=sa.text("'07:45:00'"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "evening_review_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "app_user_profiles",
        sa.Column(
            "evening_review_time",
            sa.Time(),
            server_default=sa.text("'18:30:00'"),
            nullable=False,
        ),
    )
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    kinds = ", ".join(f"'{kind}'" for kind in _KINDS)
    op.create_check_constraint("ck_notifications_kind", "notifications", f"kind IN ({kinds})")


def downgrade() -> None:
    op.execute(
        "DELETE FROM notifications WHERE kind IN ('morning_brief', 'evening_review')"
    )
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    previous = ", ".join(f"'{kind}'" for kind in _PREVIOUS_KINDS)
    op.create_check_constraint(
        "ck_notifications_kind", "notifications", f"kind IN ({previous})"
    )
    for column in (
        "evening_review_time",
        "evening_review_enabled",
        "morning_brief_time",
        "morning_brief_enabled",
        "quiet_hours_end",
        "quiet_hours_start",
        "quiet_hours_enabled",
        "assigned_to_me_enabled",
        "comments_enabled",
        "mentions_enabled",
    ):
        op.drop_column("app_user_profiles", column)
