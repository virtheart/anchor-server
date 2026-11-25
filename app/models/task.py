from __future__ import annotations

from datetime import date, datetime, time
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.models.app_user import AppUser

PROJECT_ICONS = ("home", "briefcase", "rocket", "heart", "book", "plane", "gift", "hash")
PROJECT_COLORS = ("red", "orange", "green", "teal", "blue", "indigo", "purple", "pink")
PROJECT_VIEWS = ("list", "board", "timeline")
TASK_TODAY_GROUPS = ("top3", "later")
TASK_REMINDERS = ("none", "at_time", "ten_minutes_before", "one_hour_before")
TASK_REPEAT_KINDS = ("never", "daily", "weekdays", "weekly", "monthly", "custom")
TASK_REPEAT_ENDS = ("never", "on_date", "after_count")


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint(
            "icon IN ('home', 'briefcase', 'rocket', 'heart', 'book', 'plane', 'gift', 'hash')",
            name="ck_projects_icon",
        ),
        CheckConstraint(
            "color IN ('red', 'orange', 'green', 'teal', 'blue', 'indigo', 'purple', 'pink')",
            name="ck_projects_color",
        ),
        CheckConstraint(
            "default_view IN ('list', 'board', 'timeline')",
            name="ck_projects_default_view",
        ),
        Index("ix_projects_user_active", "app_user_id", "deleted_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    icon: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'hash'"))
    color: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'blue'"))
    default_view: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=text("'list'")
    )
    due_on: Mapped[date | None] = mapped_column(Date)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    sections: Mapped[list[ProjectSection]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="ProjectSection.position",
        lazy="selectin",
    )


class ProjectSection(Base):
    __tablename__ = "project_sections"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_project_sections_project_name"),
        Index("ix_project_sections_project_position", "project_id", "position"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    project_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(40), nullable=False)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    project: Mapped[Project] = relationship(back_populates="sections")


