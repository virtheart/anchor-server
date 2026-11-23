"""审核结果通知类型

昵称/头像被拒要给用户发站内通知，`notifications.kind` 的 CHECK 是枚举写死的，
需要显式加上 `content_moderation`，否则插入直接被约束拦掉。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3f8a1d6e2b4"
down_revision: str | None = "b7d4e2f9a1c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint(
        "ck_notifications_kind",
        "notifications",
        "kind IN ('task_reminder', 'habit_reminder', 'project_invitation', "
        "'invitation_accepted', 'invitation_declined', 'member_removed', "
        "'task_assigned', 'comment_added', 'morning_brief', 'evening_review', "
        "'announcement', 'membership', 'content_moderation')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'content_moderation'")
    op.drop_constraint("ck_notifications_kind", "notifications", type_="check")
    op.create_check_constraint(
        "ck_notifications_kind",
        "notifications",
        "kind IN ('task_reminder', 'habit_reminder', 'project_invitation', "
        "'invitation_accepted', 'invitation_declined', 'member_removed', "
        "'task_assigned', 'comment_added', 'morning_brief', 'evening_review', "
        "'announcement', 'membership')",
    )
