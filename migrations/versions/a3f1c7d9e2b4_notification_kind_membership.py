"""notifications.kind 增加 membership：后台开通会员后要在通知中心留痕

Revision ID: a3f1c7d9e2b4
Revises: f1a2b3c4d5e6
Create Date: 2026-11-19 14:20:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "a3f1c7d9e2b4"
down_revision: str | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEGACY_KINDS = (
    "'task_reminder', 'habit_reminder', 'project_invitation', "
    "'invitation_accepted', 'invitation_declined', 'member_removed', "
    "'task_assigned', 'comment_added', 'morning_brief', 'evening_review', "
    "'announcement'"
)
_KINDS = f"{_LEGACY_KINDS}, 'membership'"


def upgrade() -> None:
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint("ck_notifications_kind", "notifications", f"kind IN ({_KINDS})")


def downgrade() -> None:
    # 回退前清掉新类型，否则旧约束校验失败。
    op.execute("DELETE FROM notifications WHERE kind = 'membership'")
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint(
        "ck_notifications_kind", "notifications", f"kind IN ({_LEGACY_KINDS})"
    )
