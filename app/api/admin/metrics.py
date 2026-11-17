from datetime import date, datetime, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import AdminAuth, get_current_auth
from app.core.db import get_session

router = APIRouter(tags=["admin-metrics"])

METRICS_TIMEZONE = "Asia/Shanghai"

# 活跃 = 当天有会话创建/心跳、完成任务或完成专注中的任意一种。
_ACTIVITY_CTE = """
activity AS (
    SELECT app_user_id, (created_at AT TIME ZONE :tz)::date AS day
    FROM app_user_sessions
    UNION
    SELECT app_user_id, (last_seen_at AT TIME ZONE :tz)::date
    FROM app_user_sessions
    UNION
    SELECT app_user_id, (completed_at AT TIME ZONE :tz)::date
    FROM tasks WHERE completed_at IS NOT NULL AND deleted_at IS NULL
    UNION
    SELECT app_user_id, (completed_at AT TIME ZONE :tz)::date
    FROM focus_sessions
)
"""


class MetricRange(BaseModel):
    days: int
    start: date
    end: date
    timezone: str


class DailyMetric(BaseModel):
    date: date
    new_users: int
    active_users: int
    tasks_created: int
    tasks_completed: int
    focus_sessions: int
    focus_minutes: int


class MetricTotals(BaseModel):
    users_total: int
    users_disabled: int
    new_users: int
    dau: int
    wau: int
    mau: int
    tasks_created: int
    tasks_completed: int
    focus_sessions: int
    focus_minutes: int


class RetentionBucket(BaseModel):
    eligible: int
    retained: int
    rate: float | None


class RetentionResponse(BaseModel):
    d1: RetentionBucket
    d7: RetentionBucket
    d30: RetentionBucket


class CohortRow(BaseModel):
    date: date
    size: int
    d1: int | None
    d7: int | None
    d30: int | None


class MetricsResponse(BaseModel):
    range: MetricRange
    totals: MetricTotals
    daily: list[DailyMetric]
    retention: RetentionResponse
    cohorts: list[CohortRow]


class FunnelStep(BaseModel):
    key: str
    count: int
    rate: float | None


class FunnelTotals(BaseModel):
    signup: int
    onboarding: int
    first_task: int
    first_completion: int
    first_focus: int
    assistant_used: int


class FunnelDaily(BaseModel):
    date: date
    signup: int
    onboarding: int
    first_task: int
    first_completion: int


class FunnelResponse(BaseModel):
    range: MetricRange
    totals: FunnelTotals
    steps: list[FunnelStep]
    daily: list[FunnelDaily]


def _bucket(eligible: int, retained: int) -> RetentionBucket:
    return RetentionBucket(
        eligible=eligible,
        retained=retained,
        rate=round(retained / eligible, 4) if eligible else None,
    )


