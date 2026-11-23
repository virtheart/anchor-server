"""审核配置：全部存在 `app_settings`（group = moderation），后台可改，无需重启。

设计取向与 `storage_settings` 一致：库里没有的行回落到代码默认值，
这样新加配置项不需要写迁移。密钥类字段单独走 `secret_ciphertext` 加密列。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

MODERATION_GROUP = "moderation"
_MODERATION_KEY_PREFIX = "moderation."

FIELDS: dict[str, str] = {
    "enabled": "enabled",
    "keyword_enabled": "keyword_enabled",
    "aliyun_enabled": "aliyun_enabled",
    "manual_enabled": "manual_enabled",
    "aliyun_endpoint": "aliyun_endpoint",
    "aliyun_region": "aliyun_region",
    "aliyun_access_key_id": "aliyun_access_key_id",
    "aliyun_service": "aliyun_service",
    "aliyun_timeout_seconds": "aliyun_timeout_seconds",
    "aliyun_result_delay_seconds": "aliyun_result_delay_seconds",
    "aliyun_max_polls": "aliyun_max_polls",
    "aliyun_block_levels": "aliyun_block_levels",
    "aliyun_review_levels": "aliyun_review_levels",
    "price_image_micros": "price_image_micros",
    "price_text_per_1k_micros": "price_text_per_1k_micros",
    "avatar_monthly_limit": "avatar_monthly_limit",
    "display_name_monthly_limit": "display_name_monthly_limit",
    "count_rejected_in_quota": "count_rejected_in_quota",
    "monthly_budget_micros": "monthly_budget_micros",
    "budget_pass_ratio": "budget_pass_ratio",
    "budget_exceed_action": "budget_exceed_action",
    "keyword_block_action": "keyword_block_action",
    "manual_reminder_enabled": "manual_reminder_enabled",
    "manual_reminder_reviewer_minutes": "manual_reminder_reviewer_minutes",
    "manual_reminder_escalation_minutes": "manual_reminder_escalation_minutes",
}
SECRET_KEY = "aliyun_access_key_secret"

BudgetAction = Literal["alert", "degrade_manual", "reject"]
KeywordBlockAction = Literal["reject", "aliyun"]


class ModerationSettings(BaseModel):
    """运行期配置。字段默认值就是“安全的初始状态”。"""

    model_config = ConfigDict(extra="forbid")

    # 总开关与三阶段开关。关掉总开关 = 昵称头像直接生效，等同改造前行为。
    enabled: bool = True
    keyword_enabled: bool = True
    aliyun_enabled: bool = True
    manual_enabled: bool = True

    # 阿里云内容安全（Green 2022-03-02，多模态异步）
    aliyun_endpoint: str = "green-cip.cn-shanghai.aliyuncs.com"
    aliyun_region: str = "cn-shanghai"
    aliyun_access_key_id: str = ""
    aliyun_access_key_secret: SecretStr | None = None
    aliyun_service: str = "profile_text_image_detection"
    aliyun_timeout_seconds: int = Field(default=15, ge=3, le=60)
    # 官方要求「提交后等 30 秒再查」，早查会拿到空结果而不是报错。
    aliyun_result_delay_seconds: int = Field(default=30, ge=5, le=300)
    aliyun_max_polls: int = Field(default=8, ge=1, le=40)
    aliyun_block_levels: list[str] = Field(default_factory=lambda: ["high"])
    aliyun_review_levels: list[str] = Field(default_factory=lambda: ["medium"])

    # 计费：按图片张数 + 文本千字数，与返回的 token 无关
    price_image_micros: int = Field(default=4500, ge=0)
    price_text_per_1k_micros: int = Field(default=2000, ge=0)

    # 月度限额（UTC+8 自然月）。0 = 不限。
    avatar_monthly_limit: int = Field(default=3, ge=0, le=1000)
    display_name_monthly_limit: int = Field(default=0, ge=0, le=1000)
    count_rejected_in_quota: bool = True

    # 预算保护
    monthly_budget_micros: int = Field(default=0, ge=0)
    budget_pass_ratio: int = Field(default=80, ge=1, le=100)
    budget_exceed_action: BudgetAction = "degrade_manual"

    # 本地规则命中「block」级时的处置：直接拒绝（不花钱）或仍交阿里云判定
    keyword_block_action: KeywordBlockAction = "reject"

    # 人工单超时提醒。计时从 manual_entered_at 起算，投递走 RabbitMQ。
    manual_reminder_enabled: bool = True
    manual_reminder_reviewer_minutes: int = Field(default=15, ge=1, le=1440)
    manual_reminder_escalation_minutes: int = Field(default=30, ge=5, le=2880)

    @property
    def secret_value(self) -> str:
        return (
            self.aliyun_access_key_secret.get_secret_value()
            if self.aliyun_access_key_secret is not None
            else ""
        )

    @property
    def aliyun_configured(self) -> bool:
        return bool(
            self.aliyun_enabled
            and self.aliyun_endpoint
            and self.aliyun_access_key_id
            and self.secret_value
        )

    @property
    def effective_stages(self) -> tuple[bool, bool, bool]:
        """三个开关在总开关关闭时全部视为关闭。"""
        if not self.enabled:
            return False, False, False
        return self.keyword_enabled, self.aliyun_enabled, self.manual_enabled


class ModerationSettingsUpdate(BaseModel):
    """后台提交的完整配置。除密钥外全量覆盖，避免“漏传就丢”的歧义。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    keyword_enabled: bool = True
    aliyun_enabled: bool = True
    manual_enabled: bool = True
    aliyun_endpoint: str = Field(
        default="green-cip.cn-shanghai.aliyuncs.com", min_length=1, max_length=255
    )
    aliyun_region: str = Field(default="cn-shanghai", min_length=1, max_length=64)
    aliyun_access_key_id: str = Field(default="", max_length=128)
    aliyun_access_key_secret: str | None = Field(default=None, max_length=512)
    aliyun_service: str = Field(default="profile_text_image_detection", min_length=1, max_length=80)
    aliyun_timeout_seconds: int = Field(default=15, ge=3, le=60)
    aliyun_result_delay_seconds: int = Field(default=30, ge=5, le=300)
    aliyun_max_polls: int = Field(default=8, ge=1, le=40)
    aliyun_block_levels: list[str] = Field(default_factory=lambda: ["high"], max_length=4)
    aliyun_review_levels: list[str] = Field(default_factory=lambda: ["medium"], max_length=4)
    price_image_micros: int = Field(default=4500, ge=0)
    price_text_per_1k_micros: int = Field(default=2000, ge=0)
    avatar_monthly_limit: int = Field(default=3, ge=0, le=1000)
    display_name_monthly_limit: int = Field(default=0, ge=0, le=1000)
    count_rejected_in_quota: bool = True
    monthly_budget_micros: int = Field(default=0, ge=0)
    budget_pass_ratio: int = Field(default=80, ge=1, le=100)
    budget_exceed_action: BudgetAction = "degrade_manual"
    keyword_block_action: KeywordBlockAction = "reject"
    manual_reminder_enabled: bool = True
    manual_reminder_reviewer_minutes: int = Field(default=15, ge=1, le=1440)
    manual_reminder_escalation_minutes: int = Field(default=30, ge=5, le=2880)

    @field_validator("aliyun_endpoint")
    @classmethod
    def strip_endpoint(cls, value: str) -> str:
        text = value.strip().removeprefix("https://").removeprefix("http://").strip("/")
        if not text:
            raise ValueError("接口地址不能为空")
        return text

    @field_validator("aliyun_block_levels", "aliyun_review_levels")
    @classmethod
    def normalize_levels(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip().lower() for item in value if item.strip()]
        for level in cleaned:
            if level not in ("high", "medium", "low", "none"):
                raise ValueError("风险等级只能是 high / medium / low / none")
        return cleaned

    @field_validator("aliyun_access_key_secret")
    @classmethod
    def normalize_secret(cls, value: str | None) -> str | None:
        return value if value else None

    @model_validator(mode="after")
    def check_reminder_order(self) -> ModerationSettingsUpdate:
        if self.manual_reminder_escalation_minutes <= self.manual_reminder_reviewer_minutes:
            raise ValueError("升级提醒的分钟数必须大于首次提醒")
        return self


