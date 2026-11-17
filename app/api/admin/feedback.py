from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.app_user import AppUser
from app.models.feedback import AppFeedback
from app.services.audit import record_audit

router = APIRouter(prefix="/feedback", tags=["admin-feedback"])

FeedbackStatus = Literal["open", "in_progress", "resolved", "closed"]
FeedbackCategory = Literal["bug", "idea", "other"]
_READERS = require_roles("superadmin", "admin", "support", "analyst")


class FeedbackAdminItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    app_user_id: UUID
    user_display_name: str | None = None
    user_phone: str | None = None
    user_email: str | None = None
    category: str
    content: str
    contact: str | None
    page: str | None
    app_version: str | None
    platform: str | None
    status: str
    admin_note: str | None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None


class FeedbackStatusCounts(BaseModel):
    open: int = 0
    in_progress: int = 0
    resolved: int = 0
    closed: int = 0


class FeedbackAdminList(BaseModel):
    items: list[FeedbackAdminItem]
    total: int
    counts: FeedbackStatusCounts


class FeedbackUpdate(BaseModel):
    status: FeedbackStatus
    admin_note: str | None = Field(default=None, max_length=2000)


def _to_item(feedback: AppFeedback, user: AppUser) -> FeedbackAdminItem:
    item = FeedbackAdminItem.model_validate(feedback)
    item.user_display_name = user.display_name
    item.user_phone = user.phone
    item.user_email = user.email
    return item


@router.get("", response_model=FeedbackAdminList)
async def list_feedback(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    status_filter: Annotated[FeedbackStatus | None, Query(alias="status")] = None,
    category: Annotated[FeedbackCategory | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FeedbackAdminList:
    filters: list[Any] = []
    if status_filter:
        filters.append(AppFeedback.status == status_filter)
    if category:
        filters.append(AppFeedback.category == category)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        filters.append(
            or_(
                AppFeedback.content.ilike(pattern),
                AppFeedback.contact.ilike(pattern),
                AppUser.display_name.ilike(pattern),
                AppUser.phone.ilike(pattern),
                AppUser.email.ilike(pattern),
            )
        )

    total = (
        await db.execute(
            select(func.count())
            .select_from(AppFeedback)
            .join(AppUser, AppUser.id == AppFeedback.app_user_id)
            .where(*filters)
        )
    ).scalar_one()

    rows = await db.execute(
        select(AppFeedback, AppUser)
        .join(AppUser, AppUser.id == AppFeedback.app_user_id)
        .where(*filters)
        .order_by(AppFeedback.created_at.desc(), AppFeedback.id.desc())
        .limit(limit)
        .offset(offset)
    )
    items = [_to_item(feedback, user) for feedback, user in rows.all()]

    counts = FeedbackStatusCounts()
    count_rows = await db.execute(
        select(AppFeedback.status, func.count()).group_by(AppFeedback.status)
    )
    for feedback_status, count in count_rows.all():
        if hasattr(counts, feedback_status):
            setattr(counts, feedback_status, int(count))

    return FeedbackAdminList(items=items, total=int(total), counts=counts)


@router.get("/{feedback_id}", response_model=FeedbackAdminItem)
async def get_feedback(
    feedback_id: UUID,
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> FeedbackAdminItem:
    row = (
        await db.execute(
            select(AppFeedback, AppUser)
            .join(AppUser, AppUser.id == AppFeedback.app_user_id)
            .where(AppFeedback.id == feedback_id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="反馈不存在")
    feedback, user = row
    return _to_item(feedback, user)


@router.patch("/{feedback_id}", response_model=FeedbackAdminItem)
async def update_feedback(
    feedback_id: UUID,
    payload: FeedbackUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> FeedbackAdminItem:
    if auth.admin.role not in ("superadmin", "admin", "support"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")

    row = (
        await db.execute(
            select(AppFeedback, AppUser)
            .join(AppUser, AppUser.id == AppFeedback.app_user_id)
            .where(AppFeedback.id == feedback_id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="反馈不存在")
    feedback, user = row

    before = {"status": feedback.status, "admin_note": feedback.admin_note}
    feedback.status = payload.status
    feedback.admin_note = payload.admin_note
    if payload.status in ("resolved", "closed"):
        feedback.resolved_at = feedback.resolved_at or datetime.now(UTC)
    else:
        feedback.resolved_at = None

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_feedback.updated",
        target_type="app_feedback",
        target_id=str(feedback.id),
        before=before,
        after={"status": feedback.status, "admin_note": feedback.admin_note},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await db.refresh(feedback)
    return _to_item(feedback, user)
