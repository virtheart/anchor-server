"""AI 助手旧模型名更新为 deepseek-flash

Revision ID: f1a2b3c4d5e6
Revises: c8f4a1d7e2b9
Create Date: 2026-11-18
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: str | None = "c8f4a1d7e2b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_MODELS = ("deepseek-chat", "deepseek-reasoner")


def upgrade() -> None:
    old = ", ".join(f"to_jsonb('{model}'::text)" for model in _OLD_MODELS)
    op.execute(
        "UPDATE app_settings "
        "SET value = to_jsonb('deepseek-flash'::text), updated_at = now() "
        f"WHERE \"key\" = 'assistant.deepseek.model' AND value IN ({old})"
    )


def downgrade() -> None:
    # 旧模型已下线，回滚不恢复失效模型名。
    pass
