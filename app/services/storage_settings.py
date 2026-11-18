from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

STORAGE_GROUP = "storage"
STORAGE_KEY_PREFIX = "storage.s3."

STORAGE_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{STORAGE_KEY_PREFIX}enabled",
    "endpoint": f"{STORAGE_KEY_PREFIX}endpoint",
    "bucket": f"{STORAGE_KEY_PREFIX}bucket",
    "region": f"{STORAGE_KEY_PREFIX}region",
    "access_key": f"{STORAGE_KEY_PREFIX}access_key",
    "force_path_style": f"{STORAGE_KEY_PREFIX}force_path_style",
    "key_prefix": f"{STORAGE_KEY_PREFIX}key_prefix",
    "signed_url_ttl_seconds": f"{STORAGE_KEY_PREFIX}signed_url_ttl_seconds",
    "upload_max_bytes": f"{STORAGE_KEY_PREFIX}upload_max_bytes",
    "avatar_max_bytes": f"{STORAGE_KEY_PREFIX}avatar_max_bytes",
}
STORAGE_SECRET_KEY = f"{STORAGE_KEY_PREFIX}secret_key"

_PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9._/-]{0,120}$")
_BUCKET_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,255}$")
_MB = 1024 * 1024


class StorageSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    endpoint: str = ""
    bucket: str = ""
    region: str = "us-east-1"
    access_key: str = ""
    secret_key: SecretStr | None = None
    force_path_style: bool = True
    key_prefix: str = "anchor"
    signed_url_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    upload_max_bytes: int = Field(default=20 * _MB, ge=1, le=200 * _MB)
    avatar_max_bytes: int = Field(default=5 * _MB, ge=1, le=50 * _MB)

    @property
    def secret_value(self) -> str:
        return self.secret_key.get_secret_value() if self.secret_key is not None else ""

    @property
    def ready(self) -> bool:
        return bool(
            self.enabled
            and self.endpoint
            and self.bucket
            and self.access_key
            and self.secret_value
        )

    def key(self, path: str) -> str:
        cleaned = path.lstrip("/")
        return f"{self.key_prefix}/{cleaned}" if self.key_prefix else cleaned


class StorageSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    endpoint: str = Field(min_length=1, max_length=500)
    bucket: str = Field(min_length=1, max_length=255)
    region: str = Field(default="us-east-1", min_length=1, max_length=64)
    access_key: str = Field(min_length=1, max_length=255)
    secret_key: str | None = Field(default=None, max_length=512)
    force_path_style: bool = True
    key_prefix: str = Field(default="anchor", max_length=120)
    signed_url_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    upload_max_mb: int = Field(default=20, ge=1, le=200)
    avatar_max_mb: int = Field(default=5, ge=1, le=50)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        text = value.strip().rstrip("/")
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("对象存储地址需为 http(s) URL")
        return text

    @field_validator("bucket")
    @classmethod
    def validate_bucket(cls, value: str) -> str:
        text = value.strip()
        if not _BUCKET_PATTERN.fullmatch(text):
            raise ValueError("存储桶名称只能包含字母、数字、点、下划线和连字符")
        return text

    @field_validator("region", "access_key")
    @classmethod
    def strip_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("该配置不能为空")
        return text

    @field_validator("key_prefix")
    @classmethod
    def validate_prefix(cls, value: str) -> str:
        text = value.strip().strip("/")
        if not _PREFIX_PATTERN.fullmatch(text):
            raise ValueError("存储路径前缀只能包含字母、数字、点、下划线、斜杠和连字符")
        return text

    @field_validator("secret_key")
    @classmethod
    def normalize_secret(cls, value: str | None) -> str | None:
        return value if value else None

    @model_validator(mode="after")
    def check_limits(self) -> StorageSettingsUpdate:
        if self.avatar_max_mb > self.upload_max_mb:
            raise ValueError("头像大小上限不能超过附件大小上限")
        return self


class StorageSettingsView(BaseModel):
    enabled: bool
    endpoint: str
    bucket: str
    region: str
    access_key: str
    force_path_style: bool
    key_prefix: str
    signed_url_ttl_seconds: int
    upload_max_mb: int
    avatar_max_mb: int
    secret_set: bool
    secret_source: Literal["database", "environment", "none"]
    configured: bool
    updated_at: datetime | None


