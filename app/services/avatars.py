"""用户头像对象存储。

头像是私有桶中的固定对象 `{prefix}/avatars/{user_id}/avatar`，
读取时由 API 校验后 307 跳转到短时签名 URL，不生成永久公开地址。
"""

from __future__ import annotations

import uuid
from uuid import UUID

from fastapi import HTTPException, UploadFile, status

from app.core.config import settings
from app.services import s3_media
from app.services.storage import require_storage
from app.services.storage_settings import StorageSettings


def avatar_object_key(config: StorageSettings, user_id: UUID) -> str:
    return config.key(f"avatars/{user_id}/avatar")


def avatar_url_for(user_id: UUID) -> str:
    return f"{settings.api_prefix}/app/avatars/{user_id}?v={uuid.uuid4().hex[:12]}"


def _sniff_image(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


async def save_avatar(config: StorageSettings, user_id: UUID, upload: UploadFile) -> None:
    require_storage(config)
    limit = config.avatar_max_bytes
    buffer = bytearray()
    while chunk := await upload.read(256 * 1024):
        buffer.extend(chunk)
        if len(buffer) > limit:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"头像不能超过 {limit // (1024 * 1024)} MB",
            )
    if not buffer:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="头像内容为空")

    sniffed = _sniff_image(bytes(buffer))
    if sniffed is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="仅支持 JPG / PNG / WebP 图片",
        )
    content_type, _ = sniffed
    try:
        await s3_media.put_object(
            config,
            avatar_object_key(config, user_id),
            bytes(buffer),
            content_type=content_type,
            cache_control="private, max-age=3600",
        )
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="头像上传失败，请稍后重试"
        ) from exc


async def avatar_signed_url(config: StorageSettings, user_id: UUID) -> str | None:
    require_storage(config)
    key = avatar_object_key(config, user_id)
    try:
        if not await s3_media.object_exists(config, key):
            return None
        return s3_media.presigned_get_url(config, key)
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="头像读取失败，请稍后重试"
        ) from exc
