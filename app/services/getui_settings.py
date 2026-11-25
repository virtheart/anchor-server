from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

PUSH_GROUP = "push"
PUSH_KEY_PREFIX = "push.getui."

PUSH_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{PUSH_KEY_PREFIX}enabled",
    "app_id": f"{PUSH_KEY_PREFIX}app_id",
    "app_key": f"{PUSH_KEY_PREFIX}app_key",
    "xiaomi_channel_id": f"{PUSH_KEY_PREFIX}xiaomi_channel_id",
    "xiaomi_collaboration_channel_id": f"{PUSH_KEY_PREFIX}xiaomi_collaboration_channel_id",
    "oppo_channel_id": f"{PUSH_KEY_PREFIX}oppo_channel_id",
    "oppo_category": f"{PUSH_KEY_PREFIX}oppo_category",
    "oppo_notify_level": f"{PUSH_KEY_PREFIX}oppo_notify_level",
    "vivo_category": f"{PUSH_KEY_PREFIX}vivo_category",
}
PUSH_SECRET_KEYS = {
    "app_secret": f"{PUSH_KEY_PREFIX}app_secret",
    "master_secret": f"{PUSH_KEY_PREFIX}master_secret",
}


class GetuiSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    app_id: str = Field(default="", max_length=64)
    app_key: str = Field(default="", max_length=128)
    app_secret: str | None = Field(default=None, max_length=512)
    master_secret: str | None = Field(default=None, max_length=512)
    xiaomi_channel_id: str | None = Field(default=None, max_length=120)
    xiaomi_collaboration_channel_id: str | None = Field(default=None, max_length=120)
    oppo_channel_id: str | None = Field(default=None, max_length=160)
    oppo_category: str | None = Field(default=None, max_length=120)
    oppo_notify_level: Literal[1, 2, 16] = 1
    vivo_category: str | None = Field(default=None, max_length=120)

    @field_validator("app_id", "app_key")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator(
        "xiaomi_channel_id",
        "xiaomi_collaboration_channel_id",
        "oppo_channel_id",
        "oppo_category",
        "vivo_category",
    )
    @classmethod
    def strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("oppo_category", "vivo_category")
    @classmethod
    def uppercase_category(cls, value: str | None) -> str | None:
        return value.upper() if value else None

    @property
    def configured(self) -> bool:
        return bool(
            self.enabled
            and self.app_id
            and self.app_key
            and self.app_secret
            and self.master_secret
        )


class GetuiSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    app_id: str = Field(max_length=64)
    app_key: str = Field(max_length=128)
    app_secret: str | None = Field(default=None, max_length=512)
    master_secret: str | None = Field(default=None, max_length=512)
    xiaomi_channel_id: str | None = Field(default=None, max_length=120)
    xiaomi_collaboration_channel_id: str | None = Field(default=None, max_length=120)
    oppo_channel_id: str | None = Field(default=None, max_length=160)
    oppo_category: str | None = Field(default=None, max_length=120)
    oppo_notify_level: Literal[1, 2, 16] = 1
    vivo_category: str | None = Field(default=None, max_length=120)
    clear_app_secret: bool = False
    clear_master_secret: bool = False

    @field_validator("app_id", "app_key")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator(
        "xiaomi_channel_id",
        "xiaomi_collaboration_channel_id",
        "oppo_channel_id",
        "oppo_category",
        "vivo_category",
    )
    @classmethod
    def strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("oppo_category", "vivo_category")
    @classmethod
    def uppercase_category(cls, value: str | None) -> str | None:
        return value.upper() if value else None


class GetuiSettingsView(BaseModel):
    enabled: bool
    app_id: str
    app_key: str
    app_secret_set: bool
    master_secret_set: bool
    xiaomi_channel_id: str | None
    xiaomi_collaboration_channel_id: str | None
    oppo_channel_id: str | None
    oppo_category: str | None
    oppo_notify_level: Literal[1, 2, 16]
    vivo_category: str | None
    configured: bool
    updated_at: datetime | None


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == PUSH_GROUP))
    return {row.key: row for row in result.scalars()}


async def get_getui_settings(session: AsyncSession) -> GetuiSettings:
    rows = await _load_rows(session)
    data: dict[str, Any] = {}
    for field, key in PUSH_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None:
            data[field] = row.value
    for field, key in PUSH_SECRET_KEYS.items():
        row = rows.get(key)
        if row is not None and row.secret_ciphertext:
            data[field] = decrypt_secret(row.secret_ciphertext)
    return GetuiSettings(**data)


def _to_view(settings: GetuiSettings, updated_at: datetime | None) -> GetuiSettingsView:
    return GetuiSettingsView(
        enabled=settings.enabled,
        app_id=settings.app_id,
        app_key=settings.app_key,
        app_secret_set=bool(settings.app_secret),
        master_secret_set=bool(settings.master_secret),
        xiaomi_channel_id=settings.xiaomi_channel_id,
        xiaomi_collaboration_channel_id=settings.xiaomi_collaboration_channel_id,
        oppo_channel_id=settings.oppo_channel_id,
        oppo_category=settings.oppo_category,
        oppo_notify_level=settings.oppo_notify_level,
        vivo_category=settings.vivo_category,
        configured=settings.configured,
        updated_at=updated_at,
    )


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == PUSH_GROUP)
    )
    return result.scalar_one_or_none()


async def get_getui_settings_view(session: AsyncSession) -> GetuiSettingsView:
    settings = await get_getui_settings(session)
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
        group_name=PUSH_GROUP,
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


async def save_getui_settings(
    session: AsyncSession,
    update: GetuiSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[GetuiSettingsView, GetuiSettingsView]:
    before = await get_getui_settings_view(session)
    validated = GetuiSettings(
        **update.model_dump(
            exclude={"app_secret", "master_secret", "clear_app_secret", "clear_master_secret"}
        )
    )

    for field, key in PUSH_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=getattr(validated, field),
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    for field, clear_flag in (
        ("app_secret", update.clear_app_secret),
        ("master_secret", update.clear_master_secret),
    ):
        new_value = getattr(update, field)
        if clear_flag:
            await _upsert(
                session,
                key=PUSH_SECRET_KEYS[field],
                value=None,
                secret_ciphertext=None,
                is_secret=True,
                updated_by=updated_by,
            )
        elif new_value:
            await _upsert(
                session,
                key=PUSH_SECRET_KEYS[field],
                value=None,
                secret_ciphertext=encrypt_secret(new_value),
                is_secret=True,
                updated_by=updated_by,
            )

    await session.flush()
    after = await get_getui_settings_view(session)
    return after, before
