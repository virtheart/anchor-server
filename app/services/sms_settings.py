from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

SMS_GROUP = "sms"
SMS_KEY_PREFIX = "sms.aliyun."
SMS_TEMPLATES_KEY = f"{SMS_KEY_PREFIX}templates"
# 0.0.5 之前只有一个验证码模板，升级后读出来当作登录模板兜底。
LEGACY_TEMPLATE_CODE_KEY = f"{SMS_KEY_PREFIX}template_code"
LEGACY_TEMPLATE_PARAM_KEY = f"{SMS_KEY_PREFIX}template_param_name"

SMS_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{SMS_KEY_PREFIX}enabled",
    "endpoint": f"{SMS_KEY_PREFIX}endpoint",
    "access_key_id": f"{SMS_KEY_PREFIX}access_key_id",
    "sign_name": f"{SMS_KEY_PREFIX}sign_name",
}
SMS_SECRET_KEY = f"{SMS_KEY_PREFIX}access_key_secret"


class SmsTemplateDef(BaseModel):
    """一个业务场景对应的阿里云短信模板。

    `variables` 是模板内容里出现的 `${变量}`，发送时必须全部给到，否则阿里云
    会直接拒发；放在这里一处维护，接口、后台和发送逻辑共用。
    """

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    description: str
    default_code: str
    variables: tuple[str, ...]


SMS_TEMPLATE_DEFS: tuple[SmsTemplateDef, ...] = (
    SmsTemplateDef(
        key="login",
        label="登录 / 身份验证",
        description="手机号验证码登录、绑定手机号时下发",
        default_code="SMS_477420019",
        variables=("code",),
    ),
    SmsTemplateDef(
        key="reset",
        label="修改 / 重置密码",
        description="忘记密码、找回账号时下发",
        default_code="SMS_477360021",
        variables=("code",),
    ),
    SmsTemplateDef(
        key="membership_activated",
        label="会员开通通知",
        description="人工开通或兑换码开通 Pro 后下发",
        default_code="SMS_512671716",
        variables=("planName", "endTime"),
    ),
    SmsTemplateDef(
        key="membership_expiring",
        label="会员到期提醒",
        description="会员到期前 3 天自动下发",
        default_code="SMS_512561708",
        variables=("planName", "endTime", "daysLeft"),
    ),
    SmsTemplateDef(
        key="refund",
        label="退款完成通知",
        description="订单退款完成后下发",
        default_code="SMS_512571753",
        variables=("orderNo", "amount"),
    ),
)

SMS_TEMPLATE_MAP: dict[str, SmsTemplateDef] = {
    item.key: item for item in SMS_TEMPLATE_DEFS
}


def default_template_codes() -> dict[str, str]:
    return {item.key: item.default_code for item in SMS_TEMPLATE_DEFS}


class SmsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    endpoint: str = Field(default="dysmsapi.aliyuncs.com", min_length=1, max_length=255)
    access_key_id: str = Field(default="", max_length=120)
    access_key_secret: str | None = Field(default=None, max_length=512)
    sign_name: str = Field(default="贵州云轻软网络科技", min_length=1, max_length=80)
    templates: dict[str, str] = Field(default_factory=default_template_codes)

    @field_validator("endpoint", "access_key_id", "sign_name")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    def template_code(self, key: str) -> str:
        return (self.templates.get(key) or "").strip()


class SmsSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    endpoint: str = Field(min_length=1, max_length=255)
    access_key_id: str = Field(max_length=120)
    access_key_secret: str | None = Field(default=None, max_length=512)
    sign_name: str = Field(min_length=1, max_length=80)
    templates: dict[str, str] = Field(default_factory=dict)
    clear_access_key_secret: bool = False

    @field_validator("endpoint", "access_key_id", "sign_name")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("templates")
    @classmethod
    def validate_templates(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for key, code in value.items():
            if key not in SMS_TEMPLATE_MAP:
                raise ValueError(f"未知的短信模板：{key}")
            text = (code or "").strip()
            # 留空表示该场景暂未申请到模板，发送时会给出明确报错。
            if text and (len(text) > 64 or not text.replace("_", "").isalnum()):
                raise ValueError(f"{SMS_TEMPLATE_MAP[key].label} 的模板 CODE 格式不正确")
            cleaned[key] = text
        return cleaned


class SmsTemplateView(BaseModel):
    key: str
    label: str
    description: str
    code: str
    variables: list[str]
    default_code: str


class SmsSettingsView(BaseModel):
    enabled: bool
    endpoint: str
    access_key_id: str
    sign_name: str
    templates: list[SmsTemplateView]
    secret_set: bool
    updated_at: datetime | None


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == SMS_GROUP))
    return {row.key: row for row in result.scalars()}


