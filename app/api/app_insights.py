"""I · Insights：全部从 tasks.completed_at 实时聚合，不落统计表。"""

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.services import insights, plan_limits

router = APIRouter(prefix="/app", tags=["app-insights"])


class WeekOut(BaseModel):
    week_start: date
    week_end: date
    tasks_done: int
    previous_tasks_done: int
    days: list[int]
    best_day: int
    active_days: int
    previous_active_days: int
    top3_days: int
    top3_target: int
    peak_start_hour: int | None
    peak_end_hour: int | None
    peak_count: int
    insight_key: str


class WeeksOut(BaseModel):
    timezone: str
    weeks: list[WeekOut]


class TrendBucketOut(BaseModel):
    start: date
    count: int


class TrendPeriodOut(BaseModel):
    average: int
    change_pct: int
    buckets: list[TrendBucketOut]
    heat: list[list[int]]


class TrendsOut(BaseModel):
    timezone: str
    four_weeks: TrendPeriodOut
    three_months: TrendPeriodOut
    year: TrendPeriodOut


class CompletionOut(BaseModel):
    id: UUID
    title: str
    priority: int
    project_id: UUID | None
    project_name: str | None
    project_color: str | None
    completed_at: datetime


class CompletionsOut(BaseModel):
    items: list[CompletionOut]


@router.get("/insights/weeks", response_model=WeeksOut)
async def list_weeks(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    count: Annotated[int, Query(ge=1, le=8)] = 4,
) -> WeeksOut:
    await plan_limits.ensure_pro(db, auth.user.id, "insights.weeks")
    timezone, weeks = await insights.weekly_overview(db, auth.user.id, count=count)
    return WeeksOut(
        timezone=timezone,
        weeks=[WeekOut.model_validate(item) for item in weeks],
    )


@router.get("/insights/trends", response_model=TrendsOut)
async def get_trends(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TrendsOut:
    await plan_limits.ensure_pro(db, auth.user.id, "insights.trends")
    timezone, periods = await insights.trends_overview(db, auth.user.id)
    return TrendsOut(
        timezone=timezone,
        four_weeks=TrendPeriodOut.model_validate(periods["fourWeeks"]),
        three_months=TrendPeriodOut.model_validate(periods["threeMonths"]),
        year=TrendPeriodOut.model_validate(periods["year"]),
    )


@router.get("/insights/completions", response_model=CompletionsOut)
async def list_completions(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> CompletionsOut:
    if days > plan_limits.FREE_HISTORY_DAYS and not await plan_limits.is_pro(
        db, auth.user.id
    ):
        days = plan_limits.FREE_HISTORY_DAYS
    items = await insights.recent_completions(db, auth.user.id, days=days, limit=limit)
    return CompletionsOut(
        items=[
            CompletionOut(
                id=item.id,
                title=item.title,
                priority=item.priority,
                project_id=item.project_id,
                project_name=item.project_name,
                project_color=item.project_color,
                completed_at=item.completed_at,
            )
            for item in items
        ]
    )
