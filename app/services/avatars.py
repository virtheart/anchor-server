"""用户头像对象存储。

头像是私有桶中的对象，读取时由 API 从对象存储流式转发，不生成公开地址，
也不依赖签名链接是否可达（私有桶 / 内网 endpoint / HTTP 场景下手机端经常加载失败）。

**版本化 key**：`{prefix}/avatars/{user_id}/{version}`。
版本化之前是固定 key `{prefix}/avatars/{user_id}/avatar`，上传即覆盖同一对象，
旧图在物理上被删除 —— 那样「审核期间显示旧头像」根本无法实现。
老用户 `avatar_version` 为空，读取时回落到旧 key，不做数据迁移。
"""

from __future__ import annotations

import hashlib
import uuid
from uuid import UUID

from fastapi import HTTPException, UploadFile, status

from app.core.config import settings
from app.services import s3_media
from app.services.storage import require_storage
from app.services.storage_settings import StorageSettings

# 版本号固定 32 位 hex，路由按这个格式校验后再拼 key（防目录穿越）。
AVATAR_VERSION_PATTERN = r"^[0-9a-f]{32}$"


def new_avatar_version() -> str:
    return uuid.uuid4().hex


def avatar_object_key(config: StorageSettings, user_id: UUID, version: str) -> str:
    return config.key(f"avatars/{user_id}/{version}")


def legacy_avatar_object_key(config: StorageSettings, user_id: UUID) -> str:
    """版本化之前的老对象。只在 avatar_version 为空时读，不写入。"""
    return config.key(f"avatars/{user_id}/avatar")


def avatar_url_for(user_id: UUID, version: str) -> str:
    return f"{settings.api_prefix}/app/avatars/{user_id}?v={version}"


def _sniff_image(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


async def save_avatar(
    config: StorageSettings, user_id: UUID, upload: UploadFile
) -> tuple[str, str, int]:
    """把上传的头像写到新的版本化 key，**不**改动 app_users。

    返回 (version, sha256, size)。是否生效由调用方决定：
    直接生效就写 `avatar_version`，走审核就当审核单的 payload。
    """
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
    payload = bytes(buffer)
    version = new_avatar_version()
    try:
        await s3_media.put_object(
            config,
            avatar_object_key(config, user_id, version),
            payload,
            content_type=content_type,
            cache_control="private, max-age=31536000, immutable",
        )
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="头像上传失败，请稍后重试"
        ) from exc
    return version, hashlib.sha256(payload).hexdigest(), len(payload)
