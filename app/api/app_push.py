from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.models.push import AppDeviceToken
from app.services.getui_settings import get_getui_settings

router = APIRouter(prefix="/app/push", tags=["app-push"])


class PushConfigOut(BaseModel):
    enabled: bool
    app_id: str | None
    app_key: str | None
    app_secret: str | None
    xiaomi_channel_id: str | None


class DeviceRegisterIn(BaseModel):
    client_id: str = Field(min_length=8, max_length=160)
    platform: Literal["android", "ios"]
    device_name: str | None = Field(default=None, max_length=120)
    push_enabled: bool = True

    @field_validator("client_id")
    @classmethod
    def strip_client_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("client_id 不能为空")
        return value

    @field_validator("device_name")
    @classmethod
    def strip_device_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()[:120] or None


class DeviceOut(BaseModel):
    client_id: str
    platform: str
    push_enabled: bool


@router.get("/config", response_model=PushConfigOut)
async def read_push_config(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PushConfigOut:
    settings = await get_getui_settings(db)
    if not settings.configured:
        return PushConfigOut(
            enabled=False,
            app_id=None,
            app_key=None,
            app_secret=None,
            xiaomi_channel_id=None,
        )
    return PushConfigOut(
        enabled=True,
        app_id=settings.app_id,
        app_key=settings.app_key,
        app_secret=settings.app_secret,
        xiaomi_channel_id=settings.xiaomi_channel_id,
    )


@router.post("/devices", response_model=DeviceOut)
async def register_device(
    payload: DeviceRegisterIn,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> DeviceOut:
    statement = pg_insert(AppDeviceToken).values(
        app_user_id=auth.user.id,
        provider="getui",
        client_id=payload.client_id,
        platform=payload.platform,
        device_name=payload.device_name,
        push_enabled=payload.push_enabled,
    )
    statement = statement.on_conflict_do_update(
        constraint="uq_app_device_tokens_client_id",
        set_={
            "app_user_id": statement.excluded.app_user_id,
            "provider": statement.excluded.provider,
            "platform": statement.excluded.platform,
            "device_name": statement.excluded.device_name,
            "push_enabled": statement.excluded.push_enabled,
            "last_seen_at": func.now(),
            "updated_at": func.now(),
        },
    )
    await db.execute(statement)
    await db.commit()
    return DeviceOut(
        client_id=payload.client_id,
        platform=payload.platform,
        push_enabled=payload.push_enabled,
    )


@router.delete("/devices/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unregister_device(
    client_id: str,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await db.execute(
        delete(AppDeviceToken).where(
            AppDeviceToken.client_id == client_id,
            AppDeviceToken.app_user_id == auth.user.id,
        )
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
