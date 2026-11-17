from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, SmallInteger, func, text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class FocusSession(Base):
    """一次完成的专注块；只追加，不更新。

    `minutes` 是实际专注分钟（提前停止时按整分钟向下取整），由客户端上报；
    完成时间由服务端落库，日统计统一按用户 IANA 时区换算。
    """

    __tablename__ = "focus_sessions"
    __table_args__ = (
        CheckConstraint("minutes BETWEEN 1 AND 240", name="ck_focus_sessions_minutes"),
        Index("ix_focus_sessions_user_completed", "app_user_id", "completed_at"),
        Index("ix_focus_sessions_task", "task_id"),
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
    minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
