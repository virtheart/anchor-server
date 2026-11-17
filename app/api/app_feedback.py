from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.core.redis import redis
from app.models.feedback import AppFeedback

router = APIRouter(prefix="/app", tags=["app-feedback"])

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
    return feedback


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
