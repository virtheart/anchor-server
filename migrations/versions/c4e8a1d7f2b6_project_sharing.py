"""project sharing members and invitations

Revision ID: c4e8a1d7f2b6
Revises: b7d2e4f9c1a3
Create Date: 2026-11-17 18:05:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e8a1d7f2b6"
down_revision: str | None = "b7d2e4f9c1a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "project_members",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("app_user_id", sa.UUID(), nullable=False),
        sa.Column("role", sa.String(length=10), server_default=sa.text("'editor'"), nullable=False),
        sa.Column("invited_by_id", sa.UUID(), nullable=True),
        sa.Column(
            "joined_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('owner', 'editor', 'viewer')",
            name="ck_project_members_role",
        ),
        sa.ForeignKeyConstraint(
            ["app_user_id"],
            ["app_users.id"],
            name="fk_project_members_app_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by_id"],
            ["app_users.id"],
            name="fk_project_members_invited_by",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="fk_project_members_project",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("project_id", "app_user_id"),
    )
    op.create_index(
        "ix_project_members_user",
        "project_members",
        ["app_user_id", "project_id"],
    )

    op.create_table(
        "project_invitations",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("invited_by_id", sa.UUID(), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("role", sa.String(length=10), nullable=False),
        sa.Column(
            "status",
            sa.String(length=12),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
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
            "role IN ('editor', 'viewer')",
            name="ck_project_invitations_role",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'declined', 'revoked')",
            name="ck_project_invitations_status",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by_id"],
            ["app_users.id"],
            name="fk_project_invitations_invited_by",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="fk_project_invitations_project",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token", name="uq_project_invitations_token"),
    )
    op.create_index(
        "ix_project_invitations_email_status",
        "project_invitations",
        ["email", "status"],
    )
    op.create_index(
        "uq_project_invitations_pending",
        "project_invitations",
        ["project_id", "email"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 既有项目全部补一条 owner 成员，之后列表与权限统一从成员表读取。
    op.execute(
        """
        INSERT INTO project_members (project_id, app_user_id, role, joined_at)
        SELECT id, app_user_id, 'owner', created_at
        FROM projects
        ON CONFLICT DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_index("uq_project_invitations_pending", table_name="project_invitations")
    op.drop_index(
        "ix_project_invitations_email_status",
        table_name="project_invitations",
    )
    op.drop_table("project_invitations")
    op.drop_index("ix_project_members_user", table_name="project_members")
    op.drop_table("project_members")
