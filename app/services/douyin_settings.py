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
DOUYIN_KEY_PREFIX = "oauth.douyin."

DOUYIN_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{DOUYIN_KEY_PREFIX}enabled",
    "client_key": f"{DOUYIN_KEY_PREFIX}client_key",
}
DOUYIN_SECRET_KEY = f"{DOUYIN_KEY_PREFIX}client_secret"


class DouyinOAuthSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    client_key: str = Field(default="", max_length=64)
    client_secret: str | None = Field(default=None, max_length=512)

    @field_validator("client_key")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.client_key and self.client_secret)


class DouyinOAuthSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    client_key: str = Field(max_length=64)
    client_secret: str | None = Field(default=None, max_length=512)
    clear_client_secret: bool = False

    @field_validator("client_key")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class DouyinOAuthSettingsView(BaseModel):
    enabled: bool
    client_key: str
    secret_set: bool
    configured: bool
    updated_at: datetime | None


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == OAUTH_GROUP))
    return {row.key: row for row in result.scalars()}


async def get_douyin_settings(session: AsyncSession) -> DouyinOAuthSettings:
    rows = await _load_rows(session)
    data: dict[str, Any] = {}
    for field, key in DOUYIN_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None:
            data[field] = row.value
    secret_row = rows.get(DOUYIN_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["client_secret"] = decrypt_secret(secret_row.secret_ciphertext)
    return DouyinOAuthSettings(**data)


def _to_view(
    config: DouyinOAuthSettings, updated_at: datetime | None
) -> DouyinOAuthSettingsView:
    return DouyinOAuthSettingsView(
        enabled=config.enabled,
        client_key=config.client_key,
        secret_set=bool(config.client_secret),
        configured=config.configured,
        updated_at=updated_at,
    )


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    keys = [*DOUYIN_FIELD_KEYS.values(), DOUYIN_SECRET_KEY]
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.key.in_(keys))
    )
    return result.scalar_one_or_none()


async def get_douyin_settings_view(session: AsyncSession) -> DouyinOAuthSettingsView:
    config = await get_douyin_settings(session)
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


async def save_douyin_settings(
    session: AsyncSession,
    update: DouyinOAuthSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[DouyinOAuthSettingsView, DouyinOAuthSettingsView]:
    before = await get_douyin_settings_view(session)
    validated = DouyinOAuthSettings(
        **update.model_dump(exclude={"client_secret", "clear_client_secret"})
    )

    for field, key in DOUYIN_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=getattr(validated, field),
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    if update.clear_client_secret:
        await _upsert(
            session,
            key=DOUYIN_SECRET_KEY,
            value=None,
            secret_ciphertext=None,
            is_secret=True,
            updated_by=updated_by,
        )
    elif update.client_secret and update.client_secret.strip():
        await _upsert(
            session,
            key=DOUYIN_SECRET_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(update.client_secret.strip()),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_douyin_settings_view(session)
    return after, before
