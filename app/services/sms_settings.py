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

SMS_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{SMS_KEY_PREFIX}enabled",
    "endpoint": f"{SMS_KEY_PREFIX}endpoint",
    "access_key_id": f"{SMS_KEY_PREFIX}access_key_id",
    "sign_name": f"{SMS_KEY_PREFIX}sign_name",
    "template_code": f"{SMS_KEY_PREFIX}template_code",
    "template_param_name": f"{SMS_KEY_PREFIX}template_param_name",
}
SMS_SECRET_KEY = f"{SMS_KEY_PREFIX}access_key_secret"


class SmsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    endpoint: str = Field(default="dysmsapi.aliyuncs.com", min_length=1, max_length=255)
    access_key_id: str = Field(default="", max_length=120)
    access_key_secret: str | None = Field(default=None, max_length=512)
    sign_name: str = Field(default="贵州云轻软网络科技", min_length=1, max_length=80)
    template_code: str = Field(default="SMS_310290043", min_length=1, max_length=64)
    template_param_name: str = Field(default="code", min_length=1, max_length=40)

    @field_validator("endpoint", "access_key_id", "sign_name", "template_code")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("template_param_name")
    @classmethod
    def validate_param_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not cleaned.replace("_", "").isalnum() or cleaned[0].isdigit():
            raise ValueError("模板变量名只能包含字母、数字和下划线，且不能以数字开头")
        return cleaned


class SmsSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    endpoint: str = Field(min_length=1, max_length=255)
    access_key_id: str = Field(max_length=120)
    access_key_secret: str | None = Field(default=None, max_length=512)
    sign_name: str = Field(min_length=1, max_length=80)
    template_code: str = Field(min_length=1, max_length=64)
    template_param_name: str = Field(min_length=1, max_length=40)
    clear_access_key_secret: bool = False

    @field_validator("endpoint", "access_key_id", "sign_name", "template_code")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("template_param_name")
    @classmethod
    def validate_param_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not cleaned.replace("_", "").isalnum() or cleaned[0].isdigit():
            raise ValueError("模板变量名只能包含字母、数字和下划线，且不能以数字开头")
        return cleaned


class SmsSettingsView(BaseModel):
    enabled: bool
    endpoint: str
    access_key_id: str
    sign_name: str
    template_code: str
    template_param_name: str
    secret_set: bool
    updated_at: datetime | None


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == SMS_GROUP))
    return {row.key: row for row in result.scalars()}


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
    return SmsSettings(**data)


def _to_view(config: SmsSettings, updated_at: datetime | None) -> SmsSettingsView:
    return SmsSettingsView(
        enabled=config.enabled,
        endpoint=config.endpoint,
        access_key_id=config.access_key_id,
        sign_name=config.sign_name,
        template_code=config.template_code,
        template_param_name=config.template_param_name,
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
    validated = SmsSettings(
        **update.model_dump(exclude={"access_key_secret", "clear_access_key_secret"})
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
