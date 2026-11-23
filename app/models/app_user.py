from datetime import datetime, time
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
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
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class AppUser(Base):
    __tablename__ = "app_users"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="ck_app_users_status"),
        CheckConstraint("cohort IN ('standard', 'beta')", name="ck_app_users_cohort"),
        Index("ix_app_users_status_created", "status", "created_at"),
        Index("ix_app_users_cohort", "cohort"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    phone: Mapped[str | None] = mapped_column(String(20), unique=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True)
    display_name: Mapped[str] = mapped_column(
        String(80), nullable=False, server_default=text("'Anchor 用户'")
    )
    avatar_url: Mapped[str | None] = mapped_column(Text)
    # 头像对象版本（32 位 hex）。对象 key 为 {prefix}/avatars/{id}/{avatar_version}。
    # 为空表示仍是版本化之前的老对象 {prefix}/avatars/{id}/avatar，读取时回落。
    # 审核期间这个值不变，通过后才切换，所以旧头像始终可见、可回滚。
    avatar_version: Mapped[str | None] = mapped_column(String(32))
    # 昵称最近一次审核通过并生效的时间；审核期间对外仍是旧名。
    display_name_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'active'"))
    # standard / beta：内测分组才开放 AI 入口与 AI 点数商品。
    cohort: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="standard",
        server_default=text("'standard'"),
    )
    password_hash: Mapped[str | None] = mapped_column(Text)
    password_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 注册请求来源 IP；会话 IP 另见 app_user_sessions.ip，两者不可互相替代。
    registration_ip: Mapped[str | None] = mapped_column(INET)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AppUserSession(Base):
    __tablename__ = "app_user_sessions"
    __table_args__ = (
        Index("ix_app_user_sessions_user_expires", "app_user_id", "expires_at"),
        Index("ix_app_user_sessions_expires", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    refresh_token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    device_name: Mapped[str | None] = mapped_column(String(120))
    ip: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AppUserProfile(Base):
    """首次引导采集到的用户资料，和登录账号 1:1。

    昵称存在 [AppUser.display_name]（唯一来源），这里不重复存。
    `onboarding_completed_at` 是服务端的完成门禁：只有真正提交过引导才会写值，
    Skip 不写，所以下次登录仍会被送回引导流程。
    """

    __tablename__ = "app_user_profiles"
    __table_args__ = (
        CheckConstraint("age BETWEEN 14 AND 100", name="ck_app_user_profiles_age"),
        CheckConstraint(
            "gender IN ('male', 'female', 'other', 'undisclosed')",
            name="ck_app_user_profiles_gender",
        ),
        CheckConstraint(
            "energy_peak IN ('morning', 'afternoon', 'evening')",
            name="ck_app_user_profiles_energy_peak",
        ),
        CheckConstraint("work_end > work_start", name="ck_app_user_profiles_work_hours"),
    )

    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    age: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    gender: Mapped[str] = mapped_column(String(20), nullable=False)
    focus_areas: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), nullable=False, server_default=text("'{}'::varchar[]")
    )
    work_start: Mapped[time] = mapped_column(
        Time, nullable=False, server_default=text("'09:00:00'")
    )
    work_end: Mapped[time] = mapped_column(Time, nullable=False, server_default=text("'18:00:00'"))
    energy_peak: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'morning'")
    )
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("'Asia/Shanghai'")
    )
    notifications_opt_in: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    task_reminders_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("true")
    )
    habit_reminders_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("true")
    )
    project_activity_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("true")
    )
    mentions_enabled: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))
    comments_enabled: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    assigned_to_me_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("true")
    )
    quiet_hours_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("false")
    )
    quiet_hours_start: Mapped[time] = mapped_column(
        Time, nullable=False, server_default=text("'22:00:00'")
    )
    quiet_hours_end: Mapped[time] = mapped_column(
        Time, nullable=False, server_default=text("'08:00:00'")
    )
    morning_brief_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("true")
    )
    morning_brief_time: Mapped[time] = mapped_column(
        Time, nullable=False, server_default=text("'07:45:00'")
    )
    evening_review_enabled: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("false")
    )
    evening_review_time: Mapped[time] = mapped_column(
        Time, nullable=False, server_default=text("'18:30:00'")
    )
    onboarding_version: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("1")
    )
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AppUserIdentity(Base):
    __tablename__ = "app_user_identities"
    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_user_id", name="uq_app_user_identities_provider_user"
        ),
        Index("ix_app_user_identities_app_user", "app_user_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()")
    )
    app_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String(191), nullable=False)
    open_id: Mapped[str | None] = mapped_column(String(255))
    union_id: Mapped[str | None] = mapped_column(String(255))
    nickname: Mapped[str | None] = mapped_column(String(120))
    avatar_url: Mapped[str | None] = mapped_column(Text)
    raw_profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
