from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

TOP3_ANNOTATION_STATUSES = ("pending", "ready", "failed", "skipped")


class Top3Annotation(Base):
    """某用户某一天的 Top 3 AI 注解。

    理由（reasons）以任务 id 为键，天然带上「这一天的 Top 3 组成」这个上下文；
    同一天只保留一行，既保证幂等（唯一约束），也留下模型、耗时、失败原因，
    方便后面看质量与成本。任务表上不放 ai_reason：同一条任务可能在不同日期
    被反复选入 Top 3，列会被覆盖，历史与按天口径都会丢。
    """

    __tablename__ = "top3_annotations"
    __table_args__ = (
        UniqueConstraint("app_user_id", "day", name="uq_top3_annotations_user_day"),
        CheckConstraint(
            "status IN ('pending', 'ready', 'failed', 'skipped')",
            name="ck_top3_annotations_status",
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
    day: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'pending'")
    )
    # {task_id: "理由"}；只保存校验通过的条目。
    reasons: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # 0–2 条整体体检提示。
    flags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    model: Mapped[str | None] = mapped_column(String(120))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
