"""公开的 App 下载接口（官网 / 下载页使用，无需登录）。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from app.core.db import SessionLocal, get_session
from app.models.app_release import AppRelease
from app.services import app_releases, s3_media
from app.services.storage_settings import get_storage_settings

logger = get_logger(__name__)

router = APIRouter(prefix="/public/app", tags=["public-app"])

_IOS_PENDING_MESSAGE = "iOS 版本待发布"


class LatestReleaseOut(BaseModel):
    platform: str
    available: bool
    version_label: str | None = None
    version_name: str | None = None
    build_number: int | None = None
    file_name: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    release_notes: str | None = None
    published_at: datetime | None = None
    download_url: str | None = None
    message: str | None = None


@router.get("/releases/latest", response_model=LatestReleaseOut)
async def latest_release(
    db: Annotated[AsyncSession, Depends(get_session)],
    platform: Literal["android", "ios"] = Query(default="android"),
) -> LatestReleaseOut:
    if platform == "ios":
        return LatestReleaseOut(
            platform="ios", available=False, message=_IOS_PENDING_MESSAGE
        )
    release = await app_releases.latest_release(db, platform)
    if release is None:
        return LatestReleaseOut(
            platform=platform, available=False, message="安装包即将发布"
        )
    return LatestReleaseOut(
        platform=platform,
        available=True,
        version_label=release.version_label,
        version_name=release.version_name,
        build_number=release.build_number,
        file_name=release.file_name,
        size_bytes=release.size_bytes,
        sha256=release.sha256,
        release_notes=release.release_notes,
        published_at=release.published_at,
        download_url=app_releases.release_download_path(platform),
    )


async def _count_download(release_id) -> None:
    try:
        async with SessionLocal() as session:
            await session.execute(
                update(AppRelease)
                .where(AppRelease.id == release_id)
                .values(download_count=AppRelease.download_count + 1)
            )
            await session.commit()
    except Exception:  # 计数失败不影响下载
        logger.warning("安装包下载计数失败", release_id=str(release_id))


@router.get("/releases/latest/download")
async def download_latest(
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_session)],
    platform: Literal["android", "ios"] = Query(default="android"),
) -> Response:
    release = await app_releases.latest_release(db, platform)
    if release is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "release_unavailable",
                "message": "安装包即将发布" if platform == "android" else _IOS_PENDING_MESSAGE,
            },
        )
    config = await get_storage_settings(db)
    try:
        meta = await s3_media.head_object(config, release.storage_key)
    except s3_media.ObjectStorageNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "storage_unavailable", "message": "下载服务暂不可用"},
        ) from exc
    except s3_media.ObjectNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "release_unavailable", "message": "安装包不存在，请联系管理员"},
        ) from exc
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": "storage_error", "message": "下载服务暂不可用，请稍后重试"},
        ) from exc

    background.add_task(_count_download, release.id)

    # 存储地址浏览器直连可达时直接 302，避免 200MB 安装包经服务器中转。
    if s3_media.is_public_endpoint(config.endpoint):
        try:
            url = s3_media.presign_download_url(
                config,
                release.storage_key,
                file_name=release.file_name,
                content_type=release.content_type,
                expires_in=1800,
            )
        except s3_media.ObjectStorageError:
            url = ""
        if url:
            return RedirectResponse(
                url, status_code=status.HTTP_302_FOUND, headers={"Cache-Control": "no-store"}
            )

    return StreamingResponse(
        s3_media.iter_object(config, release.storage_key),
        media_type=release.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{release.file_name}"',
            "Content-Length": str(meta["content_length"]),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