def _env_settings() -> StorageSettings:
    return StorageSettings(
        enabled=True,
        endpoint=(settings.s3_endpoint or "").strip().rstrip("/"),
        bucket=(settings.s3_bucket or "").strip(),
        region=(settings.s3_region or "us-east-1").strip(),
        access_key=(settings.s3_access_key or "").strip(),
        secret_key=SecretStr(settings.s3_secret_key) if settings.s3_secret_key else None,
        force_path_style=settings.s3_force_path_style,
        key_prefix=(settings.s3_key_prefix or "anchor").strip().strip("/"),
        signed_url_ttl_seconds=settings.s3_signed_url_ttl_seconds,
    )


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(
        select(AppSetting).where(AppSetting.group_name == STORAGE_GROUP)
    )
    return {row.key: row for row in result.scalars()}


async def get_storage_settings(session: AsyncSession) -> StorageSettings:
    rows = await _load_rows(session)
    env = _env_settings()
    data: dict[str, Any] = {}
    for field, key in STORAGE_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None and row.value is not None:
            data[field] = row.value
        else:
            data[field] = getattr(env, field)
    secret_row = rows.get(STORAGE_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["secret_key"] = SecretStr(decrypt_secret(secret_row.secret_ciphertext))
    else:
        data["secret_key"] = env.secret_key
    return StorageSettings(**data)


async def _secret_source(session: AsyncSession) -> Literal["database", "environment", "none"]:
    rows = await _load_rows(session)
    secret_row = rows.get(STORAGE_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        return "database"
    return "environment" if settings.s3_secret_key else "none"


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == STORAGE_GROUP)
    )
    return result.scalar_one_or_none()


async def get_storage_settings_view(session: AsyncSession) -> StorageSettingsView:
    config = await get_storage_settings(session)
    return StorageSettingsView(
        enabled=config.enabled,
        endpoint=config.endpoint,
        bucket=config.bucket,
        region=config.region,
        access_key=config.access_key,
        force_path_style=config.force_path_style,
        key_prefix=config.key_prefix,
        signed_url_ttl_seconds=config.signed_url_ttl_seconds,
        upload_max_mb=max(1, config.upload_max_bytes // _MB),
        avatar_max_mb=max(1, config.avatar_max_bytes // _MB),
        secret_set=bool(config.secret_value),
        secret_source=await _secret_source(session),
        configured=bool(
            config.endpoint
            and config.bucket
            and config.access_key
            and config.secret_value
        ),
        updated_at=await _load_updated_at(session),
    )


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
        group_name=STORAGE_GROUP,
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


async def save_storage_settings(
    session: AsyncSession,
    update: StorageSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[StorageSettingsView, StorageSettingsView]:
    before = await get_storage_settings_view(session)
    values: dict[str, Any] = {
        "enabled": update.enabled,
        "endpoint": update.endpoint,
        "bucket": update.bucket,
        "region": update.region,
        "access_key": update.access_key,
        "force_path_style": update.force_path_style,
        "key_prefix": update.key_prefix,
        "signed_url_ttl_seconds": update.signed_url_ttl_seconds,
        "upload_max_bytes": update.upload_max_mb * _MB,
        "avatar_max_bytes": update.avatar_max_mb * _MB,
    }
    for field, key in STORAGE_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=values[field],
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    if update.secret_key:
        secret = update.secret_key
    else:
        rows = await _load_rows(session)
        stored = rows.get(STORAGE_SECRET_KEY)
        if stored is not None and stored.secret_ciphertext:
            secret = ""
        else:
            secret = settings.s3_secret_key
    if secret:
        await _upsert(
            session,
            key=STORAGE_SECRET_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(secret),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_storage_settings_view(session)
    return after, before


def update_from_settings(config: StorageSettings) -> StorageSettingsUpdate:
    return StorageSettingsUpdate(
        enabled=config.enabled,
        endpoint=config.endpoint,
        bucket=config.bucket,
        region=config.region,
        access_key=config.access_key,
        secret_key=config.secret_value or None,
        force_path_style=config.force_path_style,
        key_prefix=config.key_prefix,
        signed_url_ttl_seconds=config.signed_url_ttl_seconds,
        upload_max_mb=max(1, config.upload_max_bytes // _MB),
        avatar_max_mb=max(1, config.avatar_max_bytes // _MB),
    )


async def ensure_storage_settings_seeded(session: AsyncSession) -> bool:
    rows = await _load_rows(session)
    if rows:
        return False
    env = _env_settings()
    if not env.ready:
        return False
    await save_storage_settings(session, update_from_settings(env), updated_by=None)
    return True