class ModerationSettingsView(BaseModel):
    """后台读接口：不含密钥明文，只给「是否已设置」。"""

    enabled: bool
    keyword_enabled: bool
    aliyun_enabled: bool
    manual_enabled: bool
    aliyun_endpoint: str
    aliyun_region: str
    aliyun_access_key_id: str
    aliyun_service: str
    aliyun_timeout_seconds: int
    aliyun_result_delay_seconds: int
    aliyun_max_polls: int
    aliyun_block_levels: list[str]
    aliyun_review_levels: list[str]
    price_image_micros: int
    price_text_per_1k_micros: int
    avatar_monthly_limit: int
    display_name_monthly_limit: int
    count_rejected_in_quota: bool
    monthly_budget_micros: int
    budget_pass_ratio: int
    budget_exceed_action: BudgetAction
    keyword_block_action: KeywordBlockAction
    manual_reminder_enabled: bool
    manual_reminder_reviewer_minutes: int
    manual_reminder_escalation_minutes: int
    secret_set: bool
    aliyun_configured: bool
    updated_at: datetime | None

    @classmethod
    def from_config(
        cls, config: ModerationSettings, *, updated_at: datetime | None
    ) -> ModerationSettingsView:
        return cls(
            **{name: getattr(config, name) for name in ModerationSettingsUpdate.model_fields
               if name != "aliyun_access_key_secret"},
            secret_set=bool(config.secret_value),
            aliyun_configured=config.aliyun_configured,
            updated_at=updated_at,
        )


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(
        select(AppSetting).where(AppSetting.group_name == MODERATION_GROUP)
    )
    return {row.key: row for row in result.scalars()}


