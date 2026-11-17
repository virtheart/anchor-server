from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

OAUTH_GROUP = "oauth"
XIAOMI_KEY_PREFIX = "oauth.xiaomi."

XIAOMI_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{XIAOMI_KEY_PREFIX}enabled",
    "app_id": f"{XIAOMI_KEY_PREFIX}app_id",
}
XIAOMI_SECRET_KEY = f"{XIAOMI_KEY_PREFIX}app_secret"


class XiaomiOAuthSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    app_id: str = Field(default="", max_length=64)
    app_secret: str | None = Field(default=None, max_length=512)

    @field_validator("app_id")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.app_id and self.app_secret)


class XiaomiOAuthSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    app_id: str = Field(max_length=64)
    app_secret: str | None = Field(default=None, max_length=512)
    clear_app_secret: bool = False

    @field_validator("app_id")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class XiaomiOAuthSettingsView(BaseModel):
    enabled: bool
    app_id: str
    secret_set: bool
    configured: bool
    updated_at: datetime | None


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == OAUTH_GROUP))
    return {row.key: row for row in result.scalars()}


async def get_xiaomi_settings(session: AsyncSession) -> XiaomiOAuthSettings:
    rows = await _load_rows(session)
    data: dict[str, Any] = {}
    for field, key in XIAOMI_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None:
            data[field] = row.value
    secret_row = rows.get(XIAOMI_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["app_secret"] = decrypt_secret(secret_row.secret_ciphertext)
    return XiaomiOAuthSettings(**data)


def _to_view(
    config: XiaomiOAuthSettings, updated_at: datetime | None
) -> XiaomiOAuthSettingsView:
    return XiaomiOAuthSettingsView(
        enabled=config.enabled,
        app_id=config.app_id,
        secret_set=bool(config.app_secret),
        configured=config.configured,
        updated_at=updated_at,
    )


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == OAUTH_GROUP)
    )
    return result.scalar_one_or_none()


async def get_xiaomi_settings_view(session: AsyncSession) -> XiaomiOAuthSettingsView:
    config = await get_xiaomi_settings(session)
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
        group_name=OAUTH_GROUP,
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


async def save_xiaomi_settings(
    session: AsyncSession,
    update: XiaomiOAuthSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[XiaomiOAuthSettingsView, XiaomiOAuthSettingsView]:
    before = await get_xiaomi_settings_view(session)
    validated = XiaomiOAuthSettings(
        **update.model_dump(exclude={"app_secret", "clear_app_secret"})
    )

    for field, key in XIAOMI_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=getattr(validated, field),
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    if update.clear_app_secret:
        await _upsert(
            session,
            key=XIAOMI_SECRET_KEY,
            value=None,
            secret_ciphertext=None,
            is_secret=True,
            updated_by=updated_by,
        )
    elif update.app_secret:
        await _upsert(
            session,
            key=XIAOMI_SECRET_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(update.app_secret),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_xiaomi_settings_view(session)
    return after, before
