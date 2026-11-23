from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

OAUTH_GROUP = "oauth"
ALIPAY_KEY_PREFIX = "oauth.alipay."

ALIPAY_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{ALIPAY_KEY_PREFIX}enabled",
    "payment_enabled": f"{ALIPAY_KEY_PREFIX}payment_enabled",
    "sandbox": f"{ALIPAY_KEY_PREFIX}sandbox",
    "app_id": f"{ALIPAY_KEY_PREFIX}app_id",
    "pid": f"{ALIPAY_KEY_PREFIX}pid",
    "alipay_public_key": f"{ALIPAY_KEY_PREFIX}alipay_public_key",
}
ALIPAY_PRIVATE_KEY = f"{ALIPAY_KEY_PREFIX}app_private_key"


class AlipayOAuthSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    payment_enabled: bool = False
    sandbox: bool = False
    app_id: str = Field(default="", max_length=64)
    pid: str = Field(default="", max_length=64)
    alipay_public_key: str = Field(default="", max_length=4096)
    app_private_key: str | None = Field(default=None, max_length=8192)

    @field_validator("app_id", "pid")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("alipay_public_key")
    @classmethod
    def strip_key(cls, value: str) -> str:
        return value.strip()

    @property
    def configured(self) -> bool:
        return bool(
            self.enabled
            and self.app_id
            and self.pid
            and self.app_private_key
            and self.alipay_public_key
        )

    @property
    def payment_configured(self) -> bool:
        return bool(self.payment_enabled and self.configured)


class AlipayOAuthSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    payment_enabled: bool = False
    sandbox: bool
    app_id: str = Field(max_length=64)
    pid: str = Field(max_length=64)
    alipay_public_key: str = Field(max_length=4096)
    app_private_key: str | None = Field(default=None, max_length=8192)
    clear_app_private_key: bool = False

    @field_validator("app_id", "pid")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("alipay_public_key")
    @classmethod
    def strip_key(cls, value: str) -> str:
        return value.strip()


class AlipayOAuthSettingsView(BaseModel):
    enabled: bool
    payment_enabled: bool
    sandbox: bool
    app_id: str
    pid: str
    alipay_public_key: str
    private_key_set: bool
    configured: bool
    payment_configured: bool
    notify_url: str
    updated_at: datetime | None


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == OAUTH_GROUP))
    return {row.key: row for row in result.scalars()}


async def get_alipay_settings(session: AsyncSession) -> AlipayOAuthSettings:
    rows = await _load_rows(session)
    data: dict[str, Any] = {}
    for field, key in ALIPAY_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None:
            data[field] = row.value
    secret_row = rows.get(ALIPAY_PRIVATE_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["app_private_key"] = decrypt_secret(secret_row.secret_ciphertext)
    return AlipayOAuthSettings(**data)


def _to_view(
    config: AlipayOAuthSettings, updated_at: datetime | None
) -> AlipayOAuthSettingsView:
    return AlipayOAuthSettingsView(
        enabled=config.enabled,
        payment_enabled=config.payment_enabled,
        sandbox=config.sandbox,
        app_id=config.app_id,
        pid=config.pid,
        alipay_public_key=config.alipay_public_key,
        private_key_set=bool(config.app_private_key),
        configured=config.configured,
        payment_configured=config.payment_configured,
        notify_url=f"{settings.public_base_url.rstrip('/')}/api/payments/alipay/notify",
        updated_at=updated_at,
    )


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    keys = [*ALIPAY_FIELD_KEYS.values(), ALIPAY_PRIVATE_KEY]
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.key.in_(keys))
    )
    return result.scalar_one_or_none()


async def get_alipay_settings_view(session: AsyncSession) -> AlipayOAuthSettingsView:
    config = await get_alipay_settings(session)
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


async def save_alipay_settings(
    session: AsyncSession,
    update: AlipayOAuthSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[AlipayOAuthSettingsView, AlipayOAuthSettingsView]:
    before = await get_alipay_settings_view(session)
    validated = AlipayOAuthSettings(
        **update.model_dump(exclude={"app_private_key", "clear_app_private_key"})
    )

    for field, key in ALIPAY_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=getattr(validated, field),
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    if update.clear_app_private_key:
        await _upsert(
            session,
            key=ALIPAY_PRIVATE_KEY,
            value=None,
            secret_ciphertext=None,
            is_secret=True,
            updated_by=updated_by,
        )
    elif update.app_private_key and update.app_private_key.strip():
        await _upsert(
            session,
            key=ALIPAY_PRIVATE_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(update.app_private_key.strip()),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_alipay_settings_view(session)
    return after, before
