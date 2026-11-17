"""habits and check-ins

Revision ID: a3f9c5d8e2b1
Revises: 8f04c1d6a2b7
Create Date: 2026-11-17 12:05:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "a3f9c5d8e2b1"
down_revision: str | None = "8f04c1d6a2b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "habits",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("icon", sa.String(length=20), nullable=False),
        sa.Column(
            "section", sa.String(length=8), server_default=sa.text("'morning'"), nullable=False
        ),
        sa.Column(
            "cadence",
            sa.String(length=16),
            server_default=sa.text("'every_day'"),
            nullable=False,
        ),
        sa.Column("goal", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("unit", sa.String(length=12), server_default=sa.text("'none'"), nullable=False),
        sa.Column("reminder_time", sa.Time(), nullable=True),
        sa.Column("on_calendar", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.CheckConstraint(
            "cadence IN ('every_day', 'weekdays', 'three_per_week')",
            name="ck_habits_cadence",
        ),
        sa.CheckConstraint("goal BETWEEN 0 AND 20000", name="ck_habits_goal"),
        sa.CheckConstraint(
            "icon IN ('run', 'walk', 'bike', 'swim', 'dumbbell', 'stretch', "
            "'meditate', 'book', 'language', 'journal', 'music', 'water', 'food', "
            "'coffee', 'pills', 'sleep', 'sun', 'clean', 'phone', 'heart')",
            name="ck_habits_icon",
        ),
        sa.CheckConstraint("section IN ('morning', 'evening')", name="ck_habits_section"),
        sa.CheckConstraint(
            "unit IN ('none', 'glasses', 'pages', 'mi', 'minutes', 'reps', "
            "'steps', 'kcal', 'servings')",
            name="ck_habits_unit",
        ),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_habits_user_active",
        "habits",
        ["app_user_id"],
        unique=False,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "ix_habits_user_section",
        "habits",
        ["app_user_id", "section", "deleted_at"],
        unique=False,
    )
    op.create_table(
        "habit_check_ins",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("habit_id", sa.UUID(), nullable=False),
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("value", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("done", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("note", sa.String(length=500), server_default=sa.text("''"), nullable=False),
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
        sa.CheckConstraint("value >= 0", name="ck_habit_check_ins_value"),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["habit_id"], ["habits.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("habit_id", "local_date", name="uq_habit_check_ins_habit_date"),
    )
    op.create_index(
        "ix_habit_check_ins_user_date",
        "habit_check_ins",
        ["app_user_id", "local_date"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_habit_check_ins_user_date", table_name="habit_check_ins")
    op.drop_table("habit_check_ins")
    op.drop_index("ix_habits_user_section", table_name="habits")
    op.drop_index(
        "ix_habits_user_active",
        table_name="habits",
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.drop_table("habits")
