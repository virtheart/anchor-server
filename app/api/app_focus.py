"""专注会话上报与个人页统计（L01 的 Tasks done / Day streak / Focus）。"""

from datetime import datetime
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.models.focus import FocusSession
from app.services import focus

router = APIRouter(prefix="/app/focus", tags=["app-focus"])


class SessionOut(BaseModel):
    id: UUID
    task_id: UUID | None
    minutes: int
    completed_at: datetime


class SummaryOut(BaseModel):
    timezone: str
    tasks_done: int
    day_streak: int
    focus_minutes_today: int
    focus_minutes_total: int
    focus_sessions_total: int
    today_sessions: list[SessionOut]


class SessionIn(BaseModel):
    task_id: UUID | None = None
    minutes: int = Field(ge=1, le=240)


class RecordOut(BaseModel):
    session: SessionOut
    summary: SummaryOut


def _summary_out(zone: ZoneInfo, view: focus.Summary) -> SummaryOut:
    return SummaryOut(
        timezone=str(zone),
        tasks_done=view.tasks_done,
        day_streak=view.day_streak,
        focus_minutes_today=view.focus_minutes_today,
        focus_minutes_total=view.focus_minutes_total,
        focus_sessions_total=view.focus_sessions_total,
        today_sessions=[_session_out(item) for item in view.today_sessions],
    )


def _session_out(view: FocusSession) -> SessionOut:
    return SessionOut(
        id=view.id,
        task_id=view.task_id,
        minutes=view.minutes,
        completed_at=view.completed_at,
    )


@router.get("/summary", response_model=SummaryOut)
async def get_summary(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SummaryOut:
    zone, view = await focus.summary(db, auth.user.id)
    return _summary_out(zone, view)


@router.post("/sessions", response_model=RecordOut, status_code=status.HTTP_201_CREATED)
async def record_session(
    payload: SessionIn,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> RecordOut:
    try:
        session = await focus.record(
            db,
            auth.user.id,
            task_id=payload.task_id,
            minutes=payload.minutes,
        )
    except focus.FocusTaskNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在"
        ) from exc
    zone, view = await focus.summary(db, auth.user.id)
    return RecordOut(session=_session_out(session), summary=_summary_out(zone, view))
