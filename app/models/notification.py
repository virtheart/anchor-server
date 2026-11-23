from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

NOTIFICATION_KINDS = (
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
    "announcement",
    "membership",
)


class Notification(Base):
    """App 通知中心的一条持久化记录。

    先落库再推送：WebSocket 只是实时通道，断线期间产生的通知靠 REST 回放补齐。
    `dedupe_key` 保证调度器重复轮询同一任务时不会产生重复记录。
    """

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('task_reminder', 'habit_reminder', 'project_invitation', "
            "'invitation_accepted', 'invitation_declined', 'member_removed', "
            "'task_assigned', 'comment_added', 'morning_brief', 'evening_review', "
            "'announcement', 'membership', 'content_moderation')",
            name="ck_notifications_kind",
        ),
        UniqueConstraint("app_user_id", "dedupe_key", name="uq_notifications_user_dedupe"),
        Index("ix_notifications_user_created", "app_user_id", "created_at"),
        Index("ix_notifications_user_unread", "app_user_id", "read_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    task_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="SET NULL"),
    )
    kind: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'task_reminder'")
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(120), nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
