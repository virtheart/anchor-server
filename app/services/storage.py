"""附件本地存储。

先用本地目录承载上传；接口层只依赖 [SavedUpload]，后续换 S3 时
只需替换 [save_upload] / [delete_file] / [file_path] 的实现。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import anyio
from fastapi import HTTPException, UploadFile, status

from app.core.config import settings

_SAFE_EXT = re.compile(r"^[A-Za-z0-9]{1,10}$")
_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


@dataclass(slots=True)
class SavedUpload:
    original_name: str
    stored_name: str
    storage_key: str
    content_type: str
    size_bytes: int


def upload_root() -> Path:
    return Path(settings.upload_dir).resolve()


def file_path(storage_key: str) -> Path:
    root = upload_root()
    path = (root / storage_key).resolve()
    if root not in path.parents:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")
    return path


def _clean_name(name: str | None) -> str:
    if not name:
        return "attachment"
    base = _UNSAFE_NAME.sub("", name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()
    return (base or "attachment")[:255]


def _extension(name: str) -> str:
    suffix = Path(name).suffix.lstrip(".")
    return suffix.lower() if _SAFE_EXT.fullmatch(suffix) else ""


async def save_upload(upload: UploadFile) -> SavedUpload:
    original = _clean_name(upload.filename)
    limit = settings.upload_max_bytes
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
    key = f"{now:%Y/%m}/{stored}"
    target = upload_root() / key
    await anyio.to_thread.run_sync(target.parent.mkdir, 0o755, True, True)
    await anyio.to_thread.run_sync(target.write_bytes, bytes(buffer))
    await anyio.to_thread.run_sync(target.chmod, 0o600)
    return SavedUpload(
        original_name=original,
        stored_name=stored,
        storage_key=key,
        content_type=(upload.content_type or "application/octet-stream")[:120],
        size_bytes=len(buffer),
    )


async def delete_file(storage_key: str) -> None:
    try:
        path = file_path(storage_key)
    except HTTPException:
        return
    await anyio.to_thread.run_sync(lambda: path.unlink(missing_ok=True))
