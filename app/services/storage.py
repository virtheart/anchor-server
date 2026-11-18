"""对象存储附件。

所有文件写入私有 S3 兼容对象存储；接口只依赖 [SavedUpload] 与存储键，
下载由后端鉴权后流式转发，不暴露长期公开地址。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException, UploadFile, status
from structlog import get_logger

from app.services import s3_media
from app.services.storage_settings import StorageSettings

logger = get_logger(__name__)

_SAFE_EXT = re.compile(r"^[A-Za-z0-9]{1,10}$")
_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


@dataclass(slots=True)
class SavedUpload:
    original_name: str
    stored_name: str
    storage_key: str
    content_type: str
    size_bytes: int


def _clean_name(name: str | None) -> str:
    if not name:
        return "attachment"
    base = _UNSAFE_NAME.sub("", name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()
    return (base or "attachment")[:255]


def _extension(name: str) -> str:
    suffix = Path(name).suffix.lstrip(".")
    return suffix.lower() if _SAFE_EXT.fullmatch(suffix) else ""


def require_storage(config: StorageSettings) -> None:
    if not config.ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="对象存储未配置，请联系管理员",
        )


async def save_upload(config: StorageSettings, upload: UploadFile) -> SavedUpload:
    require_storage(config)
    original = _clean_name(upload.filename)
    limit = config.upload_max_bytes
    buffer = bytearray()
    while chunk := await upload.read(1024 * 512):
        buffer.extend(chunk)
        if len(buffer) > limit:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"附件不能超过 {limit // (1024 * 1024)} MB",
            )
    if not buffer:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="附件内容为空"
        )

    now = datetime.now(UTC)
    ext = _extension(original)
    stored = f"{uuid.uuid4().hex}{'.' + ext if ext else ''}"
    key = config.key(f"attachments/{now:%Y/%m}/{stored}")
    try:
        await s3_media.put_object(
            config,
            key,
            bytes(buffer),
            content_type=(upload.content_type or "application/octet-stream")[:120],
        )
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="附件上传失败，请稍后重试"
        ) from exc
    return SavedUpload(
        original_name=original,
        stored_name=stored,
        storage_key=key,
        content_type=(upload.content_type or "application/octet-stream")[:120],
        size_bytes=len(buffer),
    )


async def delete_file(config: StorageSettings, storage_key: str) -> None:
    if not config.ready:
        return
    try:
        await s3_media.delete_object(config, storage_key)
    except s3_media.ObjectStorageError:
        logger.warning("对象存储删除失败", key=storage_key)


async def iter_file(config: StorageSettings, storage_key: str) -> AsyncIterator[bytes]:
    require_storage(config)
    try:
        async for chunk in s3_media.iter_object(config, storage_key):
            yield chunk
    except s3_media.ObjectNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="附件文件已丢失"
        ) from exc
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="附件读取失败，请稍后重试"
        ) from exc


async def file_exists(config: StorageSettings, storage_key: str) -> bool:
    require_storage(config)
    try:
        return await s3_media.object_exists(config, storage_key)
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="附件读取失败，请稍后重试"
        ) from exc
