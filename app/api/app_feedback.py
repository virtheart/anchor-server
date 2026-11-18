from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import SessionLocal, get_session
from app.core.redis import redis
from app.models.app_user import AppUser
from app.models.feedback import AppFeedback
from app.services.email import EmailError, send_feedback_notification
from app.services.settings import get_email_settings

router = APIRouter(prefix="/app", tags=["app-feedback"])
logger = get_logger(__name__)

FeedbackCategory = Literal["bug", "idea", "other"]
DAILY_LIMIT = 5


class FeedbackCreateRequest(BaseModel):
    category: FeedbackCategory = "other"
    content: str = Field(min_length=5, max_length=4000)
    contact: str | None = Field(default=None, max_length=200)
    page: str | None = Field(default=None, max_length=120)
    app_version: str | None = Field(default=None, max_length=40)
    platform: str | None = Field(default=None, max_length=20)

    @field_validator("content")
    @classmethod
    def strip_content(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 5:
            raise ValueError("反馈内容太短")
        return stripped

    @field_validator("contact", "page", "app_version", "platform")
    @classmethod
    def blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class FeedbackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    category: str
    content: str
    contact: str | None
    status: str
    admin_note: str | None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None


class FeedbackList(BaseModel):
    items: list[FeedbackOut]
    total: int


async def _consume_daily_quota(user_id: UUID, day: date) -> None:
    key = f"feedback:{user_id}:{day.isoformat()}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60 * 60 * 48)
    except Exception:
        return
    if count > DAILY_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="今天的反馈次数已用完，请明天再试",
        )


@router.post("/feedback", response_model=FeedbackOut, status_code=status.HTTP_201_CREATED)
async def submit_feedback(
    payload: FeedbackCreateRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    background_tasks: BackgroundTasks,
) -> AppFeedback:
    await _consume_daily_quota(auth.user.id, datetime.now(UTC).date())
    feedback = AppFeedback(
        app_user_id=auth.user.id,
        category=payload.category,
        content=payload.content,
        contact=payload.contact,
        page=payload.page,
        app_version=payload.app_version,
        platform=payload.platform,
    )
    db.add(feedback)
    await db.commit()
    await db.refresh(feedback)
    background_tasks.add_task(_notify_feedback, feedback.id)
    return feedback


async def _notify_feedback(feedback_id: UUID) -> None:
    async with SessionLocal() as db:
        feedback = await db.get(AppFeedback, feedback_id)
        if feedback is None:
            return
        user = await db.get(AppUser, feedback.app_user_id)
        if user is None:
            return
        try:
            config = await get_email_settings(db)
            recipient = config.feedback_recipient
            if not recipient:
                return
            label = user.display_name or "Anchor 用户"
            if user.phone:
                label = f"{label}（{user.phone}）"
            elif user.email:
                label = f"{label}（{user.email}）"
            await send_feedback_notification(
                config,
                to=recipient,
                feedback_id=feedback.id,
                user_label=label,
                category=feedback.category,
                content=feedback.content,
                contact=feedback.contact,
                page=feedback.page,
                app_version=feedback.app_version,
                platform=feedback.platform,
            )
        except EmailError as exc:
            logger.warning(
                "意见反馈通知邮件发送失败",
                feedback_id=str(feedback.id),
                error=str(exc)[:300],
            )


@router.get("/feedback", response_model=FeedbackList)
async def list_my_feedback(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FeedbackList:
    total = (
        await db.execute(
            select(func.count())
            .select_from(AppFeedback)
            .where(AppFeedback.app_user_id == auth.user.id)
        )
    ).scalar_one()
    result = await db.execute(
        select(AppFeedback)
        .where(AppFeedback.app_user_id == auth.user.id)
        .order_by(AppFeedback.created_at.desc(), AppFeedback.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return FeedbackList(
        items=[FeedbackOut.model_validate(item) for item in result.scalars()],
        total=int(total),
    )