class TaskSeries(Base):
    """重复规则模板；每条系列只有一条主 Task，按日状态存于 TaskRecurrenceState。"""

    __tablename__ = "task_series"
    __table_args__ = (
        CheckConstraint(
            "repeat_kind IN ('never', 'daily', 'weekdays', 'weekly', 'monthly', 'custom')",
            name="ck_task_series_repeat_kind",
        ),
        CheckConstraint(
            "repeat_end IN ('never', 'on_date', 'after_count')",
            name="ck_task_series_repeat_end",
        ),
        CheckConstraint(
            "repeat_count IS NULL OR repeat_count BETWEEN 1 AND 999",
            name="ck_task_series_repeat_count",
        ),
        CheckConstraint(
            "priority BETWEEN 1 AND 4",
            name="ck_task_series_priority",
        ),
        CheckConstraint(
            "today_group IN ('top3', 'later')",
            name="ck_task_series_today_group",
        ),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes BETWEEN 5 AND 1440",
            name="ck_task_series_duration_minutes",
        ),
        Index("ix_task_series_user_active", "app_user_id", "deleted_at"),
        Index("ix_task_series_user_project", "app_user_id", "project_id", "deleted_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="SET NULL"),
    )
    section_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("project_sections.id", ondelete="SET NULL"),
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("4"))
    today_group: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'later'")
    )
    scheduled_time: Mapped[time | None] = mapped_column(Time)
    duration_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    reminder: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'at_time'")
    )
    remind_at_place: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    repeat_kind: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=text("'never'")
    )
    repeat_weekdays: Mapped[list[int]] = mapped_column(
        ARRAY(SmallInteger), nullable=False, server_default=text("'{}'::smallint[]")
    )
    repeat_end: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=text("'never'")
    )
    repeat_end_on: Mapped[date | None] = mapped_column(Date)
    repeat_count: Mapped[int | None] = mapped_column(SmallInteger)
    labels: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), nullable=False, server_default=text("'{}'::varchar[]")
    )
    start_on: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("'Asia/Shanghai'")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TaskRecurrenceState(Base):
    """重复任务某个计划日期的完成 / 跳过状态。

    Task 主记录只表示系列本身；这里的 local_date 是完成归属日，marked_at 是实际操作时刻。
    """

    __tablename__ = "task_recurrence_states"
    __table_args__ = (
        CheckConstraint("status IN ('done', 'skipped')", name="ck_task_recurrence_states_status"),
        UniqueConstraint("task_id", "local_date", name="uq_task_recurrence_states_task_date"),
        Index("ix_task_recurrence_states_task_date", "task_id", "local_date"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    task_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    marked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)

    task: Mapped[Task] = relationship(back_populates="recurrence_states")


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint("priority BETWEEN 1 AND 4", name="ck_tasks_priority"),
        CheckConstraint("today_group IN ('top3', 'later')", name="ck_tasks_today_group"),
        CheckConstraint(
            "reminder IN ('none', 'at_time', 'ten_minutes_before', 'one_hour_before')",
            name="ck_tasks_reminder",
        ),
        CheckConstraint(
            "repeat_kind IN ('never', 'daily', 'weekdays', 'weekly', 'monthly', 'custom')",
            name="ck_tasks_repeat_kind",
        ),
        CheckConstraint(
            "repeat_end IN ('never', 'on_date', 'after_count')",
            name="ck_tasks_repeat_end",
        ),
        CheckConstraint(
            "scheduled_time IS NULL OR scheduled_on IS NOT NULL",
            name="ck_tasks_scheduled_time_requires_date",
        ),
        CheckConstraint(
            "end_on IS NULL OR (scheduled_on IS NOT NULL AND end_on >= scheduled_on)",
            name="ck_tasks_end_on_after_start",
        ),
        CheckConstraint(
            "daily_reminder_time IS NULL OR scheduled_on IS NOT NULL",
            name="ck_tasks_daily_reminder_time_requires_date",
        ),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes BETWEEN 5 AND 1440",
            name="ck_tasks_duration_minutes",
        ),
        CheckConstraint(
            "repeat_count IS NULL OR repeat_count BETWEEN 1 AND 999",
            name="ck_tasks_repeat_count",
        ),
        CheckConstraint(
            "series_id IS NULL OR (occurrence_on IS NOT NULL AND occurrence_index IS NOT NULL)",
            name="ck_tasks_series_occurrence_complete",
        ),
        CheckConstraint(
            "occurrence_index IS NULL OR occurrence_index BETWEEN 1 AND 9999",
            name="ck_tasks_occurrence_index",
        ),
        CheckConstraint(
            "top3_position IS NULL OR top3_position BETWEEN 1 AND 3",
            name="ck_tasks_top3_position",
        ),
        UniqueConstraint("app_user_id", "client_request_id", name="uq_tasks_user_client_request"),
        Index(
            "ix_tasks_user_active_schedule",
            "app_user_id",
            "deleted_at",
            "completed_at",
            "scheduled_on",
        ),
        Index("ix_tasks_user_project", "app_user_id", "project_id", "deleted_at"),
        Index(
            "ix_tasks_span_range",
            "app_user_id",
            "scheduled_on",
            "end_on",
            postgresql_where=text("end_on IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "ix_tasks_user_completed_at",
            "app_user_id",
            "completed_at",
            postgresql_where=text("completed_at IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index("ix_tasks_user_triage", "app_user_id", "triaged_at", "deleted_at"),
        Index(
            "ix_tasks_user_top3",
            "app_user_id",
            "top3_on",
            postgresql_where=text("top3_on IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index("ix_tasks_series_occurrence_index", "series_id", "occurrence_index"),
        Index("ix_tasks_section", "section_id"),
        Index(
            "ix_tasks_due_reminders",
            "remind_at",
            postgresql_where=text(
                "remind_at IS NOT NULL AND deleted_at IS NULL "
                "AND completed_at IS NULL AND skipped_at IS NULL"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="SET NULL"),
    )
    section_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("project_sections.id", ondelete="SET NULL"),
    )
    series_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("task_series.id", ondelete="SET NULL"),
    )
    assignee_user_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("4"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    skipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    triaged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    today_group: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'later'")
    )
    top3_on: Mapped[date | None] = mapped_column(Date)
    top3_position: Mapped[int | None] = mapped_column(SmallInteger)
    is_highlighted: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    scheduled_on: Mapped[date | None] = mapped_column(Date)
    end_on: Mapped[date | None] = mapped_column(Date)
    daily_reminder_time: Mapped[time | None] = mapped_column(Time)
    occurrence_on: Mapped[date | None] = mapped_column(Date)
    occurrence_index: Mapped[int | None] = mapped_column(SmallInteger)
    scheduled_time: Mapped[time | None] = mapped_column(Time)
    duration_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    reminder: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'at_time'")
    )
    remind_at_place: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    repeat_kind: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=text("'never'")
    )
    repeat_weekdays: Mapped[list[int]] = mapped_column(
        ARRAY(SmallInteger), nullable=False, server_default=text("'{}'::smallint[]")
    )
    repeat_end: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=text("'never'")
    )
    repeat_end_on: Mapped[date | None] = mapped_column(Date)
    repeat_count: Mapped[int | None] = mapped_column(SmallInteger)
    labels: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), nullable=False, server_default=text("'{}'::varchar[]")
    )
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    client_request_id: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    project: Mapped[Project | None] = relationship(lazy="selectin")
    section: Mapped[ProjectSection | None] = relationship(lazy="selectin")
    series: Mapped[TaskSeries | None] = relationship(lazy="selectin")
    assignee: Mapped[AppUser | None] = relationship(
        lazy="selectin", foreign_keys=[assignee_user_id]
    )
    subtasks: Mapped[list[TaskSubtask]] = relationship(
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskSubtask.position",
        lazy="selectin",
    )
    recurrence_states: Mapped[list[TaskRecurrenceState]] = relationship(
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskRecurrenceState.local_date",
        lazy="selectin",
    )


class TaskSubtask(Base):
    __tablename__ = "task_subtasks"
    __table_args__ = (Index("ix_task_subtasks_task_position", "task_id", "position"),)

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    task_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    done: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    task: Mapped[Task] = relationship(back_populates="subtasks")