@router.get("/metrics", response_model=MetricsResponse)
async def metrics(
    _auth: Annotated[AdminAuth, Depends(get_current_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query(ge=1, le=180)] = 30,
) -> MetricsResponse:
    tz = ZoneInfo(METRICS_TIMEZONE)
    end = datetime.now(tz).date()
    start = end - timedelta(days=days - 1)
    params = {"tz": METRICS_TIMEZONE, "start": start, "end": end}

    daily_rows = (
        await db.execute(
            text(
                f"""
                WITH days AS (
                    SELECT generate_series(
                        CAST(:start AS date), CAST(:end AS date), INTERVAL '1 day'
                    )::date AS day
                ),
                {_ACTIVITY_CTE},
                active AS (
                    SELECT day, count(DISTINCT app_user_id) AS n
                    FROM activity GROUP BY day
                ),
                new_users AS (
                    SELECT (created_at AT TIME ZONE :tz)::date AS day, count(*) AS n
                    FROM app_users GROUP BY 1
                ),
                created_tasks AS (
                    SELECT (created_at AT TIME ZONE :tz)::date AS day, count(*) AS n
                    FROM tasks WHERE deleted_at IS NULL GROUP BY 1
                ),
                done_tasks AS (
                    SELECT (completed_at AT TIME ZONE :tz)::date AS day, count(*) AS n
                    FROM tasks WHERE completed_at IS NOT NULL AND deleted_at IS NULL GROUP BY 1
                ),
                focus AS (
                    SELECT (completed_at AT TIME ZONE :tz)::date AS day,
                           count(*) AS n, sum(minutes) AS minutes
                    FROM focus_sessions GROUP BY 1
                )
                SELECT d.day,
                       COALESCE(nu.n, 0) AS new_users,
                       COALESCE(a.n, 0) AS active_users,
                       COALESCE(ct.n, 0) AS tasks_created,
                       COALESCE(dt.n, 0) AS tasks_completed,
                       COALESCE(f.n, 0) AS focus_sessions,
                       COALESCE(f.minutes, 0) AS focus_minutes
                FROM days d
                LEFT JOIN new_users nu ON nu.day = d.day
                LEFT JOIN active a ON a.day = d.day
                LEFT JOIN created_tasks ct ON ct.day = d.day
                LEFT JOIN done_tasks dt ON dt.day = d.day
                LEFT JOIN focus f ON f.day = d.day
                ORDER BY d.day
                """
            ),
            params,
        )
    ).all()

    daily = [
        DailyMetric(
            date=row.day,
            new_users=row.new_users,
            active_users=row.active_users,
            tasks_created=row.tasks_created,
            tasks_completed=row.tasks_completed,
            focus_sessions=row.focus_sessions,
            focus_minutes=row.focus_minutes,
        )
        for row in daily_rows
    ]

    totals_row = (
        await db.execute(
            text(
                f"""
                WITH {_ACTIVITY_CTE}
                SELECT
                    (SELECT count(*) FROM app_users) AS users_total,
                    (SELECT count(*) FROM app_users WHERE status = 'disabled') AS users_disabled,
                    (SELECT count(*) FROM app_users
                     WHERE (created_at AT TIME ZONE :tz)::date
                           BETWEEN :start AND :end) AS new_users,
                    (SELECT count(DISTINCT app_user_id) FROM activity
                     WHERE day >= CAST(:end AS date)) AS dau,
                    (SELECT count(DISTINCT app_user_id) FROM activity
                     WHERE day >= CAST(:end AS date) - 6) AS wau,
                    (SELECT count(DISTINCT app_user_id) FROM activity
                     WHERE day >= CAST(:end AS date) - 29) AS mau,
                    (SELECT count(*) FROM tasks
                     WHERE deleted_at IS NULL
                       AND (created_at AT TIME ZONE :tz)::date BETWEEN :start AND :end)
                        AS tasks_created,
                    (SELECT count(*) FROM tasks
                     WHERE completed_at IS NOT NULL AND deleted_at IS NULL
                       AND (completed_at AT TIME ZONE :tz)::date BETWEEN :start AND :end)
                        AS tasks_completed,
                    (SELECT count(*) FROM focus_sessions
                     WHERE (completed_at AT TIME ZONE :tz)::date BETWEEN :start AND :end)
                        AS focus_sessions,
                    (SELECT COALESCE(sum(minutes), 0) FROM focus_sessions
                     WHERE (completed_at AT TIME ZONE :tz)::date BETWEEN :start AND :end)
                        AS focus_minutes
                """
            ),
            params,
        )
    ).one()

    cohort_rows = (
        await db.execute(
            text(
                f"""
                WITH {_ACTIVITY_CTE},
                first_seen AS (
                    SELECT id AS app_user_id,
                           (created_at AT TIME ZONE :tz)::date AS cohort_day
                    FROM app_users
                ),
                daily AS (
                    SELECT DISTINCT app_user_id, day FROM activity
                )
                SELECT f.cohort_day AS cohort_day,
                       count(*) AS size,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM daily d
                               WHERE d.app_user_id = f.app_user_id
                                 AND d.day = f.cohort_day + 1
                           )
                       ) AS d1,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM daily d
                               WHERE d.app_user_id = f.app_user_id
                                 AND d.day = f.cohort_day + 7
                           )
                       ) AS d7,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM daily d
                               WHERE d.app_user_id = f.app_user_id
                                 AND d.day = f.cohort_day + 30
                           )
                       ) AS d30
                FROM first_seen f
                WHERE f.cohort_day BETWEEN :start AND :end
                GROUP BY f.cohort_day
                ORDER BY f.cohort_day
                """
            ),
            params,
        )
    ).all()

    eligible = {"d1": 0, "d7": 0, "d30": 0}
    retained = {"d1": 0, "d7": 0, "d30": 0}
    cohorts: list[CohortRow] = []
    for row in cohort_rows:
        age = (end - row.cohort_day).days
        cohorts.append(
            CohortRow(
                date=row.cohort_day,
                size=row.size,
                d1=row.d1 if age >= 1 else None,
                d7=row.d7 if age >= 7 else None,
                d30=row.d30 if age >= 30 else None,
            )
        )
        for key, offset in (("d1", 1), ("d7", 7), ("d30", 30)):
            if age >= offset:
                eligible[key] += row.size
                retained[key] += getattr(row, key)

    return MetricsResponse(
        range=MetricRange(days=days, start=start, end=end, timezone=METRICS_TIMEZONE),
        totals=MetricTotals(
            users_total=totals_row.users_total,
            users_disabled=totals_row.users_disabled,
            new_users=totals_row.new_users,
            dau=totals_row.dau,
            wau=totals_row.wau,
            mau=totals_row.mau,
            tasks_created=totals_row.tasks_created,
            tasks_completed=totals_row.tasks_completed,
            focus_sessions=totals_row.focus_sessions,
            focus_minutes=totals_row.focus_minutes,
        ),
        daily=daily,
        retention=RetentionResponse(
            d1=_bucket(eligible["d1"], retained["d1"]),
            d7=_bucket(eligible["d7"], retained["d7"]),
            d30=_bucket(eligible["d30"], retained["d30"]),
        ),
        cohorts=cohorts,
    )


def _rate(count: int, signup: int) -> float | None:
    return round(count / signup, 4) if signup else None


@router.get("/metrics/funnel", response_model=FunnelResponse)
async def metrics_funnel(
    _auth: Annotated[AdminAuth, Depends(get_current_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query(ge=1, le=180)] = 30,
) -> FunnelResponse:
    tz = ZoneInfo(METRICS_TIMEZONE)
    end = datetime.now(tz).date()
    start = end - timedelta(days=days - 1)
    params = {"tz": METRICS_TIMEZONE, "start": start, "end": end}

    rows = (
        await db.execute(
            text(
                """
                WITH cohort AS (
                    SELECT id, (created_at AT TIME ZONE :tz)::date AS day
                    FROM app_users
                    WHERE (created_at AT TIME ZONE :tz)::date BETWEEN :start AND :end
                )
                SELECT c.day,
                       count(*) AS signup,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM app_user_profiles p
                               WHERE p.app_user_id = c.id
                                 AND p.onboarding_completed_at IS NOT NULL
                           )
                       ) AS onboarding,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM tasks t
                               WHERE t.app_user_id = c.id AND t.deleted_at IS NULL
                           )
                       ) AS first_task,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM tasks t
                               WHERE t.app_user_id = c.id
                                 AND t.deleted_at IS NULL
                                 AND t.completed_at IS NOT NULL
                           )
                       ) AS first_completion,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM focus_sessions f
                               WHERE f.app_user_id = c.id
                           )
                       ) AS first_focus,
                       count(*) FILTER (
                           WHERE EXISTS (
                               SELECT 1 FROM assistant_usage a
                               WHERE a.app_user_id = c.id
                           )
                       ) AS assistant_used
                FROM cohort c
                GROUP BY c.day
                ORDER BY c.day
                """
            ),
            params,
        )
    ).all()

    daily = [
        FunnelDaily(
            date=row.day,
            signup=row.signup,
            onboarding=row.onboarding,
            first_task=row.first_task,
            first_completion=row.first_completion,
        )
        for row in rows
    ]
    totals = FunnelTotals(
        signup=sum(row.signup for row in rows),
        onboarding=sum(row.onboarding for row in rows),
        first_task=sum(row.first_task for row in rows),
        first_completion=sum(row.first_completion for row in rows),
        first_focus=sum(row.first_focus for row in rows),
        assistant_used=sum(row.assistant_used for row in rows),
    )
    steps = [
        FunnelStep(key="signup", count=totals.signup, rate=_rate(totals.signup, totals.signup)),
        FunnelStep(
            key="onboarding",
            count=totals.onboarding,
            rate=_rate(totals.onboarding, totals.signup),
        ),
        FunnelStep(
            key="first_task",
            count=totals.first_task,
            rate=_rate(totals.first_task, totals.signup),
        ),
        FunnelStep(
            key="first_completion",
            count=totals.first_completion,
            rate=_rate(totals.first_completion, totals.signup),
        ),
        FunnelStep(
            key="first_focus",
            count=totals.first_focus,
            rate=_rate(totals.first_focus, totals.signup),
        ),
        FunnelStep(
            key="assistant_used",
            count=totals.assistant_used,
            rate=_rate(totals.assistant_used, totals.signup),
        ),
    ]

    return FunnelResponse(
        range=MetricRange(days=days, start=start, end=end, timezone=METRICS_TIMEZONE),
        totals=totals,
        steps=steps,
        daily=daily,
    )
