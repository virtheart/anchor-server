from datetime import date, datetime, timedelta
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import AdminAuth, get_current_auth
from app.core.db import get_session
from app.services.assistant_settings import get_assistant_settings

router = APIRouter(prefix="/assistant-usage", tags=["admin-assistant"])

TIMEZONE = "Asia/Shanghai"


class UsageRange(BaseModel):
    days: int
    start: date
    end: date
    timezone: str


class UsageTotals(BaseModel):
    calls: int
    deepseek_calls: int
    heuristic_calls: int
    users: int
    prompt_tokens: int
    completion_tokens: int
    avg_duration_ms: int


class KindBreakdown(BaseModel):
    kind: str
    calls: int
    deepseek: int
    heuristic: int


class DailyUsage(BaseModel):
    date: date
    calls: int
    deepseek: int
    heuristic: int


class TopUser(BaseModel):
    app_user_id: UUID
    display_name: str | None
    calls: int
    last_call_at: datetime


class UsageResponse(BaseModel):
    range: UsageRange
    totals: UsageTotals
    by_kind: list[KindBreakdown]
    daily: list[DailyUsage]
    top_users: list[TopUser]
    daily_limit: int


@router.get("", response_model=UsageResponse)
async def assistant_usage(
    _auth: Annotated[AdminAuth, Depends(get_current_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query(ge=1, le=180)] = 30,
) -> UsageResponse:
    end = datetime.now(ZoneInfo(TIMEZONE)).date()
    start = end - timedelta(days=days - 1)
    params = {"tz": TIMEZONE, "start": start, "end": end}

    totals_row = (
        await db.execute(
            text(
                """
                WITH scoped AS (
                    SELECT * FROM assistant_usage
                    WHERE (created_at AT TIME ZONE :tz)::date BETWEEN :start AND :end
                )
                SELECT count(*) AS calls,
                       count(*) FILTER (WHERE source = 'deepseek') AS deepseek_calls,
                       count(*) FILTER (WHERE source = 'heuristic') AS heuristic_calls,
                       count(DISTINCT app_user_id) AS users,
                       COALESCE(sum(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(sum(completion_tokens), 0) AS completion_tokens,
                       COALESCE(avg(duration_ms), 0) AS avg_duration_ms
                FROM scoped
                """
            ),
            params,
        )
    ).one()

    kind_rows = (
        await db.execute(
            text(
                """
                SELECT kind,
                       count(*) AS calls,
                       count(*) FILTER (WHERE source = 'deepseek') AS deepseek,
                       count(*) FILTER (WHERE source = 'heuristic') AS heuristic
                FROM assistant_usage
                WHERE (created_at AT TIME ZONE :tz)::date BETWEEN :start AND :end
                GROUP BY kind
                ORDER BY calls DESC
                """
            ),
            params,
        )
    ).all()

    daily_rows = (
        await db.execute(
            text(
                """
                WITH days AS (
                    SELECT generate_series(
                        CAST(:start AS date), CAST(:end AS date), INTERVAL '1 day'
                    )::date AS day
                ),
                usage AS (
                    SELECT (created_at AT TIME ZONE :tz)::date AS day,
                           count(*) AS calls,
                           count(*) FILTER (WHERE source = 'deepseek') AS deepseek,
                           count(*) FILTER (WHERE source = 'heuristic') AS heuristic
                    FROM assistant_usage
                    WHERE (created_at AT TIME ZONE :tz)::date BETWEEN :start AND :end
                    GROUP BY 1
                )
                SELECT d.day,
                       COALESCE(u.calls, 0) AS calls,
                       COALESCE(u.deepseek, 0) AS deepseek,
                       COALESCE(u.heuristic, 0) AS heuristic
                FROM days d
                LEFT JOIN usage u ON u.day = d.day
                ORDER BY d.day
                """
            ),
            params,
        )
    ).all()

    top_rows = (
        await db.execute(
            text(
                """
                SELECT u.app_user_id,
                       a.display_name,
                       count(*) AS calls,
                       max(u.created_at) AS last_call_at
                FROM assistant_usage u
                JOIN app_users a ON a.id = u.app_user_id
                WHERE (u.created_at AT TIME ZONE :tz)::date BETWEEN :start AND :end
                GROUP BY u.app_user_id, a.display_name
                ORDER BY calls DESC, last_call_at DESC
                LIMIT 10
                """
            ),
            params,
        )
    ).all()

    assistant = await get_assistant_settings(db)
    return UsageResponse(
        range=UsageRange(days=days, start=start, end=end, timezone=TIMEZONE),
        totals=UsageTotals(
            calls=totals_row.calls,
            deepseek_calls=totals_row.deepseek_calls,
            heuristic_calls=totals_row.heuristic_calls,
            users=totals_row.users,
            prompt_tokens=totals_row.prompt_tokens,
            completion_tokens=totals_row.completion_tokens,
            avg_duration_ms=int(totals_row.avg_duration_ms),
        ),
        by_kind=[
            KindBreakdown(
                kind=row.kind,
                calls=row.calls,
                deepseek=row.deepseek,
                heuristic=row.heuristic,
            )
            for row in kind_rows
        ],
        daily=[
            DailyUsage(
                date=row.day,
                calls=row.calls,
                deepseek=row.deepseek,
                heuristic=row.heuristic,
            )
            for row in daily_rows
        ],
        top_users=[
            TopUser(
                app_user_id=row.app_user_id,
                display_name=row.display_name,
                calls=row.calls,
                last_call_at=row.last_call_at,
            )
            for row in top_rows
        ],
        daily_limit=assistant.free_daily_limit,
    )
