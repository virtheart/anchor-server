from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator


class AppUserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    phone: str | None
    email: str | None
    display_name: str
    avatar_url: str | None
    status: str
    cohort: str
    last_login_at: datetime | None
    registration_ip: str | None
    created_at: datetime

    @field_validator("cohort", mode="before")
    @classmethod
    def _default_cohort(cls, value: str | None) -> str:
        # 新建用户尚未 flush 时列默认值还没落到实例上，按普通用户返回。
        return value or "standard"

    @field_validator("registration_ip", mode="before")
    @classmethod
    def stringify_registration_ip(cls, value: Any) -> str | None:
        return str(value) if value is not None else None


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    refresh_token: str
    refresh_expires_in: int
    user: AppUserOut
    is_new_user: bool = False
