from datetime import date as Date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.config import settings
from app.core.db import get_session
from app.core.redis import redis
from app.services import assistant as assistant_service

router = APIRouter(prefix="/app/assistant", tags=["app-assistant"])


class PlanRequest(BaseModel):
    date: Date | None = None


class PlanBlockOut(BaseModel):
    start: str
    duration_minutes: int
    kind: Literal["focus", "task", "break"]
    title: str
    task_id: UUID | None = None


class PlanOut(BaseModel):
    date: Date
    summary: str
    source: Literal["deepseek", "heuristic"]
    blocks: list[PlanBlockOut]


async def _consume_quota(user_id: UUID, day: Date) -> None:
    key = f"assistant:plan:{user_id}:{day.isoformat()}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60 * 60 * 48)
    except Exception:
        return
    if count > settings.assistant_daily_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="今天的 AI 计划次数已用完，请明天再试",
        )


@router.post("/plan", response_model=PlanOut)
async def create_plan(
    payload: PlanRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PlanOut:
    day = payload.date or Date.today()
    await _consume_quota(auth.user.id, day)
    result = await assistant_service.generate_plan(db, auth.user.id, day)
    return PlanOut(
        date=day,
        summary=result.summary,
        source=result.source,
        blocks=[
            PlanBlockOut(
                start=block.start.strftime("%H:%M"),
                duration_minutes=block.duration_minutes,
                kind=block.kind,
                title=block.title,
                task_id=block.task_id,
            )
            for block in result.blocks
        ],
    )
