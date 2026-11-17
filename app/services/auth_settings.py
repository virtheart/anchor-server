import re
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.settings import AppSetting

AUTH_GROUP = "auth"
_KEY_PREFIX = "auth."

PASSWORD_MIN_FLOOR = 8
PASSWORD_MAX_CEILING = 24


class AppPasswordPolicyError(ValueError):
    """App 密码不符合后台配置的策略。"""


class AuthPolicy(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sms_login_enabled: bool = True
    sms_reset_enabled: bool = True
    password_min_length: int = Field(default=12, ge=PASSWORD_MIN_FLOOR, le=PASSWORD_MAX_CEILING)
    password_max_length: int = Field(default=24, ge=PASSWORD_MIN_FLOOR, le=PASSWORD_MAX_CEILING)
    password_require_letter: bool = True
    password_require_digit: bool = True
    password_require_symbol: bool = False

    @model_validator(mode="after")
    def check_range(self) -> "AuthPolicy":
        if self.password_min_length > self.password_max_length:
            raise ValueError("密码最小长度不能大于最大长度")
        return self


class AuthPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sms_login_enabled: bool
    sms_reset_enabled: bool
    password_min_length: int = Field(ge=PASSWORD_MIN_FLOOR, le=PASSWORD_MAX_CEILING)
    password_max_length: int = Field(ge=PASSWORD_MIN_FLOOR, le=PASSWORD_MAX_CEILING)
    password_require_letter: bool
    password_require_digit: bool
    password_require_symbol: bool

    @model_validator(mode="after")
    def check_range(self) -> "AuthPolicyUpdate":
        if self.password_min_length > self.password_max_length:
            raise ValueError("密码最小长度不能大于最大长度")
        return self


class AuthPolicyView(AuthPolicy):
    updated_at: datetime | None


async def get_auth_policy(session: AsyncSession) -> AuthPolicy:
    result = await session.execute(select(AppSetting).where(AppSetting.group_name == AUTH_GROUP))
    rows = {row.key: row.value for row in result.scalars()}
    data: dict[str, Any] = {}
    for field in AuthPolicy.model_fields:
        value = rows.get(f"{_KEY_PREFIX}{field}")
        if value is not None:
            data[field] = value
    return AuthPolicy(**data)


async def get_auth_policy_view(session: AsyncSession) -> AuthPolicyView:
    policy = await get_auth_policy(session)
    updated_at = await session.execute(
        select(func.max(AppSetting.updated_at)).where(AppSetting.group_name == AUTH_GROUP)
    )
    return AuthPolicyView(**policy.model_dump(), updated_at=updated_at.scalar_one_or_none())


async def _upsert(session: AsyncSession, *, key: str, value: Any, updated_by: UUID | None) -> None:
    statement = pg_insert(AppSetting).values(
        key=key,
        group_name=AUTH_GROUP,
        value=value,
        secret_ciphertext=None,
        is_secret=False,
        updated_by=updated_by,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[AppSetting.key],
        set_={
            "value": statement.excluded.value,
            "secret_ciphertext": None,
            "is_secret": False,
            "updated_by": statement.excluded.updated_by,
            "updated_at": func.now(),
        },
    )
    await session.execute(statement)


async def save_auth_policy(
    session: AsyncSession,
    update: AuthPolicyUpdate,
    *,
    updated_by: UUID | None,
) -> tuple[AuthPolicyView, AuthPolicyView]:
    before = await get_auth_policy_view(session)
    validated = AuthPolicy(**update.model_dump())
    for field, value in validated.model_dump().items():
        await _upsert(session, key=f"{_KEY_PREFIX}{field}", value=value, updated_by=updated_by)
    await session.flush()
    return await get_auth_policy_view(session), before


def validate_app_password(password: str, policy: AuthPolicy) -> None:
    """按后台策略校验 App 密码；与后台管理员密码策略相互独立。"""
    length = len(password)
    if length < policy.password_min_length or length > policy.password_max_length:
        raise AppPasswordPolicyError(
            f"密码长度需为 {policy.password_min_length}–{policy.password_max_length} 位"
        )

    missing: list[str] = []
    if policy.password_require_letter and not re.search(r"[A-Za-z]", password):
        missing.append("字母")
    if policy.password_require_digit and not re.search(r"\d", password):
        missing.append("数字")
    if policy.password_require_symbol and not re.search(r"[^A-Za-z0-9]", password):
        missing.append("符号")
    if missing:
        raise AppPasswordPolicyError(f"密码需包含{'、'.join(missing)}")
