"""用户头像本地存储。

一张头像一个文件：`{upload_dir}/avatars/{user_id}.{ext}`。
头像 URL 带随机版本号用于客户端缓存失效，文件本身按用户覆盖。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from uuid import UUID

import anyio
from fastapi import HTTPException, UploadFile, status

from app.core.config import settings


def avatar_dir() -> Path:
    return Path(settings.upload_dir).resolve() / "avatars"


def avatar_path(user_id: UUID) -> Path | None:
    matches = sorted(avatar_dir().glob(f"{user_id}.*"))
    return matches[0] if matches else None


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


async def save_avatar(user_id: UUID, upload: UploadFile) -> None:
    limit = settings.avatar_max_bytes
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
    _, ext = sniffed

    directory = avatar_dir()
    await anyio.to_thread.run_sync(directory.mkdir, 0o755, True, True)
    target = directory / f"{user_id}.{ext}"
    stale = [path for path in directory.glob(f"{user_id}.*") if path != target]
    await anyio.to_thread.run_sync(target.write_bytes, bytes(buffer))
    await anyio.to_thread.run_sync(target.chmod, 0o600)
    for path in stale:
        await anyio.to_thread.run_sync(path.unlink)
