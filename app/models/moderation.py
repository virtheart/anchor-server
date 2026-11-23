"""昵称 / 头像内容审核。

四张表的关系：

- [ContentReview]  一次提交一张审核单，三阶段（keyword / aliyun / manual）推进，
                   只有 `approved` 时才把新值写回 `app_users`，所以审核期间对外始终是旧值。
- [ModerationCall] 每次阿里云 API 调用一条成本记录（提交与轮询都记，轮询不计费）。
- [ModerationKeyword] / [ModerationAllowlist] 本地规则引擎的词库与白名单。
- [ModerationReminder] 人工单超时提醒的发送记录，唯一约束保证同一级只发一次。
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

REVIEW_TARGETS = ("display_name", "avatar")
REVIEW_STATUSES = ("pending", "approved", "rejected", "cancelled")
REVIEW_STAGES = ("keyword", "aliyun", "manual", "done")
KEYWORD_LEVELS = ("block", "review")
REMINDER_LEVELS = ("reviewer", "admin")
REMINDER_STATUSES = ("sent", "failed", "skipped")


class ContentReview(Base):
    """一条待生效的昵称 / 头像变更。

    `payload` 存待生效的新值，`baseline` 存提交时的旧值快照。两者都用 JSONB：
    昵称是 `{"text": "..."}`，头像是 `{"version": "...", "size": 123, "sha256": "..."}`。
    """

    __tablename__ = "content_reviews"
    __table_args__ = (
        CheckConstraint(
            "target IN ('display_name', 'avatar')",
            name="ck_content_reviews_target",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_content_reviews_status",
        ),
        CheckConstraint(
            "stage IN ('keyword', 'aliyun', 'manual', 'done')",
            name="ck_content_reviews_stage",
        ),
        # 同一用户同一目标最多一条待审单：并发提交时靠这个索引保证只有一条会成功，
        # 业务层捕获唯一冲突后把旧单作废再重试。
        Index(
            "uq_content_reviews_pending",
            "app_user_id",
            "target",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_content_reviews_queue", "status", "stage", "created_at"),
        Index("ix_content_reviews_user", "app_user_id", "created_at"),
        Index("ix_content_reviews_target_created", "target", "created_at"),
        # 超时提醒扫描：只捞 pending + manual 且进入人工已超过阈值的单。
        Index("ix_content_reviews_manual_wait", "status", "stage", "manual_entered_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    target: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'pending'")
    )
    stage: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'keyword'")
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    baseline: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    keyword_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    aliyun_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    manual_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    submit_ip: Mapped[str | None] = mapped_column(INET)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 进入人工队列的时刻。用独立的列而不是 created_at：前面两阶段可能耗几分钟，
    # 从提交开始算会让审核员还没真正接手就被催。
    manual_entered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ModerationReminder(Base):
    """人工单超时提醒的发送记录。

    一条 (审核单, 级别, 收件管理员) 最多一行：worker 重启、消息重投、扫描重复
    都靠这个唯一约束挡住，不会给同一个人反复发同一级提醒。
    """

    __tablename__ = "moderation_reminders"
    __table_args__ = (
        CheckConstraint(
            "level IN ('reviewer', 'admin')", name="ck_moderation_reminders_level"
        ),
        CheckConstraint(
            "status IN ('sent', 'failed', 'skipped')",
            name="ck_moderation_reminders_status",
        ),
        UniqueConstraint(
            "review_id",
            "level",
            "recipient_admin_id",
            name="uq_moderation_reminders_once",
        ),
        Index("ix_moderation_reminders_status", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    review_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("content_reviews.id", ondelete="CASCADE"),
        nullable=False,
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_admin_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("admin_users.id", ondelete="SET NULL"),
    )
    recipient_email: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'sent'")
    )
    waited_minutes: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ModerationCall(Base):
    """阿里云调用成本台账：每次调用一条，轮询也记但 `billed=False`。

    金额用整数微元（1 元 = 1_000_000）避免浮点误差；单价在提交时快照，
    阿里云调价后历史记录不受影响。
    """

    __tablename__ = "moderation_calls"
    __table_args__ = (
        CheckConstraint("code >= 0", name="ck_moderation_calls_code"),
        Index("ix_moderation_calls_user", "app_user_id", "created_at"),
        Index("ix_moderation_calls_time", "created_at"),
        Index("ix_moderation_calls_review", "review_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    review_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("content_reviews.id", ondelete="SET NULL"),
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    target: Mapped[str] = mapped_column(String(20), nullable=False)
    api: Mapped[str] = mapped_column(String(40), nullable=False)
    service_name: Mapped[str] = mapped_column(
        String(60), nullable=False, server_default=text("''")
    )
    request_id: Mapped[str | None] = mapped_column(String(80))
    code: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    billed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    image_count: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("0")
    )
    text_chars: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    price_image_micros: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    price_text_per_1k_micros: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    cost_micros: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    attempt: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ModerationKeyword(Base):
    """本地词库。`gap` 控制插字匹配容忍度：

    - 0：只做精确子串匹配（`色情` 不会命中 `色彩情况`）
    - 2：允许中间插入 2 个字（`巨乳` 能命中 `巨大的乳`）
    """

    __tablename__ = "moderation_keywords"
    __table_args__ = (
        CheckConstraint("level IN ('block', 'review')", name="ck_moderation_keywords_level"),
        CheckConstraint("gap BETWEEN 0 AND 4", name="ck_moderation_keywords_gap"),
        CheckConstraint(
            "source IN ('builtin', 'custom')", name="ck_moderation_keywords_source"
        ),
        UniqueConstraint("normalized", "category", name="uq_moderation_keywords_norm"),
        Index("ix_moderation_keywords_category", "category", "enabled"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    word: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    level: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default=text("'block'")
    )
    gap: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("0")
    )
    source: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default=text("'custom'")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    note: Mapped[str] = mapped_column(
        String(200), nullable=False, server_default=text("''")
    )
    hit_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("admin_users.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ModerationAllowlist(Base):
    """白名单短语：命中敏感词但被这些短语覆盖时放行，用来消解误伤。"""

    __tablename__ = "moderation_allowlist"

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    phrase: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    note: Mapped[str] = mapped_column(
        String(200), nullable=False, server_default=text("''")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
