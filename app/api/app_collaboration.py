from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserProfile
from app.models.collaboration import TaskActivity, TaskAttachment, TaskComment
from app.models.sharing import ProjectMember
from app.models.task import Project, Task
from app.services.activity import record_activity
from app.services.notifications import emit_notification, publish_notifications
from app.services.storage import delete_file, file_exists, iter_file, save_upload
from app.services.storage_settings import get_storage_settings
from app.services.task_access import accessible_task

router = APIRouter(prefix="/app", tags=["app-collaboration"])


class AuthorOut(BaseModel):
    id: UUID
    display_name: str
    avatar_url: str | None


class CommentCreate(BaseModel):
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def _strip(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("评论不能为空")
        return text


class CommentOut(BaseModel):
    id: UUID
    task_id: UUID
    body: str
    author: AuthorOut
    created_at: datetime
    updated_at: datetime


class ActivityOut(BaseModel):
    id: UUID
    kind: str
    summary: str
    actor: AuthorOut | None
    data: dict
    created_at: datetime


class AttachmentOut(BaseModel):
    id: UUID
    task_id: UUID
    name: str
    content_type: str
    size_bytes: int
    uploader: AuthorOut | None
    download_path: str
    created_at: datetime


class AttachmentList(BaseModel):
    items: list[AttachmentOut]


def _author(user: AppUser | None) -> AuthorOut | None:
    if user is None:
        return None
    return AuthorOut(
        id=user.id,
        display_name=user.display_name,
        avatar_url=user.avatar_url,
    )


def _attachment_out(item: TaskAttachment, uploader: AppUser | None) -> AttachmentOut:
    return AttachmentOut(
        id=item.id,
        task_id=item.task_id,
        name=item.original_name,
        content_type=item.content_type,
        size_bytes=item.size_bytes,
        uploader=_author(uploader),
        download_path=f"/app/attachments/{item.id}",
        created_at=item.created_at,
    )


def _content_disposition(filename: str) -> str:
    fallback = "".join(
        char if 32 <= ord(char) < 127 and char not in {'"', "\\"} else "_"
        for char in filename
    )[:120]
    fallback_name = fallback or "attachment"
    encoded = quote(filename)
    return f'attachment; filename="{fallback_name}"; filename*=UTF-8\'\'{encoded}'


async def _can_moderate(db: AsyncSession, task: Task, user_id: UUID) -> bool:
    if task.app_user_id == user_id:
        return True
    if task.project_id is None:
        return False
    owner_id = await db.scalar(
        select(Project.app_user_id).where(Project.id == task.project_id)
    )
    return owner_id == user_id


async def _comment_recipients(
    db: AsyncSession, task: Task, actor_id: UUID, body: str
) -> list[UUID]:
    recipients: set[UUID] = {task.app_user_id}
    if task.assignee_user_id is not None:
        recipients.add(task.assignee_user_id)
    if task.project_id is not None:
        rows = await db.scalars(
            select(ProjectMember.app_user_id).where(
                ProjectMember.project_id == task.project_id
            )
        )
        recipients.update(rows.all())
    recipients.discard(actor_id)
    if not recipients:
        return []
    rows = (
        await db.execute(
            select(
                AppUserProfile.app_user_id,
                AppUserProfile.project_activity_enabled,
                AppUserProfile.comments_enabled,
                AppUserProfile.mentions_enabled,
                AppUser.display_name,
            )
            .join(AppUser, AppUser.id == AppUserProfile.app_user_id)
            .where(AppUserProfile.app_user_id.in_(recipients))
        )
    ).all()
    allowed: list[UUID] = []
    for user_id, activity, comments, mentions, display_name in rows:
        if not activity:
            continue
        mentioned = bool(display_name) and f"@{display_name}" in body
        if mentioned and not mentions:
            continue
        if not mentioned and not comments:
            continue
        allowed.append(user_id)
    return allowed


@router.get("/tasks/{task_id}/comments", response_model=list[CommentOut])
async def list_comments(
    task_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: int = Query(100, ge=1, le=200),
) -> list[CommentOut]:
    await accessible_task(db, auth.user.id, task_id)
    rows = await db.execute(
        select(TaskComment, AppUser)
        .join(AppUser, AppUser.id == TaskComment.author_id)
        .where(
            TaskComment.task_id == task_id,
            TaskComment.deleted_at.is_(None),
        )
        .order_by(TaskComment.created_at.asc())
        .limit(limit)
    )
    return [
        CommentOut(
            id=comment.id,
            task_id=comment.task_id,
            body=comment.body,
            author=_author(author),
            created_at=comment.created_at,
            updated_at=comment.updated_at,
        )
        for comment, author in rows.all()
    ]


@router.post(
    "/tasks/{task_id}/comments",
    response_model=CommentOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_comment(
    task_id: UUID,
    payload: CommentCreate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CommentOut:
    task = await accessible_task(db, auth.user.id, task_id)
    comment = TaskComment(
        task_id=task.id,
        author_id=auth.user.id,
        body=payload.body,
    )
    db.add(comment)
    await db.flush()
    await record_activity(
        db,
        task_id=task.id,
        actor=auth.user,
        kind="comment_added",
        summary="发表了评论",
        data={"comment_id": str(comment.id)},
    )

    excerpt = payload.body if len(payload.body) <= 60 else f"{payload.body[:60]}…"
    emitted = []
    for recipient_id in await _comment_recipients(db, task, auth.user.id, payload.body):
        item = await emit_notification(
            db,
            app_user_id=recipient_id,
            kind="comment_added",
            title="新评论",
            body=f"{auth.user.display_name} 评论了「{task.title}」：{excerpt}",
            dedupe_key=f"comment:{comment.id}",
            task_id=task.id,
            data={
                "task_id": str(task.id),
                "comment_id": str(comment.id),
                "project_id": str(task.project_id) if task.project_id else None,
            },
        )
        if item is not None:
            emitted.append(item)
    await db.commit()
    await publish_notifications(db, emitted)
    return CommentOut(
        id=comment.id,
        task_id=comment.task_id,
        body=comment.body,
        author=_author(auth.user),
        created_at=comment.created_at,
        updated_at=comment.updated_at,
    )


@router.delete(
    "/tasks/{task_id}/comments/{comment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_comment(
    task_id: UUID,
    comment_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    task = await accessible_task(db, auth.user.id, task_id)
    comment = await db.get(TaskComment, comment_id)
    if comment is None or comment.task_id != task.id or comment.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="评论不存在")
    if comment.author_id != auth.user.id and not await _can_moderate(
        db, task, auth.user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="只能删除自己的评论"
        )
    comment.deleted_at = datetime.now(UTC)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/tasks/{task_id}/activity", response_model=list[ActivityOut])
async def list_activity(
    task_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: int = Query(100, ge=1, le=200),
) -> list[ActivityOut]:
    await accessible_task(db, auth.user.id, task_id)
    rows = await db.execute(
        select(TaskActivity, AppUser)
        .outerjoin(AppUser, AppUser.id == TaskActivity.actor_id)
        .where(TaskActivity.task_id == task_id)
        .order_by(TaskActivity.created_at.desc())
        .limit(limit)
    )
    return [
        ActivityOut(
            id=activity.id,
            kind=activity.kind,
            summary=activity.summary,
            actor=_author(actor),
            data=activity.data or {},
            created_at=activity.created_at,
        )
        for activity, actor in rows.all()
    ]


@router.get("/tasks/{task_id}/attachments", response_model=AttachmentList)
async def list_attachments(
    task_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AttachmentList:
    await accessible_task(db, auth.user.id, task_id)
    rows = await db.execute(
        select(TaskAttachment, AppUser)
        .outerjoin(AppUser, AppUser.id == TaskAttachment.uploader_id)
        .where(TaskAttachment.task_id == task_id)
        .order_by(TaskAttachment.created_at.desc())
    )
    return AttachmentList(
        items=[
            _attachment_out(attachment, uploader)
            for attachment, uploader in rows.all()
        ]
    )


@router.post(
    "/tasks/{task_id}/attachments",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    task_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    file: Annotated[UploadFile, File()],
) -> AttachmentOut:
    task = await accessible_task(db, auth.user.id, task_id)
    config = await get_storage_settings(db)
    saved = await save_upload(config, file)
    item = TaskAttachment(
        task_id=task.id,
        uploader_id=auth.user.id,
        original_name=saved.original_name,
        stored_name=saved.stored_name,
        storage_key=saved.storage_key,
        content_type=saved.content_type,
        size_bytes=saved.size_bytes,
    )
    db.add(item)
    try:
        await record_activity(
            db,
            task_id=task.id,
            actor=auth.user,
            kind="attachment_added",
            summary=f"添加了附件「{saved.original_name}」",
            data={"attachment_id": str(item.id)},
        )
        await db.commit()
    except Exception:
        await db.rollback()
        await delete_file(config, saved.storage_key)
        raise
    return _attachment_out(item, auth.user)


@router.get("/attachments/{attachment_id}")
async def download_attachment(
    attachment_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> StreamingResponse:
    item = await db.get(TaskAttachment, attachment_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")
    await accessible_task(db, auth.user.id, item.task_id)
    config = await get_storage_settings(db)
    if not await file_exists(config, item.storage_key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件文件已丢失")
    disposition = _content_disposition(item.original_name)
    return StreamingResponse(
        iter_file(config, item.storage_key),
        media_type=item.content_type,
        headers={
            "Content-Disposition": disposition,
            "Content-Length": str(item.size_bytes),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=0",
        },
    )


@router.delete(
    "/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_attachment(
    attachment_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    item = await db.get(TaskAttachment, attachment_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")
    task = await accessible_task(db, auth.user.id, item.task_id)
    if item.uploader_id != auth.user.id and not await _can_moderate(
        db, task, auth.user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="只能删除自己上传的附件"
        )
    storage_key = item.storage_key
    config = await get_storage_settings(db)
    await db.delete(item)
    await db.commit()
    await delete_file(config, storage_key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
