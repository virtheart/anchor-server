"""content moderation tables and avatar versioning

Revision ID: b7d4e2f9a1c3
Revises: a9f3c7e1d5b2
Create Date: 2026-11-23 16:20:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7d4e2f9a1c3"
down_revision: str | None = "a9f3c7e1d5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 头像版本化：老用户 avatar_version 为空，读取时回落到旧的固定 key。
    op.add_column("app_users", sa.Column("avatar_version", sa.String(length=32)))
    op.add_column(
        "app_users",
        sa.Column("display_name_updated_at", sa.DateTime(timezone=True)),
    )

    op.create_table(
        "content_reviews",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target", sa.String(length=20), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "stage",
            sa.String(length=20),
            server_default=sa.text("'keyword'"),
            nullable=False,
        ),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("baseline", postgresql.JSONB(astext_type=sa.Text())),
        sa.Column("keyword_result", postgresql.JSONB(astext_type=sa.Text())),
        sa.Column("aliyun_result", postgresql.JSONB(astext_type=sa.Text())),
        sa.Column("manual_result", postgresql.JSONB(astext_type=sa.Text())),
        sa.Column("submit_ip", postgresql.INET()),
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
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "target IN ('display_name', 'avatar')",
            name="ck_content_reviews_target",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_content_reviews_status",
        ),
        sa.CheckConstraint(
            "stage IN ('keyword', 'aliyun', 'manual', 'done')",
            name="ck_content_reviews_stage",
        ),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_content_reviews_pending",
        "content_reviews",
        ["app_user_id", "target"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_content_reviews_queue",
        "content_reviews",
        ["status", "stage", "created_at"],
    )
    op.create_index(
        "ix_content_reviews_user",
        "content_reviews",
        ["app_user_id", "created_at"],
    )
    op.create_index(
        "ix_content_reviews_target_created",
        "content_reviews",
        ["target", "created_at"],
    )

    op.create_table(
        "moderation_calls",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("review_id", postgresql.UUID(as_uuid=True)),
        sa.Column("app_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target", sa.String(length=20), nullable=False),
        sa.Column("api", sa.String(length=40), nullable=False),
        sa.Column(
            "service_name",
            sa.String(length=60),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(length=80)),
        sa.Column("code", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("billed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("image_count", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("text_chars", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("price_image_micros", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "price_text_per_1k_micros",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("cost_micros", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("prompt_tokens", sa.Integer()),
        sa.Column("completion_tokens", sa.Integer()),
        sa.Column("latency_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("attempt", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("code >= 0", name="ck_moderation_calls_code"),
        sa.ForeignKeyConstraint(["review_id"], ["content_reviews.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_moderation_calls_user",
        "moderation_calls",
        ["app_user_id", "created_at"],
    )
    op.create_index("ix_moderation_calls_time", "moderation_calls", ["created_at"])
    op.create_index("ix_moderation_calls_review", "moderation_calls", ["review_id"])

    op.create_table(
        "moderation_keywords",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("word", sa.String(length=64), nullable=False),
        sa.Column("normalized", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("level", sa.String(length=10), server_default=sa.text("'block'"), nullable=False),
        sa.Column("gap", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "source",
            sa.String(length=10),
            server_default=sa.text("'custom'"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("note", sa.String(length=200), server_default=sa.text("''"), nullable=False),
        sa.Column("hit_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_hit_at", sa.DateTime(timezone=True)),
        sa.Column("created_by", postgresql.UUID(as_uuid=True)),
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
        sa.CheckConstraint("level IN ('block', 'review')", name="ck_moderation_keywords_level"),
        sa.CheckConstraint("gap BETWEEN 0 AND 4", name="ck_moderation_keywords_gap"),
        sa.CheckConstraint(
            "source IN ('builtin', 'custom')",
            name="ck_moderation_keywords_source",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["admin_users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("normalized", "category", name="uq_moderation_keywords_norm"),
    )
    op.create_index(
        "ix_moderation_keywords_category",
        "moderation_keywords",
        ["category", "enabled"],
    )

    op.create_table(
        "moderation_allowlist",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("uuidv7()"),
            nullable=False,
        ),
        sa.Column("phrase", sa.String(length=64), nullable=False),
        sa.Column("normalized", sa.String(length=64), nullable=False),
        sa.Column("note", sa.String(length=200), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("normalized"),
    )

    # 新增审核员角色：只能看队列、做决定、看成本，不能改配置与词库。
    op.drop_constraint("ck_admin_users_role", "admin_users", type_="check")
    op.create_check_constraint(
        "ck_admin_users_role",
        "admin_users",
        "role IN ('superadmin', 'admin', 'support', 'analyst', 'moderator')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_admin_users_role", "admin_users", type_="check")
    op.create_check_constraint(
        "ck_admin_users_role",
        "admin_users",
        "role IN ('superadmin', 'admin', 'support', 'analyst')",
    )

    op.drop_table("moderation_allowlist")
    op.drop_index("ix_moderation_keywords_category", table_name="moderation_keywords")
    op.drop_table("moderation_keywords")
    op.drop_index("ix_moderation_calls_review", table_name="moderation_calls")
    op.drop_index("ix_moderation_calls_time", table_name="moderation_calls")
    op.drop_index("ix_moderation_calls_user", table_name="moderation_calls")
    op.drop_table("moderation_calls")
    op.drop_index("ix_content_reviews_target_created", table_name="content_reviews")
    op.drop_index("ix_content_reviews_user", table_name="content_reviews")
    op.drop_index("ix_content_reviews_queue", table_name="content_reviews")
    op.drop_index("uq_content_reviews_pending", table_name="content_reviews")
    op.drop_table("content_reviews")

    op.drop_column("app_users", "display_name_updated_at")
    op.drop_column("app_users", "avatar_version")
