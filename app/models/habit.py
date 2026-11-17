from __future__ import annotations

from datetime import date, datetime, time
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

HABIT_ICONS = (
    "run",
    "walk",
    "bike",
    "swim",
    "dumbbell",
    "stretch",
    "meditate",
    "book",
    "language",
    "journal",
    "music",
    "water",
    "food",
    "coffee",
    "pills",
    "sleep",
    "sun",
    "clean",
    "phone",
    "heart",
)
HABIT_SECTIONS = ("morning", "evening")
HABIT_CADENCES = ("every_day", "weekdays", "three_per_week")
HABIT_UNITS = (
    "none",
    "glasses",
    "pages",
    "mi",
    "minutes",
    "reps",
    "steps",
    "kcal",
    "servings",
)


class Habit(Base):
    """一条习惯。`goal = 0` 是布尔型（完成 / 未完成），其余是计数型。

    名称在创建时按用户当前语言落成文本（模板只是 App 端的预填），
    所以这里不需要保存模板 key。删除走 `deleted_at`：打卡历史保留，
    已删除的习惯不再出现在列表与统计里。
    """

    __tablename__ = "habits"
    __table_args__ = (
        CheckConstraint(
            "icon IN ('run', 'walk', 'bike', 'swim', 'dumbbell', 'stretch', "
            "'meditate', 'book', 'language', 'journal', 'music', 'water', 'food', "
            "'coffee', 'pills', 'sleep', 'sun', 'clean', 'phone', 'heart')",
            name="ck_habits_icon",
        ),
        CheckConstraint("section IN ('morning', 'evening')", name="ck_habits_section"),
        CheckConstraint(
            "cadence IN ('every_day', 'weekdays', 'three_per_week')",
            name="ck_habits_cadence",
        ),
        CheckConstraint(
            "unit IN ('none', 'glasses', 'pages', 'mi', 'minutes', 'reps', "
            "'steps', 'kcal', 'servings')",
            name="ck_habits_unit",
        ),
        CheckConstraint("goal BETWEEN 0 AND 20000", name="ck_habits_goal"),
        Index(
            "ix_habits_user_active",
            "app_user_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_habits_user_section", "app_user_id", "section", "deleted_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    icon: Mapped[str] = mapped_column(String(20), nullable=False)
    section: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'morning'")
    )
    cadence: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'every_day'")
    )
    goal: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    unit: Mapped[str] = mapped_column(String(12), nullable=False, server_default=text("'none'"))
    reminder_time: Mapped[time | None] = mapped_column(Time)
    on_calendar: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class HabitCheckIn(Base):
    """某条习惯在某一天的结果，一天一行。

    `value` 是当天累计进度（打卡弹层每次保存的是总数，不是增量），
    `done` 由服务端按目标算好（布尔型 `value > 0` 即完成）。
    `local_date` 用用户时区的自然日，跨时区不会把深夜打卡算到前一天。
    """

    __tablename__ = "habit_check_ins"
    __table_args__ = (
        CheckConstraint("value >= 0", name="ck_habit_check_ins_value"),
        UniqueConstraint("habit_id", "local_date", name="uq_habit_check_ins_habit_date"),
        Index("ix_habit_check_ins_user_date", "app_user_id", "local_date"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    habit_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("habits.id", ondelete="CASCADE"),
        nullable=False,
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    value: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    done: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    note: Mapped[str] = mapped_column(String(500), nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
