from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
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
from app.models.app_release import AppRelease
from app.services import app_releases, package_metadata, s3_media
from app.services.audit import record_audit
from app.services.storage import require_storage
from app.services.storage_settings import get_storage_settings

router = APIRouter(prefix="/app-releases", tags=["admin-app-releases"])

_READERS = require_roles("superadmin", "admin", "support", "analyst")
_WRITERS = require_roles("superadmin", "admin")


class ReleaseItem(BaseModel):
    id: UUID
    platform: str
    version_name: str
    build_number: int
    version_label: str
    file_name: str
    size_bytes: int
    sha256: str
    release_notes: str | None
    published: bool
    published_at: datetime | None
    download_count: int
    created_at: datetime


class ReleaseList(BaseModel):
    items: list[ReleaseItem]
    total: int


class ReleaseUpdate(BaseModel):
    published: bool | None = None
    release_notes: str | None = None


class DirectUploadRequest(BaseModel):
    platform: str = "android"
    version_name: str | None = None
    build_number: int | None = None
    file_name: str
    size_bytes: int
    sha256: str


class DirectUploadTicket(BaseModel):
    storage_key: str
    upload_url: str
    method: str
    headers: dict[str, str]
    expires_in: int
    file_name: str
    size_bytes: int


class DirectUploadComplete(DirectUploadRequest):
    storage_key: str
    release_notes: str | None = None
    published: bool = False


def _item(release: AppRelease) -> ReleaseItem:
    return ReleaseItem(
        id=release.id,
        platform=release.platform,
        version_name=release.version_name,
        build_number=release.build_number,
        version_label=release.version_label,
        file_name=release.file_name,
        size_bytes=release.size_bytes,
        sha256=release.sha256,
        release_notes=release.release_notes,
        published=release.published,
        published_at=release.published_at,
        download_count=release.download_count,
        created_at=release.created_at,
    )


@router.get("", response_model=ReleaseList)
async def list_releases(
    auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    platform: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ReleaseList:
    releases = await app_releases.list_releases(
        db, platform=platform, limit=limit, offset=offset
    )
    return ReleaseList(items=[_item(item) for item in releases], total=len(releases))


@router.post("", response_model=ReleaseItem)
async def upload_release(
    request: Request,
    auth: Annotated[AdminAuth, Depends(_WRITERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[None, Depends(require_csrf)],
    file: Annotated[UploadFile, File()],
    version_name: Annotated[str | None, Form()] = None,
    build_number: Annotated[int | None, Form()] = None,
    platform: Annotated[str, Form()] = "android",
    release_notes: Annotated[str | None, Form()] = None,
    published: Annotated[bool, Form()] = False,
) -> ReleaseItem:
    config = await get_storage_settings(db)
    version_name = (version_name or "").strip()
    if not version_name or build_number is None or build_number <= 0:
        try:
            metadata = await package_metadata.parse_package(file, platform.strip().lower())
        except package_metadata.PackageMetadataError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{exc}，请手动填写版本号与构建号",
            ) from exc
        version_name = version_name or (metadata.version_name or "")
        if build_number is None or build_number <= 0:
            build_number = metadata.build_number
    if not version_name or build_number is None or build_number <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="未能从安装包解析出版本号，请手动填写",
        )

    release = await app_releases.create_release(
        db,
        config,
        platform=platform,
        version_name=version_name,
        build_number=build_number,
        release_notes=release_notes,
        upload=file,
        admin_user_id=auth.admin.id,
        published=published,
    )
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_release.create",
        target_type="app_release",
        target_id=str(release.id),
        after={
            "platform": release.platform,
            "version": release.version_label,
            "published": release.published,
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return _item(release)


@router.post("/presign", response_model=DirectUploadTicket)
async def presign_release_upload(
    payload: DirectUploadRequest,
    auth: Annotated[AdminAuth, Depends(_WRITERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[None, Depends(require_csrf)],
) -> DirectUploadTicket:
    config = await get_storage_settings(db)
    ticket = app_releases.prepare_direct_upload(
        config,
        platform=payload.platform,
        version_name=payload.version_name,
        build_number=payload.build_number,
        file_name=payload.file_name,
        size_bytes=payload.size_bytes,
        sha256=payload.sha256,
    )
    return DirectUploadTicket(**ticket)


@router.post("/complete", response_model=ReleaseItem)
async def complete_release_upload(
    payload: DirectUploadComplete,
    request: Request,
    auth: Annotated[AdminAuth, Depends(_WRITERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[None, Depends(require_csrf)],
) -> ReleaseItem:
    config = await get_storage_settings(db)
    release = await app_releases.complete_direct_upload(
        db,
        config,
        storage_key=payload.storage_key,
        platform=payload.platform,
        version_name=payload.version_name,
        build_number=payload.build_number,
        file_name=payload.file_name,
        release_notes=payload.release_notes,
        size_bytes=payload.size_bytes,
        sha256=payload.sha256,
        admin_user_id=auth.admin.id,
        published=payload.published,
    )
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_release.create",
        target_type="app_release",
        target_id=str(release.id),
        after={
            "platform": release.platform,
            "version": release.version_label,
            "published": release.published,
            "direct": True,
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return _item(release)


@router.get("/{release_id}/download")
async def download_release(
    release_id: UUID,
    auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> StreamingResponse:
    release = await db.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="版本不存在")
    config = await get_storage_settings(db)
    require_storage(config)
    try:
        meta = await s3_media.head_object(config, release.storage_key)
    except s3_media.ObjectNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="安装包文件不存在"
        ) from exc
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="安装包读取失败，请稍后重试"
        ) from exc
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


@router.patch("/{release_id}", response_model=ReleaseItem)
async def update_release(
    release_id: UUID,
    payload: ReleaseUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(_WRITERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[None, Depends(require_csrf)],
) -> ReleaseItem:
    release = await db.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="版本不存在")
    before = {"published": release.published}
    release = await app_releases.update_release(
        db,
        release,
        published=payload.published,
        release_notes=payload.release_notes,
        notes_provided="release_notes" in payload.model_fields_set,
    )
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_release.update",
        target_type="app_release",
        target_id=str(release.id),
        before=before,
        after={"published": release.published},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return _item(release)


@router.delete("/{release_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_release(
    release_id: UUID,
    request: Request,
    auth: Annotated[AdminAuth, Depends(_WRITERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[None, Depends(require_csrf)],
) -> None:
    release = await db.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="版本不存在")
    config = await get_storage_settings(db)
    await app_releases.delete_release(db, config, release)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_release.delete",
        target_type="app_release",
        target_id=str(release_id),
        before={"version": release.version_label, "platform": release.platform},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
