from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import AppSetting

ASSISTANT_GROUP = "assistant"
ASSISTANT_KEY_PREFIX = "assistant."

ASSISTANT_FIELD_KEYS: dict[str, str] = {
    "enabled": f"{ASSISTANT_KEY_PREFIX}enabled",
    "base_url": f"{ASSISTANT_KEY_PREFIX}deepseek.base_url",
    "model": f"{ASSISTANT_KEY_PREFIX}deepseek.model",
    "timeout_seconds": f"{ASSISTANT_KEY_PREFIX}deepseek.timeout_seconds",
    "free_daily_limit": f"{ASSISTANT_KEY_PREFIX}free_daily_limit",
    "pro_daily_limit": f"{ASSISTANT_KEY_PREFIX}pro_daily_limit",
    "free_daily_points": f"{ASSISTANT_KEY_PREFIX}free_daily_points",
}
ASSISTANT_SECRET_KEY = f"{ASSISTANT_KEY_PREFIX}deepseek.api_key"


def normalize_base_url(value: str) -> str:
    text = value.strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("AI 服务地址需为 http(s) URL")
    return text


class AssistantSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    timeout_seconds: float = Field(default=30.0, ge=3, le=120)
    free_daily_limit: int = Field(default=60, ge=0, le=10000)
    pro_daily_limit: int = Field(default=200, ge=0, le=10000)
    free_daily_points: int = Field(default=5, ge=0, le=10000)
    api_key: SecretStr | None = None

    @property
    def secret_value(self) -> str:
        return self.api_key.get_secret_value() if self.api_key is not None else ""

    @property
    def ready(self) -> bool:
        return bool(self.enabled and self.base_url and self.model and self.secret_value)


class AssistantSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=120)
    timeout_seconds: float = Field(default=30, ge=3, le=120)
    free_daily_limit: int = Field(default=60, ge=0, le=10000)
    pro_daily_limit: int = Field(default=200, ge=0, le=10000)
    free_daily_points: int = Field(default=5, ge=0, le=10000)
    api_key: str | None = Field(default=None, max_length=512)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return normalize_base_url(value)

    @field_validator("model")
    @classmethod
    def strip_model(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("模型名称不能为空")
        return text

    @field_validator("api_key")
    @classmethod
    def normalize_api_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    @model_validator(mode="after")
    def check_limits(self) -> AssistantSettingsUpdate:
        if self.pro_daily_limit < self.free_daily_limit:
            raise ValueError("Pro 每日额度不能低于免费用户额度")
        return self


class AssistantSettingsView(BaseModel):
    enabled: bool
    base_url: str
    model: str
    timeout_seconds: float
    free_daily_limit: int
    pro_daily_limit: int
    free_daily_points: int
    api_key_set: bool
    api_key_source: Literal["database", "environment", "none"]
    configured: bool
    updated_at: datetime | None


class AssistantProbeResult(BaseModel):
    model_count: int
    latency_ms: float


class AssistantModelOption(BaseModel):
    id: str
    name: str


class AssistantModelList(BaseModel):
    models: list[AssistantModelOption]
    latency_ms: float


def _env_settings() -> AssistantSettings:
    return AssistantSettings(
        enabled=bool(settings.deepseek_api_key.get_secret_value()),
        base_url=(settings.deepseek_base_url or "https://api.deepseek.com").strip().rstrip("/"),
        model=(settings.deepseek_model or "deepseek-flash").strip(),
        timeout_seconds=settings.deepseek_timeout_seconds,
        free_daily_limit=settings.assistant_daily_limit,
        pro_daily_limit=settings.assistant_pro_daily_limit,
        free_daily_points=5,
        api_key=settings.deepseek_api_key if settings.deepseek_api_key.get_secret_value() else None,
    )


async def _load_rows(session: AsyncSession) -> dict[str, AppSetting]:
    result = await session.execute(
        select(AppSetting).where(AppSetting.group_name == ASSISTANT_GROUP)
    )
    return {row.key: row for row in result.scalars()}


async def get_assistant_settings(session: AsyncSession) -> AssistantSettings:
    rows = await _load_rows(session)
    env = _env_settings()
    data: dict[str, Any] = {}
    for field, key in ASSISTANT_FIELD_KEYS.items():
        row = rows.get(key)
        if row is not None and row.value is not None:
            data[field] = row.value
        else:
            data[field] = getattr(env, field)
    secret_row = rows.get(ASSISTANT_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        data["api_key"] = SecretStr(decrypt_secret(secret_row.secret_ciphertext))
    else:
        data["api_key"] = env.api_key
    return AssistantSettings(**data)


async def _secret_source(session: AsyncSession) -> Literal["database", "environment", "none"]:
    rows = await _load_rows(session)
    secret_row = rows.get(ASSISTANT_SECRET_KEY)
    if secret_row is not None and secret_row.secret_ciphertext:
        return "database"
    return "environment" if settings.deepseek_api_key.get_secret_value() else "none"


async def _load_updated_at(session: AsyncSession) -> datetime | None:
    result = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == ASSISTANT_GROUP)
    )
    return result.scalar_one_or_none()


