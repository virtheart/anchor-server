"""app passwords and onboarding profiles

Revision ID: c7d2a4b9e1f0
Revises: fdb0b8a1f637
Create Date: 2026-11-17 09:12:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c7d2a4b9e1f0"
down_revision: str | None = "fdb0b8a1f637"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("app_users", sa.Column("password_hash", sa.Text(), nullable=True))
    op.add_column(
        "app_users",
        sa.Column("password_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "app_user_profiles",
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column("age", sa.SmallInteger(), nullable=False),
        sa.Column("gender", sa.String(length=20), nullable=False),
        sa.Column(
            "focus_areas",
            postgresql.ARRAY(sa.String(length=32)),
            server_default=sa.text("'{}'::varchar[]"),
            nullable=False,
        ),
        sa.Column("work_start", sa.Time(), server_default=sa.text("'09:00:00'"), nullable=False),
        sa.Column("work_end", sa.Time(), server_default=sa.text("'18:00:00'"), nullable=False),
        sa.Column(
            "energy_peak",
            sa.String(length=20),
            server_default=sa.text("'morning'"),
            nullable=False,
        ),
        sa.Column(
            "timezone",
            sa.String(length=64),
            server_default=sa.text("'Asia/Shanghai'"),
            nullable=False,
        ),
        sa.Column(
            "notifications_opt_in",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "onboarding_version",
            sa.SmallInteger(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("onboarding_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("age BETWEEN 14 AND 100", name="ck_app_user_profiles_age"),
        sa.CheckConstraint(
            "gender IN ('male', 'female', 'other', 'undisclosed')",
            name="ck_app_user_profiles_gender",
        ),
        sa.CheckConstraint(
            "energy_peak IN ('morning', 'afternoon', 'evening')",
            name="ck_app_user_profiles_energy_peak",
        ),
        sa.CheckConstraint("work_end > work_start", name="ck_app_user_profiles_work_hours"),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("app_user_id"),
    )


def downgrade() -> None:
    op.drop_table("app_user_profiles")
    op.drop_column("app_users", "password_updated_at")
    op.drop_column("app_users", "password_hash")
