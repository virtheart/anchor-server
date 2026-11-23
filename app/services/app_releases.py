"""App 安装包版本管理。

安装包存放在私有对象存储的 `releases/{platform}/` 下，管理端上传与发布，
官网下载由后端流式转发，不暴露对象存储地址。
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_release import RELEASE_PLATFORMS, AppRelease
from app.services import s3_media
from app.services.storage import require_storage
from app.services.storage_settings import StorageSettings

# 安装包通常 100~300MB，单独放宽，不复用附件/头像上限。
RELEASE_MAX_BYTES = 1024 * 1024 * 1024

_PLATFORM_SUFFIX = {"android": ".apk", "ios": ".ipa"}
_PLATFORM_CONTENT_TYPE = {
    "android": "application/vnd.android.package-archive",
    "ios": "application/octet-stream",
}
_VERSION_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

DIRECT_UPLOAD_EXPIRES_SECONDS = 1800


def _bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)


def _validate_target(
    platform: str, version_name: str, build_number: int, file_name: str
) -> tuple[str, str, str, str]:
    """校验平台、版本、后缀，返回 (platform, version_name, file_name, suffix)。"""
    platform, file_name, suffix = _validate_platform_file(platform, file_name)

    version_name = (version_name or "").strip()
    if not _VERSION_PATTERN.fullmatch(version_name):
        raise _bad_request("版本号格式不正确，例如 1.4.0")
    if build_number <= 0:
        raise _bad_request("构建号必须为正整数")
    return platform, version_name, file_name, suffix


def _validate_platform_file(platform: str, file_name: str) -> tuple[str, str, str]:
    """只校验平台与文件后缀；版本号留空（待解析）时复用。"""
    platform = (platform or "").strip().lower()
    if platform not in RELEASE_PLATFORMS:
        raise _bad_request("平台只能是 android 或 ios")
    file_name = Path(file_name or "").name
    suffix = Path(file_name).suffix.lower()
    if suffix != _PLATFORM_SUFFIX[platform]:
        label = (
            "Android 版本请上传 .apk 文件"
            if platform == "android"
            else "iOS 版本请上传 .ipa 文件"
        )
        raise _bad_request(label)
    return platform, file_name, suffix


def _release_key(
    config: StorageSettings, platform: str, version_name: str, build_number: int, suffix: str
) -> str:
    return config.key(
        f"releases/{platform}/{version_name}-{build_number}-{uuid4().hex[:8]}{suffix}"
    )


def _pending_release_key(config: StorageSettings, platform: str, suffix: str) -> str:
    """版本号待解析时先落到临时键，complete 阶段确认后再落库。"""
    return config.key(f"releases/{platform}/pending-{uuid4().hex[:16]}{suffix}")


def prepare_direct_upload(
    config: StorageSettings,
    *,
    platform: str,
    version_name: str | None,
    build_number: int | None,
    file_name: str,
    size_bytes: int,
    sha256: str,
) -> dict[str, object]:
    """为浏览器直传生成预签名 PUT 地址，返回地址与必须携带的请求头。"""
    require_storage(config)
    platform, file_name, suffix = _validate_platform_file(platform, file_name)
    resolved_version = (version_name or "").strip()
    has_version = bool(resolved_version) and bool(build_number and build_number > 0)
    if has_version and not _VERSION_PATTERN.fullmatch(resolved_version):
        raise _bad_request("版本号格式不正确，例如 1.4.0")
    if size_bytes <= 0:
        raise _bad_request("安装包内容为空")
    if size_bytes > RELEASE_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"安装包不能超过 {RELEASE_MAX_BYTES // (1024 * 1024)} MB",
        )
    sha256 = (sha256 or "").strip().lower()
    if not _SHA256_PATTERN.fullmatch(sha256):
        raise _bad_request("SHA256 校验值格式不正确")

    content_type = _PLATFORM_CONTENT_TYPE[platform]
    storage_key = (
        _release_key(config, platform, resolved_version, int(build_number), suffix)
        if has_version
        else _pending_release_key(config, platform, suffix)
    )
    try:
        upload_url = s3_media.presign_put_url(
            config,
            storage_key,
            content_type=content_type,
            metadata={"sha256": sha256},
            expires_in=DIRECT_UPLOAD_EXPIRES_SECONDS,
        )
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="生成上传地址失败，请检查对象存储地址是否为公网可访问",
        ) from exc

    return {
        "storage_key": storage_key,
        "upload_url": upload_url,
        "method": "PUT",
        "headers": {"Content-Type": content_type, "x-amz-meta-sha256": sha256},
        "expires_in": DIRECT_UPLOAD_EXPIRES_SECONDS,
        "file_name": file_name,
        "size_bytes": size_bytes,
    }


async def _resolve_version_from_storage(
    config: StorageSettings, storage_key: str, platform: str, file_name: str
) -> tuple[str, int]:
    """从对象存储读取已上传安装包，解析出版本号与构建号。"""
    from app.services import package_metadata

    suffix = Path(file_name).suffix.lower() or _PLATFORM_SUFFIX.get(platform, ".apk")
    tmp = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
    try:
        async for chunk in s3_media.iter_object(config, storage_key):
            tmp.write(chunk)
        metadata = package_metadata.parse_stream(
            tmp, f"package{suffix}", platform
        )
    except package_metadata.PackageMetadataError as exc:
        raise _bad_request(f"无法从安装包解析版本号（{exc}），请手动填写") from exc
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="读取安装包失败，请稍后重试"
        ) from exc
    finally:
        tmp.close()
    version_name = (metadata.version_name or "").strip()
    if not version_name or not metadata.build_number:
        raise _bad_request("未能从安装包解析出版本号，请手动填写")
    return version_name, metadata.build_number


async def complete_direct_upload(
    db: AsyncSession,
    config: StorageSettings,
    *,
    storage_key: str,
    platform: str,
    version_name: str | None,
    build_number: int | None,
    file_name: str,
    release_notes: str | None,
    size_bytes: int,
    sha256: str,
    admin_user_id: UUID | None,
    published: bool,
) -> AppRelease:
    """直传完成后核对对象大小与 SHA256；版本留空则从包内解析，再落库。"""
    require_storage(config)
    platform, file_name, suffix = _validate_platform_file(platform, file_name)
    expected_prefix = f"{config.key('releases')}/" if config.key_prefix else "releases/"
    if not storage_key.startswith(expected_prefix) or not storage_key.endswith(suffix):
        raise _bad_request("存储路径不合法")

    try:
        meta = await s3_media.head_object(config, storage_key)
    except s3_media.ObjectNotFound as exc:
        raise _bad_request("安装包尚未上传成功，请重新上传") from exc
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="安装包校验失败，请稍后重试"
        ) from exc

    if int(meta.get("content_length") or 0) != size_bytes:
        raise _bad_request("安装包大小与上传记录不一致，请重新上传")
    remote_sha = str((meta.get("metadata") or {}).get("sha256") or "").lower()
    if remote_sha and remote_sha != sha256.strip().lower():
        raise _bad_request("安装包 SHA256 校验不一致，请重新上传")

    needs_parse = not (version_name or "").strip() or not (build_number and build_number > 0)
    if needs_parse:
        try:
            version_name, build_number = await _resolve_version_from_storage(
                config, storage_key, platform, file_name
            )
            platform, version_name, file_name, suffix = _validate_target(
                platform, version_name, int(build_number), file_name
            )
        except Exception:
            # 解析或校验失败时清掉尚未落库的临时对象，避免留孤儿文件。
            try:
                await s3_media.delete_object(config, storage_key)
            except s3_media.ObjectStorageError:
                pass
            raise
    else:
        platform, version_name, file_name, suffix = _validate_target(
            platform, version_name, int(build_number), file_name
        )

    return await _persist_release(
        db,
        config,
        platform=platform,
        version_name=version_name,
        build_number=build_number,
        file_name=file_name,
        suffix=suffix,
        storage_key=storage_key,
        size_bytes=size_bytes,
        sha256=sha256.strip().lower(),
        release_notes=release_notes,
        admin_user_id=admin_user_id,
        published=published,
    )


async def _persist_release(
    db: AsyncSession,
    config: StorageSettings,
    *,
    platform: str,
    version_name: str,
    build_number: int,
    file_name: str,
    suffix: str,
    storage_key: str,
    size_bytes: int,
    sha256: str,
    release_notes: str | None,
    admin_user_id: UUID | None,
    published: bool,
) -> AppRelease:
    now = datetime.now(UTC)
    release = AppRelease(
        platform=platform,
        version_name=version_name,
        build_number=build_number,
        file_name=file_name or f"hostbox-{version_name}{suffix}",
        storage_key=storage_key,
        content_type=_PLATFORM_CONTENT_TYPE[platform],
        size_bytes=size_bytes,
        sha256=sha256,
        release_notes=release_notes or None,
        published=published,
        published_at=now if published else None,
        created_by=admin_user_id,
    )
    db.add(release)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await s3_media.delete_object(config, storage_key)
        except s3_media.ObjectStorageError:
            pass
        raise
    await db.refresh(release)
    return release


def release_download_path(platform: str = "android") -> str:
    return f"/api/public/app/releases/latest/download?platform={platform}"


async def latest_release(db: AsyncSession, platform: str = "android") -> AppRelease | None:
    stmt = (
        select(AppRelease)
        .where(AppRelease.platform == platform, AppRelease.published.is_(True))
        .order_by(AppRelease.created_at.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_releases(
    db: AsyncSession, *, platform: str | None = None, limit: int = 50, offset: int = 0
) -> list[AppRelease]:
    stmt = select(AppRelease).order_by(AppRelease.created_at.desc())
    if platform:
        stmt = stmt.where(AppRelease.platform == platform)
    stmt = stmt.offset(offset).limit(limit)
    return list((await db.execute(stmt)).scalars())


async def create_release(
    db: AsyncSession,
    config: StorageSettings,
    *,
    platform: str,
    version_name: str,
    build_number: int,
    release_notes: str | None,
    upload: UploadFile,
    admin_user_id: UUID | None,
    published: bool,
) -> AppRelease:
    require_storage(config)

    platform, version_name, file_name, suffix = _validate_target(
        platform, version_name, build_number, upload.filename or ""
    )

    await upload.seek(0)
    digest = hashlib.sha256()
    size = 0
    while chunk := await upload.read(1024 * 1024):
        size += len(chunk)
        if size > RELEASE_MAX_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"安装包不能超过 {RELEASE_MAX_BYTES // (1024 * 1024)} MB",
            )
        digest.update(chunk)
    if size == 0:
        raise _bad_request("安装包内容为空")

    await upload.seek(0)
    storage_key = _release_key(config, platform, version_name, build_number, suffix)
    try:
        await s3_media.upload_fileobj(
            config,
            storage_key,
            upload.file,
            content_type=_PLATFORM_CONTENT_TYPE[platform],
        )
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="安装包上传失败，请稍后重试"
        ) from exc

    return await _persist_release(
        db,
        config,
        platform=platform,
        version_name=version_name,
        build_number=build_number,
        file_name=file_name,
        suffix=suffix,
        storage_key=storage_key,
        size_bytes=size,
        sha256=digest.hexdigest(),
        release_notes=release_notes,
        admin_user_id=admin_user_id,
        published=published,
    )


async def update_release(
    db: AsyncSession,
    release: AppRelease,
    *,
    published: bool | None = None,
    release_notes: str | None = None,
    notes_provided: bool = False,
) -> AppRelease:
    if published is not None and published != release.published:
        release.published = published
        release.published_at = datetime.now(UTC) if published else None
    if notes_provided:
        release.release_notes = release_notes or None
    await db.commit()
    await db.refresh(release)
    return release


async def delete_release(
    db: AsyncSession, config: StorageSettings, release: AppRelease
) -> None:
    try:
        await s3_media.delete_object(config, release.storage_key)
    except s3_media.ObjectNotFound:
        pass
    except s3_media.ObjectStorageError:
        # 对象存储暂不可用时仍允许清理数据库记录，避免列表被卡住。
        pass
    await db.delete(release)
    await db.commit()