async def get_assistant_settings_view(session: AsyncSession) -> AssistantSettingsView:
    config = await get_assistant_settings(session)
    return AssistantSettingsView(
        enabled=config.enabled,
        base_url=config.base_url,
        model=config.model,
        timeout_seconds=config.timeout_seconds,
        free_daily_limit=config.free_daily_limit,
        pro_daily_limit=config.pro_daily_limit,
        free_daily_points=config.free_daily_points,
        api_key_set=bool(config.secret_value),
        api_key_source=await _secret_source(session),
        configured=bool(config.base_url and config.model and config.secret_value),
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
        group_name=ASSISTANT_GROUP,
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


async def save_assistant_settings(
    session: AsyncSession,
    update: AssistantSettingsUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[AssistantSettingsView, AssistantSettingsView]:
    before = await get_assistant_settings_view(session)
    values: dict[str, Any] = {
        "enabled": update.enabled,
        "base_url": update.base_url,
        "model": update.model,
        "timeout_seconds": update.timeout_seconds,
        "free_daily_limit": update.free_daily_limit,
        "pro_daily_limit": update.pro_daily_limit,
        "free_daily_points": update.free_daily_points,
    }
    for field, key in ASSISTANT_FIELD_KEYS.items():
        await _upsert(
            session,
            key=key,
            value=values[field],
            secret_ciphertext=None,
            is_secret=False,
            updated_by=updated_by,
        )

    if update.api_key:
        secret = update.api_key
    else:
        rows = await _load_rows(session)
        stored = rows.get(ASSISTANT_SECRET_KEY)
        secret = (
            ""
            if stored is not None and stored.secret_ciphertext
            else settings.deepseek_api_key.get_secret_value()
        )
    if secret:
        await _upsert(
            session,
            key=ASSISTANT_SECRET_KEY,
            value=None,
            secret_ciphertext=encrypt_secret(secret),
            is_secret=True,
            updated_by=updated_by,
        )

    await session.flush()
    after = await get_assistant_settings_view(session)
    return after, before


def update_from_settings(config: AssistantSettings) -> AssistantSettingsUpdate:
    return AssistantSettingsUpdate(
        enabled=config.enabled,
        base_url=config.base_url,
        model=config.model,
        timeout_seconds=config.timeout_seconds,
        free_daily_limit=config.free_daily_limit,
        pro_daily_limit=config.pro_daily_limit,
        free_daily_points=config.free_daily_points,
        api_key=config.secret_value or None,
    )


async def ensure_assistant_settings_seeded(session: AsyncSession) -> bool:
    rows = await _load_rows(session)
    if rows:
        return False
    env = _env_settings()
    if not env.ready:
        return False
    await save_assistant_settings(session, update_from_settings(env), updated_by=None)
    return True


async def _fetch_models(config: AssistantSettings) -> tuple[Any, float]:
    api_key = config.secret_value
    if not config.base_url or not api_key:
        raise ValueError("请先保存 AI 服务地址和 API Key")
    started = time.perf_counter()
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=config.timeout_seconds, trust_env=False) as client:
            response = await client.get(f"{config.base_url.rstrip('/')}/models", headers=headers)
            response.raise_for_status()
            payload = response.json()
    finally:
        elapsed = round((time.perf_counter() - started) * 1000, 1)
    return payload, elapsed


async def probe_assistant(config: AssistantSettings) -> AssistantProbeResult:
    payload, elapsed = await _fetch_models(config)
    data = payload.get("data") if isinstance(payload, dict) else None
    model_count = len(data) if isinstance(data, list) else 0
    return AssistantProbeResult(model_count=model_count, latency_ms=elapsed)


async def list_assistant_models(config: AssistantSettings) -> AssistantModelList:
    payload, elapsed = await _fetch_models(config)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("AI 服务未返回可用模型")
    options: list[AssistantModelOption] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        name = str(item.get("name") or "").strip()
        options.append(AssistantModelOption(id=model_id, name=name or model_id))
    if not options:
        raise ValueError("AI 服务未返回可用模型")
    return AssistantModelList(models=options, latency_ms=elapsed)
