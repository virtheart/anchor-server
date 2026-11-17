from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class AssistantUsage(Base):
    """一次 AI 助手调用的用量记录，只追加不更新。

    `kind` 区分计划 / 对话 / 拆解 / Brain dump / Rebalance；`source` 记录
    实际生效的是模型还是规则降级，方便后台核对 AI 使用率与成本。
    """

    __tablename__ = "assistant_usage"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('plan', 'chat', 'breakdown', 'brain_dump', 'rebalance')",
            name="ck_assistant_usage_kind",
        ),
        CheckConstraint(
            "source IN ('deepseek', 'heuristic')",
            name="ck_assistant_usage_source",
        ),
        Index("ix_assistant_usage_user_created", "app_user_id", "created_at"),
        Index("ix_assistant_usage_kind_created", "kind", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    model: Mapped[str | None] = mapped_column(String(80))
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