async def get_moderation_settings(session: AsyncSession) -> ModerationSettings:
    rows = await _load_rows(session)
    data: dict[str, Any] = {}
    for field, suffix in FIELDS.items():
        row = rows.get(f"{_MODERATION_KEY_PREFIX}{suffix}")
        if row is not None and row.value is not None:
            data[field] = row.value
    secret_row = rows.get(f"{_MODERATION_KEY_PREFIX}{SECRET_KEY}")
    if secret_row is not None and secret_row.secret_ciphertext:
        data["aliyun_access_key_secret"] = SecretStr(
            decrypt_secret(secret_row.secret_ciphertext)
        )
    return ModerationSettings(**data)


async def _updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(
            AppSetting.group_name == MODERATION_GROUP
        )
    )
    return result.scalar_one_or_none()


async def get_moderation_settings_view(session: AsyncSession) -> ModerationSettingsView:
    config = await get_moderation_settings(session)
    return ModerationSettingsView.from_config(config, updated_at=await _updated_at(session))


async def _upsert(
    session: AsyncSession,
    *,
    key: str,
    value: Any,
    updated_by: UUID | None,
) -> None:
    statement = pg_insert(AppSetting).values(
        key=key,
        group_name=MODERATION_GROUP,
        value=value,
        is_secret=False,
        updated_by=updated_by,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[AppSetting.key],
        set_={
            "value": statement.excluded.value,
            "updated_by": statement.excluded.updated_by,
            "updated_at": func.now(),
        },
    )
    await session.execute(statement)


async def save_moderation_settings(
    session: AsyncSession,
    update: ModerationSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> ModerationSettingsView:
    for field, suffix in FIELDS.items():
        await _upsert(
            session,
            key=f"{_MODERATION_KEY_PREFIX}{suffix}",
            value=getattr(update, field),
            updated_by=updated_by,
        )

    # 密钥留空表示「不修改」，避免后台每次保存都要重填。
    if update.aliyun_access_key_secret:
        statement = pg_insert(AppSetting).values(
            key=f"{_MODERATION_KEY_PREFIX}{SECRET_KEY}",
            group_name=MODERATION_GROUP,
            value=None,
            secret_ciphertext=encrypt_secret(update.aliyun_access_key_secret),
            is_secret=True,
            updated_by=updated_by,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[AppSetting.key],
            set_={
                "secret_ciphertext": statement.excluded.secret_ciphertext,
                "is_secret": statement.excluded.is_secret,
                "updated_by": statement.excluded.updated_by,
                "updated_at": func.now(),
            },
        )
        await session.execute(statement)

    await session.flush()
    return await get_moderation_settings_view(session)
