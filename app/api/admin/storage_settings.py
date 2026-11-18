from __future__ import annotations

import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.services import s3_media
from app.services.audit import record_audit
from app.services.storage_settings import (
    StorageSettingsUpdate,
    StorageSettingsView,
    get_storage_settings,
    get_storage_settings_view,
    save_storage_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


class StorageTestResponse(BaseModel):
    status: Literal["ok"]
    message: str
    bucket: str
    signed_url_ttl_seconds: int
    bucket_private: bool | None
    latency_ms: float


def _ensure_config_role(auth: AdminAuth) -> None:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")


@router.get("/storage", response_model=StorageSettingsView)
async def read_storage_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> StorageSettingsView:
    return await get_storage_settings_view(db)


@router.put("/storage", response_model=StorageSettingsView)
async def update_storage_settings(
    payload: StorageSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> StorageSettingsView:
    _ensure_config_role(auth)
    after, before = await save_storage_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.storage.updated",
        target_type="app_settings",
        target_id="storage",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after


@router.post("/storage/test", response_model=StorageTestResponse)
async def test_storage_settings(
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> StorageTestResponse:
    _ensure_config_role(auth)
    config = await get_storage_settings(db)
    if not config.ready:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="请先保存完整的对象存储配置"
        )

    started = time.perf_counter()
    probe_key = config.key(f"_healthchecks/{secrets.token_hex(8)}.txt")
    uploaded = False
    try:
        await s3_media.ping_bucket(config)
        await s3_media.put_object(
            config, probe_key, b"anchor storage probe", content_type="text/plain"
        )
        uploaded = True
        s3_media.presigned_get_url(config, probe_key)
    except s3_media.ObjectStorageNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="对象存储配置不完整"
        ) from exc
    except s3_media.ObjectStorageError as exc:
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="settings.storage.test_failed",
            target_type="storage",
            target_id=config.bucket,
            after={"bucket": config.bucket, "error": str(exc)[:300]},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"对象存储连接失败：{exc}",
        ) from exc
    finally:
        if uploaded:
            await s3_media.delete_object(config, probe_key)

    private = await s3_media.bucket_is_private(config)
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.storage.tested",
        target_type="storage",
        target_id=config.bucket,
        after={"bucket": config.bucket, "bucket_private": private},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    message = "对象存储读写与签名链接正常"
    if private is False:
        message = "对象存储读写正常，但存储桶当前允许公开访问，请改为私有桶"
    return StorageTestResponse(
        status="ok",
        message=message,
        bucket=config.bucket,
        signed_url_ttl_seconds=config.signed_url_ttl_seconds,
        bucket_private=private,
        latency_ms=elapsed,
    )