def _templates_from_rows(rows: dict[str, AppSetting]) -> dict[str, str]:
    # 默认值就是已申请下来的真实模板，老部署升级后不需要重新填一遍。
    codes = default_template_codes()

    legacy = rows.get(LEGACY_TEMPLATE_CODE_KEY)
    if legacy is not None and isinstance(legacy.value, str) and legacy.value.strip():
        codes["login"] = legacy.value.strip()

    stored = rows.get(SMS_TEMPLATES_KEY)
    if stored is not None and isinstance(stored.value, dict):
        for key, code in stored.value.items():
            if key in SMS_TEMPLATE_MAP and isinstance(code, str):
                # 后台显式清空表示该场景暂不发送，不能再回落到默认值。
                codes[key] = code.strip()
    return codes


async def get_sms_settings(session: AsyncSession) -> SmsSettings:
    rows = await _load_rows(session)
    data: dict[str, Any] = {}
    for field, key in SMS_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None:
            data[field] = row.value
    secret_row = rows.get(SMS_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["access_key_secret"] = decrypt_secret(secret_row.secret_ciphertext)
    data["templates"] = _templates_from_rows(rows)
    return SmsSettings(**data)


def _to_view(config: SmsSettings, updated_at: datetime | None) -> SmsSettingsView:
    return SmsSettingsView(
        enabled=config.enabled,
        endpoint=config.endpoint,
        access_key_id=config.access_key_id,
        sign_name=config.sign_name,
        templates=[
            SmsTemplateView(
                key=item.key,
                label=item.label,
                description=item.description,
                code=config.template_code(item.key),
                variables=list(item.variables),
                default_code=item.default_code,
            )
            for item in SMS_TEMPLATE_DEFS
        ],
        secret_set=bool(config.access_key_secret),
        updated_at=updated_at,
    )


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == SMS_GROUP)
    )
    return result.scalar_one_or_none()


async def get_sms_settings_view(session: AsyncSession) -> SmsSettingsView:
    config = await get_sms_settings(session)
    return _to_view(config, await _load_updated_at(session))


async def _upsert(
    session: AsyncSession,
    *,
    key: str,
    value: Any,
    secret_ciphertext: str | None,
    is_secret: bool,
    updated_by: UUID | None,
) -> None:
    statement = pg_insert(AppSetting).values(
        key=key,
        group_name=SMS_GROUP,
        value=None if is_secret else value,
        secret_ciphertext=secret_ciphertext,
        is_secret=is_secret,
        updated_by=updated_by,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[AppSetting.key],
        set_={
            "value": statement.excluded.value,
            "secret_ciphertext": statement.excluded.secret_ciphertext,
            "is_secret": statement.excluded.is_secret,
            "updated_by": statement.excluded.updated_by,
            "updated_at": func.now(),
        },
    )
    await session.execute(statement)


async def save_sms_settings(
    session: AsyncSession,
    update: SmsSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[SmsSettingsView, SmsSettingsView]:
    before = await get_sms_settings_view(session)
    current = await get_sms_settings(session)
    # 只覆盖提交上来的模板，没提交的保持原值，避免旧客户端保存时清空新模板。
    templates = dict(current.templates)
    templates.update(update.templates)
    validated = SmsSettings(
        **update.model_dump(exclude={"access_key_secret", "clear_access_key_secret", "templates"}),
        templates=templates,
    )

    for field, key in SMS_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=getattr(validated, field),
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    await _upsert(
        session,
        key=SMS_TEMPLATES_KEY,
        value=validated.templates,
        secret_ciphertext=None,
        is_secret=False,
        updated_by=updated_by,
    )

    if update.clear_access_key_secret:
        await _upsert(
            session,
            key=SMS_SECRET_KEY,
            value=None,
            secret_ciphertext=None,
            is_secret=True,
            updated_by=updated_by,
        )
    elif update.access_key_secret:
        await _upsert(
            session,
            key=SMS_SECRET_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(update.access_key_secret),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_sms_settings_view(session)
    return after, before
