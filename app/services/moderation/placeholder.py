"""审核占位图：无头像用户改昵称时 `mainImages` 必选，用它占位。

多模态接口要求 `mainContent` 与 `mainImages` 同时存在，空数组会被直接拒绝。
动态生成一张纯色 PNG 上传到对象存储，比在仓库里塞二进制文件更好维护
（尺寸、颜色都能改，也不让 git 里多一个不可读的 blob）。
"""

from __future__ import annotations

import struct
import zlib
from uuid import UUID

from app.services import s3_media
from app.services.storage_settings import StorageSettings

PLACEHOLDER_SIZE = 256
PLACEHOLDER_RGB = (229, 231, 235)


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def build_png(size: int = PLACEHOLDER_SIZE, rgb: tuple[int, int, int] = PLACEHOLDER_RGB) -> bytes:
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * size
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(row * size, 9))
        + _chunk(b"IEND", b"")
    )


def placeholder_key(config: StorageSettings) -> str:
    return config.key("system/moderation-placeholder.png")


async def ensure_placeholder(config: StorageSettings) -> str:
    """确保占位图存在，返回对象 key。已存在就不重复上传。"""
    key = placeholder_key(config)
    if await s3_media.object_exists(config, key):
        return key
    await s3_media.put_object(
        config,
        key,
        build_png(),
        content_type="image/png",
        cache_control="public, max-age=31536000, immutable",
    )
    return key


async def placeholder_url(config: StorageSettings, user_id: UUID) -> str:
    """占位图的签名地址。签名 URL 与用户无关，user_id 只用于日志定位。"""
    key = await ensure_placeholder(config)
    return s3_media.presigned_get_url(config, key)
