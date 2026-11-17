"""G · Habits：习惯 CRUD、每日打卡与 G05 统计。"""

from datetime import date, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.services import habits

router = APIRouter(prefix="/app/habits", tags=["app-habits"])

HabitIcon = Literal[
    "run",
    "walk",
    "bike",
    "swim",
    "dumbbell",
    "stretch",
    "meditate",
    "book",
    "language",
    "journal",
    "music",
    "water",
    "food",
    "coffee",
    "pills",
    "sleep",
    "sun",
    "clean",
    "phone",
    "heart",
]
HabitSection = Literal["morning", "evening"]
HabitCadence = Literal["every_day", "weekdays", "three_per_week"]
HabitUnit = Literal[
    "none",
    "glasses",
    "pages",
    "mi",
    "minutes",
    "reps",
    "steps",
    "kcal",
    "servings",
]


class HabitLogOut(BaseModel):
    local_date: date
    value: int
    note: str
    done: bool


class HabitOut(BaseModel):
    id: UUID
    name: str
    icon: str
    section: str
    cadence: str
    goal: int
    unit: str
    progress: int
    done: bool
    streak: int
    best: int
    rate: int
    reminder_time: time | None
    on_calendar: bool
    heatmap: list[int]
    logs: list[HabitLogOut]


class WeekDayOut(BaseModel):
    date: date
    done: bool


class OverviewOut(BaseModel):
    timezone: str
    today: date
    today_index: int
    week: list[WeekDayOut]
    habits: list[HabitOut]


class RangeOut(BaseModel):
    completion: int
    delta: int
    series: list[float]


class StatsOut(BaseModel):
    timezone: str
    week: RangeOut
    month: RangeOut
    year: RangeOut


class HabitCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    icon: HabitIcon
    section: HabitSection = "morning"
    cadence: HabitCadence = "every_day"
    goal: int = Field(default=0, ge=0, le=20000)
    unit: HabitUnit = "none"
    reminder_time: time | None = None
    on_calendar: bool = False


class HabitUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    icon: HabitIcon | None = None
    section: HabitSection | None = None
    cadence: HabitCadence | None = None
    goal: int | None = Field(default=None, ge=0, le=20000)
    unit: HabitUnit | None = None
    reminder_time: time | None = None
    on_calendar: bool | None = None


class CheckInIn(BaseModel):
    value: int = Field(ge=0, le=20000)
    note: str = Field(default="", max_length=500)


def _view_out(view: habits.HabitView) -> HabitOut:
    return HabitOut(
        id=view.id,
        name=view.name,
        icon=view.icon,
        section=view.section,
        cadence=view.cadence,
        goal=view.goal,
        unit=view.unit,
        progress=view.progress,
        done=view.done,
        streak=view.streak,
        best=view.best,
        rate=view.rate,
        reminder_time=view.reminder_time,
        on_calendar=view.on_calendar,
        heatmap=view.heatmap,
        logs=[
            HabitLogOut(
                local_date=log.local_date,
                value=log.value,
                note=log.note,
                done=log.done,
            )
            for log in view.logs
        ],
    )


def _range_out(view: habits.RangeView) -> RangeOut:
    return RangeOut(
        completion=view.completion,
        delta=view.delta,
        series=view.series,
    )


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="习惯不存在")


def _invalid(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=message)


@router.get("", response_model=OverviewOut)
async def get_overview(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OverviewOut:
    zone, today, today_index, week, views = await habits.overview(db, auth.user.id)
    return OverviewOut(
        timezone=str(zone),
        today=today,
        today_index=today_index,
        week=[WeekDayOut(date=day.day, done=day.done) for day in week],
        habits=[_view_out(view) for view in views],
    )


@router.get("/stats", response_model=StatsOut)
async def get_stats(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> StatsOut:
    zone, ranges = await habits.stats(db, auth.user.id)
    return StatsOut(
        timezone=str(zone),
        week=_range_out(ranges["week"]),
        month=_range_out(ranges["month"]),
        year=_range_out(ranges["year"]),
    )


@router.post("", response_model=HabitOut, status_code=status.HTTP_201_CREATED)
async def create_habit(
    payload: HabitCreate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> HabitOut:
    try:
        view = await habits.create(
            db,
            auth.user.id,
            name=payload.name.strip(),
            icon=payload.icon,
            section=payload.section,
            cadence=payload.cadence,
            goal=payload.goal,
            unit=payload.unit,
            reminder_time=payload.reminder_time,
            on_calendar=payload.on_calendar,
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    return _view_out(view)


@router.patch("/{habit_id}", response_model=HabitOut)
async def update_habit(
    habit_id: UUID,
    payload: HabitUpdate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> HabitOut:
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and not str(changes["name"]).strip():
        raise _invalid("习惯名称不能为空")
    if "name" in changes:
        changes["name"] = str(changes["name"]).strip()
    try:
        view = await habits.update(db, auth.user.id, habit_id, changes)
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    return _view_out(view)


@router.delete("/{habit_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_habit(
    habit_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    try:
        await habits.remove(db, auth.user.id, habit_id)
    except LookupError as exc:
        raise _not_found() from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/{habit_id}/check-ins/today", response_model=HabitOut)
async def check_in_today(
    habit_id: UUID,
    payload: CheckInIn,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> HabitOut:
    try:
        view = await habits.check_in(
            db,
            auth.user.id,
            habit_id,
            value=payload.value,
            note=payload.note,
        )
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    return _view_out(view)
