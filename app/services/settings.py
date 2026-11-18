from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from email_validator import validate_email
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

EMAIL_GROUP = "email"
EMAIL_KEY_PREFIX = "email.smtp."

EMAIL_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{EMAIL_KEY_PREFIX}enabled",
    "host": f"{EMAIL_KEY_PREFIX}host",
    "port": f"{EMAIL_KEY_PREFIX}port",
    "security": f"{EMAIL_KEY_PREFIX}security",
    "username": f"{EMAIL_KEY_PREFIX}username",
    "from_name": f"{EMAIL_KEY_PREFIX}from_name",
    "from_address": f"{EMAIL_KEY_PREFIX}from_address",
    "reply_to": f"{EMAIL_KEY_PREFIX}reply_to",
    "timeout_seconds": f"{EMAIL_KEY_PREFIX}timeout_seconds",
    "feedback_recipient": f"{EMAIL_KEY_PREFIX}feedback_recipient",
}
EMAIL_PASSWORD_KEY = f"{EMAIL_KEY_PREFIX}password"


class EmailSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    host: str = Field(default="smtp.feishu.cn", min_length=1, max_length=255)
    port: int = Field(default=465, ge=1, le=65535)
    security: Literal["ssl", "starttls", "none"] = "ssl"
    username: str = Field(default="notify@virtheart.com", max_length=320)
    password: str | None = Field(default=None, max_length=512)
    from_name: str = Field(default="通知邮箱", min_length=1, max_length=120)
    from_address: str = Field(default="notify@virtheart.com", max_length=320)
    reply_to: str | None = Field(default=None, max_length=320)
    timeout_seconds: int = Field(default=15, ge=3, le=120)
    feedback_recipient: str | None = Field(default="chenchun@virtheart.com", max_length=320)

    @field_validator("host", "username", "from_name")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("from_address", "reply_to", "feedback_recipient")
    @classmethod
    def validate_address(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        try:
            return validate_email(value.strip(), check_deliverability=False).normalized
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class EmailSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    security: Literal["ssl", "starttls", "none"]
    username: str = Field(max_length=320)
    password: str | None = Field(default=None, max_length=512)
    from_name: str = Field(min_length=1, max_length=120)
    from_address: str = Field(max_length=320)
    reply_to: str | None = Field(default=None, max_length=320)
    timeout_seconds: int = Field(default=15, ge=3, le=120)
    feedback_recipient: str | None = Field(default="chenchun@virtheart.com", max_length=320)
    clear_password: bool = False

    @field_validator("host", "username", "from_name")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("from_address", "reply_to", "feedback_recipient")
    @classmethod
    def validate_address(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        try:
            return validate_email(value.strip(), check_deliverability=False).normalized
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class EmailSettingsView(BaseModel):
    enabled: bool
    host: str
    port: int
    security: Literal["ssl", "starttls", "none"]
    username: str
    from_name: str
    from_address: str
    reply_to: str | None
    timeout_seconds: int
    feedback_recipient: str | None
    password_set: bool
    updated_at: datetime | None


async def _load_row_map(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(
        select(AppSetting).where(AppSetting.group_name == EMAIL_GROUP)
    )
    return {row.key: row for row in result.scalars()}


async def get_email_settings(session: AsyncSession) -> EmailSettings:
    rows = await _load_row_map(session)
    data: dict[str, Any] = {}
    for field, key in EMAIL_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None:
            data[field] = row.value
    secret_row = rows.get(EMAIL_PASSWORD_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["password"] = decrypt_secret(secret_row.secret_ciphertext)
    return EmailSettings(**data)


def _to_view(settings: EmailSettings, updated_at: datetime | None) -> EmailSettingsView:
    return EmailSettingsView(
        enabled=settings.enabled,
        host=settings.host,
        port=settings.port,
        security=settings.security,
        username=settings.username,
        from_name=settings.from_name,
        from_address=settings.from_address,
        reply_to=settings.reply_to,
        timeout_seconds=settings.timeout_seconds,
        feedback_recipient=settings.feedback_recipient,
        password_set=bool(settings.password),
        updated_at=updated_at,
    )


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == EMAIL_GROUP)
    )
    return result.scalar_one_or_none()


async def get_email_settings_view(session: AsyncSession) -> EmailSettingsView:
    settings = await get_email_settings(session)
    return _to_view(settings, await _load_updated_at(session))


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
        group_name=EMAIL_GROUP,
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


async def save_email_settings(
    session: AsyncSession,
    update: EmailSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[EmailSettingsView, EmailSettingsView]:
    before = await get_email_settings_view(session)
    validated = EmailSettings(**update.model_dump(exclude={"password", "clear_password"}))

    for field, key in EMAIL_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=getattr(validated, field),
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    if update.clear_password:
        await _upsert(
            session,
            key=EMAIL_PASSWORD_KEY,
            value=None,
            secret_ciphertext=None,
            is_secret=True,
            updated_by=updated_by,
        )
    elif update.password:
        await _upsert(
            session,
            key=EMAIL_PASSWORD_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(update.password),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_email_settings_view(session)
    return after, before
