from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.config import settings
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserProfile
from app.models.sharing import ProjectInvitation, ProjectMember
from app.models.task import (
    Project,
    ProjectSection,
    Task,
    TaskRecurrenceState,
    TaskSeries,
    TaskSubtask,
)
from app.services import plan_limits, search_events
from app.services import sharing as sharing_service
from app.services import task_recurrence as recurrence
from app.services import top3_annotations as top3_annotation_service
from app.services.activity import record_activity
from app.services.notifications import emit_notification, publish_notifications
from app.services.reminders import compute_remind_at, quiet_window_from_profile

router = APIRouter(prefix="/app", tags=["app-tasks"])

DEFAULT_SECTIONS = ("Brief", "Assets", "Comms", "Web", "Design")

ProjectIcon = Literal["home", "briefcase", "rocket", "heart", "book", "plane", "gift", "hash"]
ProjectColor = Literal["red", "orange", "green", "teal", "blue", "indigo", "purple", "pink"]
ProjectView = Literal["list", "board", "timeline"]
TodayGroup = Literal["top3", "later"]
Reminder = Literal["none", "at_time", "ten_minutes_before", "one_hour_before"]
RepeatKind = Literal["never", "daily", "weekdays", "weekly", "monthly", "custom"]
RepeatEnd = Literal["never", "on_date", "after_count"]
EditScope = Literal["this", "future"]


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _not_found(detail: str = "任务不存在") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


class SubtaskOut(BaseModel):
    id: UUID
    title: str
    done: bool
    position: int


class RecurrenceStateOut(BaseModel):
    local_date: date
    status: Literal["done", "skipped"]
    marked_at: datetime


class TaskOut(BaseModel):
    id: UUID
    context_on: date
    series_start_on: date | None = None
    missed_on: date | None = None
    recurrence_states: list[RecurrenceStateOut] = Field(default_factory=list)
    title: str
    description: str
    project_id: UUID | None
    project_name: str | None
    project_color: str | None
    section_id: UUID | None
    section_name: str | None
    priority: int
    done: bool
    completed_at: datetime | None
    skipped: bool
    skipped_at: datetime | None
    triaged: bool
    triaged_at: datetime | None
    today_group: str
    top3_on: date | None = None
    top3_position: int | None = None
    is_highlighted: bool
    series_id: UUID | None
    occurrence_on: date | None
    occurrence_index: int | None
    scheduled_on: date | None
    scheduled_time: str | None
    duration_minutes: int | None
    reminder: str
    remind_at_place: bool
    remind_at: datetime | None
    end_on: date | None = None
    daily_reminder_time: str | None = None
    daily_reminds: list[datetime] = Field(default_factory=list)
    repeat_kind: str
    repeat_weekdays: list[int]
    repeat_end: str
    repeat_end_on: date | None
    repeat_count: int | None
    labels: list[str]
    position: int
    assignee_id: UUID | None
    assignee_name: str | None
    subtasks: list[SubtaskOut]
    subtask_total: int
    subtask_done: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(
        cls,
        task: Task,
        *,
        on: date,
        series_start_on: date | None = None,
        missed_on: date | None = None,
        recurrence_states: list[RecurrenceStateOut] | None = None,
        occurrence_on: date | None = None,
        occurrence_index: int | None = None,
        done: bool | None = None,
        completed_at: datetime | None = None,
        skipped: bool | None = None,
        skipped_at: datetime | None = None,
        remind_at: datetime | None = None,
        daily_reminds: list[datetime] | None = None,
    ) -> "TaskOut":
        subtasks = list(task.subtasks)
        return cls(
            id=task.id,
            context_on=on,
            series_start_on=series_start_on,
            missed_on=missed_on,
            recurrence_states=recurrence_states or [],
            title=task.title,
            description=task.description,
            project_id=task.project_id,
            project_name=task.project.name if task.project else None,
            project_color=task.project.color if task.project else None,
            section_id=task.section_id,
            section_name=task.section.name if task.section else None,
            priority=task.priority,
            done=task.completed_at is not None if done is None else done,
            completed_at=task.completed_at if completed_at is None else completed_at,
            skipped=task.skipped_at is not None if skipped is None else skipped,
            skipped_at=task.skipped_at if skipped_at is None else skipped_at,
            triaged=task.triaged_at is not None,
            triaged_at=task.triaged_at,
            today_group=task.today_group,
            top3_on=task.top3_on,
            top3_position=task.top3_position,
            is_highlighted=task.is_highlighted,
            series_id=task.series_id,
            occurrence_on=(task.occurrence_on if occurrence_on is None else occurrence_on),
            occurrence_index=(
                task.occurrence_index if occurrence_index is None else occurrence_index
            ),
            scheduled_on=task.scheduled_on,
            scheduled_time=task.scheduled_time.strftime("%H:%M") if task.scheduled_time else None,
            duration_minutes=task.duration_minutes,
            reminder=task.reminder,
            remind_at_place=task.remind_at_place,
            remind_at=task.remind_at if remind_at is None else remind_at,
            end_on=task.end_on,
            daily_reminder_time=(
                task.daily_reminder_time.strftime("%H:%M") if task.daily_reminder_time else None
            ),
            daily_reminds=daily_reminds or [],
            repeat_kind=task.repeat_kind,
            repeat_weekdays=list(task.repeat_weekdays),
            repeat_end=task.repeat_end,
            repeat_end_on=task.repeat_end_on,
            repeat_count=task.repeat_count,
            labels=list(task.labels),
            position=task.position,
            assignee_id=task.assignee_user_id,
            assignee_name=task.assignee.display_name if task.assignee else None,
            subtasks=[
                SubtaskOut(
                    id=item.id,
                    title=item.title,
                    done=item.done,
                    position=item.position,
                )
                for item in subtasks
            ],
            subtask_total=len(subtasks),
            subtask_done=sum(1 for item in subtasks if item.done),
            created_at=task.created_at,
            updated_at=task.updated_at,
        )


class ProjectSectionOut(BaseModel):
    id: UUID
    name: str
    position: int


class ProjectOut(BaseModel):
    id: UUID
    name: str
    icon: str
    color: str
    default_view: str
    due_on: date | None
    position: int
    my_role: str
    shared: bool
    member_count: int
    pending_invite_count: int
    task_count: int
    done_count: int
    sections: list[ProjectSectionOut]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(
        cls,
        project: Project,
        *,
        my_role: str,
        member_count: int,
        pending_invite_count: int = 0,
        task_count: int = 0,
        done_count: int = 0,
    ) -> "ProjectOut":
        return cls(
            id=project.id,
            name=project.name,
            icon=project.icon,
            color=project.color,
            default_view=project.default_view,
            due_on=project.due_on,
            position=project.position,
            my_role=my_role,
            shared=(my_role != "owner" or member_count > 1 or pending_invite_count > 0),
            member_count=member_count,
            pending_invite_count=pending_invite_count,
            task_count=task_count,
            done_count=done_count,
            sections=[
                ProjectSectionOut(id=item.id, name=item.name, position=item.position)
                for item in project.sections
            ],
            created_at=project.created_at,
            updated_at=project.updated_at,
        )


class ProjectListOut(BaseModel):
    items: list[ProjectOut]


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    icon: ProjectIcon = "hash"
    color: ProjectColor = "blue"
    default_view: ProjectView = "list"
    due_on: date | None = None

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("项目名称不能为空")
        return stripped


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    icon: ProjectIcon | None = None
    color: ProjectColor | None = None
    default_view: ProjectView | None = None
    due_on: date | None = None

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("项目名称不能为空")
        return stripped


class SubtaskInput(BaseModel):
    id: UUID | None = None
    title: str = Field(min_length=1, max_length=240)
    done: bool = False

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("子任务标题不能为空")
        return stripped


class _TaskPayload(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    project_id: UUID | None = None
    section_id: UUID | None = None
    priority: int | None = Field(default=None, ge=1, le=4)
    scheduled_on: date | None = None
    end_on: date | None = None
    daily_reminder_time: time | None = None
    scheduled_time: time | None = None
    duration_minutes: int | None = Field(default=None, ge=5, le=1440)
    today_group: TodayGroup | None = None
    is_highlighted: bool | None = None
    reminder: Reminder | None = None
    remind_at_place: bool | None = None
    repeat_kind: RepeatKind | None = None
    repeat_weekdays: list[int] | None = None
    repeat_end: RepeatEnd | None = None
    repeat_end_on: date | None = None
    repeat_count: int | None = Field(default=None, ge=1, le=999)
    labels: list[str] | None = None
    triaged: bool | None = None
    done: bool | None = None
    assignee_user_id: UUID | None = None

    @field_validator("title")
    @classmethod
    def strip_task_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("任务标题不能为空")
        return stripped

    @field_validator("repeat_weekdays")
    @classmethod
    def valid_weekdays(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        if any(day < 1 or day > 7 for day in value):
            raise ValueError("重复星期必须在 1–7 之间")
        if len(set(value)) != len(value):
            raise ValueError("重复星期不能重复")
        return sorted(value)

    @field_validator("labels")
    @classmethod
    def valid_labels(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [item.strip() for item in value if item.strip()]
        if len(cleaned) > 12:
            raise ValueError("标签最多 12 个")
        if any(len(item) > 32 for item in cleaned):
            raise ValueError("单个标签最长 32 个字符")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("标签不能重复")
        return cleaned


class TaskCreate(_TaskPayload):
    title: str = Field(min_length=1, max_length=500)
    priority: int = Field(default=4, ge=1, le=4)
    today_group: TodayGroup = "later"
    reminder: Reminder = "at_time"
    remind_at_place: bool = False
    repeat_kind: RepeatKind = "never"
    repeat_weekdays: list[int] = Field(default_factory=list)
    repeat_end: RepeatEnd = "never"
    labels: list[str] = Field(default_factory=list)
    triaged: bool = False
    client_request_id: str | None = Field(default=None, max_length=64)


class TaskUpdate(_TaskPayload):
    subtasks: list[SubtaskInput] | None = None
    skipped: bool | None = None
    on: date | None = None
    scope: EditScope = "this"


class Top3Update(BaseModel):
    date: date
    task_ids: list[UUID] = Field(default_factory=list, max_length=3)

    @field_validator("task_ids")
    @classmethod
    def unique_task_ids(cls, value: list[UUID]) -> list[UUID]:
        if len(set(value)) != len(value):
            raise ValueError("同一个任务不能重复加入 Top 3")
        return value


class Top3Out(BaseModel):
    date: date
    items: list[TaskOut]


class Top3AnnotationsOut(BaseModel):
    date: date
    status: str
    reasons: dict[str, str] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    updated_at: datetime | None = None


MAX_SPAN_DAYS = 90


def _validate_schedule(scheduled_on: date | None, scheduled_time: time | None) -> None:
    if scheduled_time is not None and scheduled_on is None:
        raise _bad_request("设置具体时间时必须同时选择日期")


def _validate_span(
    *,
    scheduled_on: date | None,
    end_on: date | None,
    daily_reminder_time: time | None,
    repeat_kind: str,
    series_id: UUID | None = None,
) -> None:
    if end_on is None:
        if daily_reminder_time is not None:
            raise _bad_request("每日提醒时间需要任务有结束日期")
        return
    if scheduled_on is None:
        raise _bad_request("区间任务必须选择开始日期")
    if end_on < scheduled_on:
        raise _bad_request("结束日期不能早于开始日期")
    if (end_on - scheduled_on).days + 1 > MAX_SPAN_DAYS:
        raise _bad_request(f"任务区间最多 {MAX_SPAN_DAYS} 天")
    if daily_reminder_time is not None and scheduled_on is None:
        raise _bad_request("每日提醒时间需要任务有开始日期")
    if repeat_kind != "never":
        raise _bad_request("区间任务暂不支持重复规则")
    if series_id is not None:
        raise _bad_request("重复任务系列不能改成区间任务")


def _span_reminder_time(task: Task) -> time | None:
    return task.daily_reminder_time or task.scheduled_time


def _reminder_days(
    *,
    scheduled_on: date | None,
    end_on: date | None,
    reminder: str,
    remind_at: datetime | None,
    timezone: str,
    now: datetime,
    repeat_rule: recurrence.RecurrenceRule | None = None,
) -> set[date]:
    """这次操作会在哪些自然日新增提醒；额度按天独立计算。"""
    if reminder == "none" or scheduled_on is None:
        return set()
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("Asia/Shanghai")
    days: set[date] = set()
    today = now.astimezone(zone).date()
    if repeat_rule is not None:
        # 无限重复只能预扣一个有限窗口；避免仅检查下一个 occurrence 而放行后续超额。
        horizon = min(
            repeat_rule.last_on or today + timedelta(days=366),
            today + timedelta(days=366),
        )
        for day in recurrence.iter_occurrences(
            repeat_rule, start=max(today, repeat_rule.start_on), end=horizon
        ):
            days.add(day)
    if remind_at is not None and remind_at >= now:
        days.add(remind_at.astimezone(zone).date())
    if end_on is not None:
        day = max(scheduled_on + timedelta(days=1), today)
        while day <= end_on:
            days.add(day)
            day += timedelta(days=1)
    return days


async def _task_out(
    db: AsyncSession,
    task: Task,
    *,
    user_id: UUID,
    on: date | None = None,
    states: dict[date, TaskRecurrenceState] | None = None,
    reminder_prefs: tuple[str, tuple[time, time] | None] | None = None,
) -> TaskOut:
    if reminder_prefs is None:
        reminder_prefs = await _user_reminder_prefs(db, task.app_user_id)
    timezone, quiet_window = reminder_prefs
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("Asia/Shanghai")
    context_on = on or datetime.now(UTC).astimezone(zone).date()
    rule = recurrence.rule_for_task(task)
    if rule is None:
        out = TaskOut.from_model(task, on=context_on)
        if (
            task.end_on is not None
            and task.reminder != "none"
            and task.scheduled_on is not None
            and task.completed_at is None
            and task.skipped_at is None
        ):
            first = max(task.scheduled_on + timedelta(days=1), context_on)
            reminder_time = _span_reminder_time(task)
            out.daily_reminds = [
                remind_at
                for day in (context_on + timedelta(days=offset) for offset in range(MAX_SPAN_DAYS))
                if first <= day <= task.end_on
                if (
                    remind_at := compute_remind_at(
                        day, reminder_time, task.reminder, timezone, quiet_window
                    )
                )
                is not None
            ]
        return out

    if states is None:
        states = (await recurrence.load_recurrence_states(db, [task.id])).get(task.id, {})
    status = recurrence.state_status(states, context_on)
    index = recurrence.occurrence_index(rule, context_on)
    window_start = context_on - timedelta(days=366)
    window_end = context_on + timedelta(days=366)
    visible_states = [
        RecurrenceStateOut(
            local_date=state.local_date,
            status=state.status,
            marked_at=state.marked_at,
        )
        for state in sorted(states.values(), key=lambda item: item.local_date)
        if window_start <= state.local_date <= window_end
    ]
    out = TaskOut.from_model(
        task,
        on=context_on,
        series_start_on=rule.start_on,
        missed_on=recurrence.missed_on(rule, context_on, states),
        recurrence_states=visible_states,
        done=status == "done",
        completed_at=states[context_on].marked_at if status == "done" else None,
        skipped=status == "skipped",
        skipped_at=states[context_on].marked_at if status == "skipped" else None,
    )
    # occurrence_on/index 是上下文日期的虚拟值；非 occurrence 日期必须为 null。
    out.occurrence_on = context_on if index is not None else None
    out.occurrence_index = index
    out.scheduled_on = rule.start_on
    if task.reminder != "none":
        pending_days = [
            day
            for day in recurrence.iter_occurrences(
                rule, start=context_on, end=context_on + timedelta(days=366 * 8)
            )
            if recurrence.state_status(states, day) is None
        ]
        reminders = [
            remind_at
            for day in pending_days[:91]
            if (
                remind_at := compute_remind_at(
                    day, task.scheduled_time, task.reminder, timezone, quiet_window
                )
            )
            is not None
        ]
        out.remind_at = reminders[0] if reminders else None
        out.daily_reminds = reminders[1:91]
    else:
        out.remind_at = None
        out.daily_reminds = []
    return out


def _normalise_repeat(
    *,
    kind: str,
    weekdays: list[int],
    end: str,
    end_on: date | None,
    count: int | None,
) -> tuple[list[int], date | None, int | None]:
    if kind == "never":
        return [], None, None
    if kind == "custom" and not weekdays:
        raise _bad_request("自定义重复至少要选择一天")
    if end == "on_date" and end_on is None:
        raise _bad_request("重复结束日期不能为空")
    if end == "after_count" and count is None:
        raise _bad_request("重复次数不能为空")
    normalised_weekdays = sorted(weekdays) if kind == "custom" else []
    return (
        normalised_weekdays,
        end_on if end == "on_date" else None,
        count if end == "after_count" else None,
    )


async def _user_timezone(db: AsyncSession, user_id: UUID) -> str:
    timezone, _ = await _user_reminder_prefs(db, user_id)
    return timezone


async def _user_reminder_prefs(
    db: AsyncSession, user_id: UUID
) -> tuple[str, tuple[time, time] | None]:
    profile = await db.get(AppUserProfile, user_id)
    if profile is None:
        return "Asia/Shanghai", None
    return (
        profile.timezone or "Asia/Shanghai",
        quiet_window_from_profile(profile),
    )


def _series_from_task(task: Task, *, timezone: str) -> TaskSeries:
    return TaskSeries(
        app_user_id=task.app_user_id,
        project_id=task.project_id,
        section_id=task.section_id,
        title=task.title,
        description=task.description,
        priority=task.priority,
        today_group=task.today_group,
        scheduled_time=task.scheduled_time,
        duration_minutes=task.duration_minutes,
        reminder=task.reminder,
        remind_at_place=task.remind_at_place,
        repeat_kind=task.repeat_kind,
        repeat_weekdays=list(task.repeat_weekdays),
        repeat_end=task.repeat_end,
        repeat_end_on=task.repeat_end_on,
        repeat_count=task.repeat_count,
        labels=list(task.labels),
        start_on=task.scheduled_on or date.today(),
        timezone=timezone,
    )


def _sync_series_from_task(series: TaskSeries, task: Task, *, start_on: date | None) -> None:
    series.project_id = task.project_id
    series.section_id = task.section_id
    series.title = task.title
    series.description = task.description
    series.priority = task.priority
    series.today_group = task.today_group
    series.scheduled_time = task.scheduled_time
    series.duration_minutes = task.duration_minutes
    series.reminder = task.reminder
    series.remind_at_place = task.remind_at_place
    series.repeat_kind = task.repeat_kind
    series.repeat_weekdays = list(task.repeat_weekdays)
    series.repeat_end = task.repeat_end
    series.repeat_end_on = task.repeat_end_on
    series.repeat_count = task.repeat_count
    series.labels = list(task.labels)
    if start_on is not None:
        series.start_on = start_on


async def _next_position(db: AsyncSession, user_id: UUID) -> int:
    max_position = await db.scalar(
        select(func.coalesce(func.max(Task.position), -1)).where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
        )
    )
    return int(max_position or 0) + 1


async def _resolve_project_section(
    db: AsyncSession,
    user_id: UUID,
    project_id: UUID | None,
    section_id: UUID | None,
) -> tuple[UUID | None, UUID | None]:
    if project_id is None:
        if section_id is not None:
            raise _bad_request("分区必须属于一个项目")
        return None, None

    access = await sharing_service.project_access(db, user_id, project_id, minimum="editor")
    if section_id is not None:
        section = await db.get(ProjectSection, section_id)
        if section is None or section.project_id != access.project.id:
            raise _bad_request("分区不属于该项目")
        return access.project.id, section.id
    if access.project.sections:
        return access.project.id, access.project.sections[0].id
    return access.project.id, None


async def _reload_project(db: AsyncSession, user_id: UUID, project_id: UUID) -> Project:
    db.expire_all()
    return (await sharing_service.project_access(db, user_id, project_id)).project


async def _accessible_task(db: AsyncSession, user_id: UUID, task_id: UUID) -> Task:
    result = await db.execute(
        select(Task)
        .outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Task.project_id,
                ProjectMember.app_user_id == user_id,
            ),
        )
        .where(
            Task.id == task_id,
            Task.deleted_at.is_(None),
            or_(Task.app_user_id == user_id, ProjectMember.app_user_id == user_id),
        )
    )
    task = result.scalar_one_or_none()
    if task is None:
        raise _not_found()
    return task


async def _reload_task(db: AsyncSession, user_id: UUID, task_id: UUID) -> Task:
    db.expire_all()
    return await _accessible_task(db, user_id, task_id)


async def _resolve_assignee(
    db: AsyncSession,
    *,
    task_user_id: UUID,
    project_id: UUID | None,
    assignee_id: UUID | None,
) -> UUID | None:
    if assignee_id is None:
        return None
    if not await sharing_service.assignee_allowed(db, task_user_id, project_id, assignee_id):
        raise _bad_request("负责人必须是项目成员")
    return assignee_id


async def _notify_task_assignment(db: AsyncSession, *, actor: AppUser, task: Task) -> None:
    assignee_id = task.assignee_user_id
    if assignee_id is None or assignee_id == actor.id:
        return
    enabled = await db.scalar(
        select(AppUserProfile.assigned_to_me_enabled).where(
            AppUserProfile.app_user_id == assignee_id
        )
    )
    if enabled is False:
        return
    project_name = None
    if task.project_id is not None:
        project_name = await db.scalar(select(Project.name).where(Project.id == task.project_id))
    body = f"{actor.display_name} 指派给你任务「{task.title}」"
    if project_name:
        body = f"{actor.display_name} 在项目「{project_name}」中指派给你任务「{task.title}」"
    item = await emit_notification(
        db,
        app_user_id=assignee_id,
        kind="task_assigned",
        title="新任务指派",
        body=body,
        dedupe_key=f"task_assigned:{task.id}:{int(datetime.now(UTC).timestamp() * 1000)}",
        task_id=task.id,
        data={
            "task_id": str(task.id),
            "project_id": str(task.project_id) if task.project_id else None,
        },
    )
    await db.commit()
    if item is not None:
        await publish_notifications(db, [item])


async def _clear_other_highlights(
    db: AsyncSession,
    user_id: UUID,
    scheduled_on: date | None,
    *,
    keep_id: UUID,
) -> None:
    if scheduled_on is None:
        return
    await db.execute(
        update(Task)
        .where(
            Task.app_user_id == user_id,
            Task.deleted_at.is_(None),
            Task.scheduled_on == scheduled_on,
            Task.id != keep_id,
            Task.is_highlighted.is_(True),
        )
        .values(is_highlighted=False)
    )


async def _project_counts(db: AsyncSession, project_ids: list[UUID]) -> dict[UUID, tuple[int, int]]:
    return await recurrence.project_completion_counts(db, project_ids)


async def _project_member_counts(db: AsyncSession, project_ids: list[UUID]) -> dict[UUID, int]:
    if not project_ids:
        return {}
    result = await db.execute(
        select(ProjectMember.project_id, func.count(ProjectMember.app_user_id))
        .where(ProjectMember.project_id.in_(project_ids))
        .group_by(ProjectMember.project_id)
    )
    return {project_id: int(count) for project_id, count in result.all()}


async def _project_invite_counts(db: AsyncSession, project_ids: list[UUID]) -> dict[UUID, int]:
    if not project_ids:
        return {}
    result = await db.execute(
        select(ProjectInvitation.project_id, func.count(ProjectInvitation.id))
        .where(
            ProjectInvitation.project_id.in_(project_ids),
            ProjectInvitation.status == "pending",
        )
        .group_by(ProjectInvitation.project_id)
    )
    return {project_id: int(count) for project_id, count in result.all()}


@router.get("/projects", response_model=ProjectListOut)
async def list_projects(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectListOut:
    accessible = await sharing_service.accessible_projects(db, auth.user.id)
    project_ids = [project.id for project, _ in accessible]
    counts = await _project_counts(db, project_ids)
    members = await _project_member_counts(db, project_ids)
    invites = await _project_invite_counts(db, project_ids)
    return ProjectListOut(
        items=[
            ProjectOut.from_model(
                project,
                my_role=role,
                member_count=members.get(project.id, 1),
                pending_invite_count=invites.get(project.id, 0),
                task_count=counts.get(project.id, (0, 0))[0],
                done_count=counts.get(project.id, (0, 0))[1],
            )
            for project, role in accessible
        ]
    )


@router.post("/projects", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
async def create_project(
    payload: ProjectCreate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectOut:
    max_position = await db.scalar(
        select(func.coalesce(func.max(Project.position), -1)).where(
            Project.app_user_id == auth.user.id,
            Project.deleted_at.is_(None),
        )
    )
    project = Project(
        app_user_id=auth.user.id,
        name=payload.name,
        icon=payload.icon,
        color=payload.color,
        default_view=payload.default_view,
        due_on=payload.due_on,
        position=int(max_position or 0) + 1,
    )
    db.add(project)
    await db.flush()
    db.add(
        ProjectMember(
            project_id=project.id,
            app_user_id=auth.user.id,
            role="owner",
        )
    )
    for index, name in enumerate(DEFAULT_SECTIONS):
        db.add(ProjectSection(project_id=project.id, name=name, position=index))
    await db.commit()
    await search_events.project_changed(project.id)
    return ProjectOut.from_model(
        await _reload_project(db, auth.user.id, project.id),
        my_role="owner",
        member_count=1,
    )


@router.patch("/projects/{project_id}", response_model=ProjectOut)
async def update_project(
    project_id: UUID,
    payload: ProjectUpdate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectOut:
    access = await sharing_service.project_access(db, auth.user.id, project_id, minimum="owner")
    project = access.project
    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        if field == "name" and value is None:
            continue
        setattr(project, field, value)
    await db.commit()
    await search_events.project_changed(project.id)
    project = await _reload_project(db, auth.user.id, project.id)
    counts = await _project_counts(db, [project.id])
    members = await _project_member_counts(db, [project.id])
    invites = await _project_invite_counts(db, [project.id])
    total, done = counts.get(project.id, (0, 0))
    return ProjectOut.from_model(
        project,
        my_role=access.role,
        member_count=members.get(project.id, 1),
        pending_invite_count=invites.get(project.id, 0),
        task_count=total,
        done_count=done,
    )


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    access = await sharing_service.project_access(db, auth.user.id, project_id, minimum="owner")
    project = access.project
    now = datetime.now(UTC)
    project.deleted_at = now
    await db.execute(
        update(Task)
        .where(
            Task.project_id == project.id,
            Task.deleted_at.is_(None),
        )
        .values(deleted_at=now)
    )
    await db.execute(
        update(TaskSeries)
        .where(
            TaskSeries.project_id == project.id,
            TaskSeries.deleted_at.is_(None),
        )
        .values(deleted_at=now)
    )
    await db.commit()
    await search_events.project_removed(project.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/tasks", response_model=list[TaskOut])
async def list_tasks(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    project_id: UUID | None = None,
    unprojected: bool = False,
    completed: bool | None = None,
    on: date | None = None,
    scheduled_on: date | None = None,
    scheduled_from: date | None = None,
    scheduled_to: date | None = None,
    untriaged: bool | None = None,
    include_skipped: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 500,
) -> list[TaskOut]:
    conditions = [Task.deleted_at.is_(None)]
    if project_id is not None:
        # 项目内任务对所有成员可见；个人查询仍然只看自己创建的任务。
        await sharing_service.project_access(db, auth.user.id, project_id)
        conditions.append(Task.project_id == project_id)
    else:
        # 默认列表要看「我创建的」+「指派给我且我仍是项目成员的任务」。
        conditions.append(
            or_(
                Task.app_user_id == auth.user.id,
                and_(
                    Task.assignee_user_id == auth.user.id,
                    Task.project_id.in_(
                        select(ProjectMember.project_id).where(
                            ProjectMember.app_user_id == auth.user.id
                        )
                    ),
                ),
            )
        )
        if unprojected:
            conditions.append(Task.project_id.is_(None))
    if completed is not None:
        conditions.append(
            or_(
                Task.series_id.is_not(None),
                Task.completed_at.is_not(None) if completed else Task.completed_at.is_(None),
            )
        )
    if scheduled_on is not None:
        conditions.append(
            or_(
                Task.series_id.is_not(None),
                and_(
                    Task.scheduled_on <= scheduled_on,
                    or_(Task.end_on.is_(None), Task.end_on >= scheduled_on),
                ),
            )
        )
    if scheduled_from is not None:
        conditions.append(
            or_(
                Task.series_id.is_not(None),
                func.coalesce(Task.end_on, Task.scheduled_on) >= scheduled_from,
            )
        )
    if scheduled_to is not None:
        conditions.append(or_(Task.series_id.is_not(None), Task.scheduled_on <= scheduled_to))
    if untriaged is not None:
        conditions.append(Task.triaged_at.is_(None) if untriaged else Task.triaged_at.is_not(None))
    if completed is not False and not await plan_limits.is_pro(db, auth.user.id):
        # 免费版只保留最近 7 天历史；进行中的任务与活跃系列始终可见。
        conditions.append(
            or_(
                Task.series_id.is_not(None),
                Task.completed_at.is_(None),
                Task.completed_at >= plan_limits.free_history_start(),
            )
        )

    result = await db.execute(
        select(Task)
        .where(*conditions)
        .order_by(
            Task.position,
            Task.scheduled_time.asc().nulls_last(),
            Task.created_at,
        )
    )
    candidates = list(result.scalars().all())
    creator_ids = {task.app_user_id for task in candidates}
    profiles = {
        user_id: timezone
        for user_id, timezone in (
            await db.execute(
                select(AppUserProfile.app_user_id, AppUserProfile.timezone).where(
                    AppUserProfile.app_user_id.in_(creator_ids)
                )
            )
        ).all()
    }
    prefs: dict[UUID, tuple[str, tuple[time, time] | None]] = {}
    context_days: dict[UUID, date] = {}
    for task in candidates:
        if task.app_user_id not in prefs:
            prefs[task.app_user_id] = await _user_reminder_prefs(db, task.app_user_id)
        timezone = prefs[task.app_user_id][0]
        try:
            zone = ZoneInfo(timezone or profiles.get(task.app_user_id) or "Asia/Shanghai")
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo("Asia/Shanghai")
        context_days[task.id] = on or datetime.now(UTC).astimezone(zone).date()
    states = await recurrence.load_recurrence_states(db, [task.id for task in candidates])

    def matches(task: Task) -> bool:
        day = context_days[task.id]
        rule = recurrence.rule_for_task(task)
        task_states = states.get(task.id, {})
        if rule is not None:
            status = recurrence.state_status(task_states, day)
            if (
                not include_skipped
                and status == "skipped"
                and (
                    completed is False
                    or scheduled_on is not None
                    or scheduled_from is not None
                    or scheduled_to is not None
                )
            ):
                return False
            if completed is not None and (status == "done") != completed:
                return False
            if scheduled_on is not None and not recurrence.is_occurrence(rule, scheduled_on):
                return False
            if scheduled_from is not None or scheduled_to is not None:
                lower = max(rule.start_on, scheduled_from or rule.start_on)
                upper = min(scheduled_to or date.max, rule.last_on or date.max)
                first = recurrence.next_occurrence(rule, lower, include_on=True)
                if first is None or first > upper:
                    return False
            return True
        if not include_skipped and task.skipped_at is not None:
            return False
        if scheduled_on is not None and not (
            task.scheduled_on is not None
            and task.scheduled_on <= scheduled_on
            and (task.end_on is None or task.end_on >= scheduled_on)
        ):
            return False
        if scheduled_from is not None:
            last = task.end_on or task.scheduled_on
            if last is None or last < scheduled_from:
                return False
        if scheduled_to is not None:
            if task.scheduled_on is None or task.scheduled_on > scheduled_to:
                return False
        return True

    items = [task for task in candidates if matches(task)]
    today = context_days[items[0].id] if items and on is None else on
    selected = items[:limit]
    if len(items) >= limit and today is not None:
        # 列表被 limit 截断时，当天 Top 3 可能排在截断线之外被漏掉。
        extra = [
            task
            for task in items[limit:]
            if task.today_group == "top3"
            and task.top3_on == today
            and task.id not in {item.id for item in selected}
        ][:3]
        selected.extend(extra)
    return [
        await _task_out(
            db,
            task,
            user_id=auth.user.id,
            on=context_days[task.id],
            states=states.get(task.id, {}),
            reminder_prefs=prefs[task.app_user_id],
        )
        for task in selected
    ]


@router.put("/top3", response_model=Top3Out)
async def replace_top3(
    payload: Top3Update,
    background: BackgroundTasks,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Top3Out:
    """原子替换某一天的 Top 3：设组、排序、清理旧成员。"""
    user_id = auth.user.id
    if len(payload.task_ids) > 3:
        raise _bad_request("Top 3 最多只能选 3 个任务")

    tasks: list[Task] = []
    for task_id in payload.task_ids:
        task = await _accessible_task(db, user_id, task_id)
        if not await sharing_service.task_write_access(
            db, user_id, task.app_user_id, task.project_id
        ):
            raise sharing_service.forbidden("当前角色只能查看项目任务")
        rule = recurrence.rule_for_task(task)
        if rule is not None:
            if not recurrence.is_occurrence(rule, payload.date):
                raise _bad_request("该日期不是重复任务的计划日期")
            states = await recurrence.load_recurrence_states(
                db, [task.id], start=payload.date, end=payload.date
            )
            status = recurrence.state_status(states.get(task.id, {}), payload.date)
            if status == "done":
                raise _bad_request("已完成的任务不能加入 Top 3")
            if status == "skipped":
                raise _bad_request("已跳过的任务不能加入 Top 3")
        elif task.completed_at is not None:
            raise _bad_request("已完成的任务不能加入 Top 3")
        elif task.skipped_at is not None:
            raise _bad_request("已跳过的任务不能加入 Top 3")
        tasks.append(task)

    for task in tasks:
        # 重复任务的开始日期是系列锚点，Top3 只改变入选日期，不挪动锚点。
        if recurrence.rule_for_task(task) is None and _advance_for_top3(task, payload.date):
            timezone, quiet_window = await _user_reminder_prefs(db, task.app_user_id)
            task.remind_at = compute_remind_at(
                task.scheduled_on,
                task.daily_reminder_time or task.scheduled_time,
                task.reminder,
                timezone,
                quiet_window,
            )

    await _replace_top3(db, user_id=user_id, day=payload.date, tasks=tasks)
    ordered_ids = [task.id for task in tasks]
    # 组成变了就作废当天的注解：旧理由解释的是另一批任务，留着会误导用户。
    if settings.top3_annotations_enabled:
        await top3_annotation_service.invalidate_if_changed(
            db, user_id, payload.date, set(ordered_ids)
        )
    await db.commit()

    # 注解只负责解释，放在响应之后异步预生成；失败不影响本次保存。
    if settings.top3_annotations_enabled:
        background.add_task(top3_annotation_service.prewarm_annotations, user_id, payload.date)

    items: list[TaskOut] = []
    for task_id in ordered_ids:
        reloaded = await _reload_task(db, user_id, task_id)
        items.append(await _task_out(db, reloaded, user_id=user_id, on=payload.date))
    return Top3Out(date=payload.date, items=items)


@router.get("/top3/annotations", response_model=Top3AnnotationsOut)
async def get_top3_annotations(
    background: BackgroundTasks,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    day: Annotated[date, Query(alias="date")],
) -> Top3AnnotationsOut:
    """返回某天的 Top 3 注解；缺失时触发一次后台预生成。"""
    if not settings.top3_annotations_enabled:
        return Top3AnnotationsOut(date=day, status="disabled")
    row = await top3_annotation_service.get_annotations(db, auth.user.id, day)
    if row is None:
        background.add_task(top3_annotation_service.prewarm_annotations, auth.user.id, day)
        return Top3AnnotationsOut(date=day, status="pending")
    return Top3AnnotationsOut(
        date=row.day,
        status=row.status,
        reasons=row.reasons or {},
        flags=row.flags or [],
        updated_at=row.updated_at,
    )


def _advance_for_top3(task: Task, day: date) -> bool:
    """把无日期 / 未来的任务提前到目标日；日期已到的任务不动。"""
    if task.scheduled_on is None:
        task.scheduled_on = day
        return True
    if task.scheduled_on > day:
        delta = day - task.scheduled_on
        task.scheduled_on = day
        if task.end_on is not None:
            task.end_on = task.end_on + delta
        return True
    return False


async def _replace_top3(
    db: AsyncSession,
    *,
    user_id: UUID,
    day: date,
    tasks: list[Task],
) -> None:
    keep_ids = [task.id for task in tasks]
    conditions = [
        Task.top3_on == day,
        Task.today_group == "top3",
        or_(Task.app_user_id == user_id, Task.assignee_user_id == user_id),
    ]
    if keep_ids:
        conditions.append(Task.id.not_in(keep_ids))
    await db.execute(
        update(Task)
        .where(*conditions)
        .values(today_group="later", top3_on=None, top3_position=None)
    )
    for index, task in enumerate(tasks, start=1):
        task.today_group = "top3"
        task.top3_on = day
        task.top3_position = index


async def _limit_legacy_top3(
    db: AsyncSession,
    *,
    user_id: UUID,
    day: date,
    keep: Task,
) -> None:
    """旧的 today_group 写入路径也要守住每天 3 条的上限。"""
    result = await db.execute(
        select(Task)
        .where(
            Task.top3_on == day,
            Task.today_group == "top3",
            or_(Task.app_user_id == user_id, Task.assignee_user_id == user_id),
        )
        .order_by(Task.top3_position.asc().nulls_last(), Task.position)
    )
    others = [task for task in result.scalars().all() if task.id != keep.id]
    await _replace_top3(db, user_id=user_id, day=day, tasks=[*others[:2], keep])


@router.get("/tasks/{task_id}", response_model=TaskOut)
async def get_task(
    task_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    on: date | None = None,
) -> TaskOut:
    task = await _accessible_task(db, auth.user.id, task_id)
    return await _task_out(db, task, user_id=auth.user.id, on=on)


@router.post("/tasks", response_model=TaskOut, status_code=status.HTTP_201_CREATED)
async def create_task(
    payload: TaskCreate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    if payload.client_request_id:
        existing = await db.scalar(
            select(Task).where(
                Task.app_user_id == auth.user.id,
                Task.client_request_id == payload.client_request_id,
            )
        )
        if existing is not None:
            if existing.deleted_at is not None:
                raise _bad_request("该请求已用于一条已删除任务")
            return await _task_out(db, existing, user_id=auth.user.id)

    _validate_schedule(payload.scheduled_on, payload.scheduled_time)
    _validate_span(
        scheduled_on=payload.scheduled_on,
        end_on=payload.end_on,
        daily_reminder_time=payload.daily_reminder_time,
        repeat_kind=payload.repeat_kind,
    )
    weekdays, repeat_end_on, repeat_count = _normalise_repeat(
        kind=payload.repeat_kind,
        weekdays=payload.repeat_weekdays,
        end=payload.repeat_end,
        end_on=payload.repeat_end_on,
        count=payload.repeat_count,
    )
    repeat_end = payload.repeat_end if payload.repeat_kind != "never" else "never"
    if payload.repeat_kind != "never" and payload.scheduled_on is None:
        raise _bad_request("重复任务必须选择开始日期")
    if (
        repeat_end_on is not None
        and payload.scheduled_on is not None
        and repeat_end_on < payload.scheduled_on
    ):
        raise _bad_request("重复结束日期不能早于开始日期")
    project_id, section_id = await _resolve_project_section(
        db, auth.user.id, payload.project_id, payload.section_id
    )
    assignee_id = await _resolve_assignee(
        db,
        task_user_id=auth.user.id,
        project_id=project_id,
        assignee_id=payload.assignee_user_id,
    )
    max_position = await db.scalar(
        select(func.coalesce(func.max(Task.position), -1)).where(
            Task.app_user_id == auth.user.id,
            Task.deleted_at.is_(None),
        )
    )
    now = datetime.now(UTC)
    timezone, quiet_window = await _user_reminder_prefs(db, auth.user.id)
    reminder_time = payload.daily_reminder_time or payload.scheduled_time
    remind_at = compute_remind_at(
        payload.scheduled_on,
        reminder_time,
        payload.reminder,
        timezone,
        quiet_window,
    )
    days = _reminder_days(
        scheduled_on=payload.scheduled_on,
        end_on=payload.end_on,
        reminder=payload.reminder,
        remind_at=remind_at,
        timezone=timezone,
        now=now,
        repeat_rule=(
            recurrence.RecurrenceRule.from_values(
                kind=payload.repeat_kind,
                start_on=payload.scheduled_on,
                weekdays=weekdays,
                end=repeat_end,
                end_on=repeat_end_on,
                count=repeat_count,
            )
            if payload.repeat_kind != "never"
            else None
        ),
    )
    if days:
        await plan_limits.ensure_reminder_capacity(db, auth.user.id, days=days, now=now)
    task = Task(
        app_user_id=auth.user.id,
        project_id=project_id,
        section_id=section_id,
        title=payload.title,
        description=payload.description or "",
        priority=payload.priority,
        today_group=payload.today_group,
        top3_on=payload.scheduled_on if payload.today_group == "top3" else None,
        is_highlighted=bool(payload.is_highlighted),
        scheduled_on=payload.scheduled_on,
        end_on=payload.end_on,
        daily_reminder_time=payload.daily_reminder_time,
        scheduled_time=payload.scheduled_time,
        duration_minutes=payload.duration_minutes,
        reminder=payload.reminder,
        remind_at_place=payload.remind_at_place,
        remind_at=remind_at,
        repeat_kind=payload.repeat_kind,
        repeat_weekdays=weekdays,
        repeat_end=repeat_end,
        repeat_end_on=repeat_end_on,
        repeat_count=repeat_count,
        labels=payload.labels,
        position=int(max_position or 0) + 1,
        assignee_user_id=assignee_id,
        client_request_id=payload.client_request_id,
        triaged_at=now if payload.triaged else None,
    )
    db.add(task)
    try:
        await db.flush()
        if task.repeat_kind != "never":
            series = _series_from_task(task, timezone=timezone)
            db.add(series)
            await db.flush()
            task.series_id = series.id
            task.occurrence_on = task.scheduled_on
            task.occurrence_index = 1
            await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise _bad_request("重复的任务请求") from exc
    if task.today_group == "top3" and task.scheduled_on is not None:
        await _limit_legacy_top3(db, user_id=auth.user.id, day=task.scheduled_on, keep=task)
    if task.is_highlighted:
        await _clear_other_highlights(db, auth.user.id, task.scheduled_on, keep_id=task.id)
    await record_activity(
        db,
        task_id=task.id,
        actor=auth.user,
        kind="created",
        summary="创建了任务",
        data={"project_id": str(task.project_id) if task.project_id else None},
    )
    await db.commit()
    await search_events.task_changed(task.id, series_ids={task.series_id})
    await _notify_task_assignment(db, actor=auth.user, task=task)
    user_id = auth.user.id
    return await _task_out(db, await _reload_task(db, user_id, task.id), user_id=user_id)


@router.patch("/tasks/{task_id}", response_model=TaskOut)
async def update_task(
    task_id: UUID,
    payload: TaskUpdate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    task = await _accessible_task(db, auth.user.id, task_id)
    if not await sharing_service.task_write_access(
        db, auth.user.id, task.app_user_id, task.project_id
    ):
        raise sharing_service.forbidden("当前角色只能查看项目任务")
    previous_assignee = task.assignee_user_id
    previous_series_id = task.series_id
    before_kind = {
        "completed": task.completed_at is not None,
        "skipped": task.skipped_at is not None,
        "scheduled_on": task.scheduled_on,
        "scheduled_time": task.scheduled_time,
        "project_id": task.project_id,
        "title": task.title,
        "description": task.description,
        "priority": task.priority,
    }
    data = payload.model_dump(exclude_unset=True)

    final_on = data.get("scheduled_on", task.scheduled_on)
    final_time = data.get("scheduled_time", task.scheduled_time)
    if "scheduled_on" in data and final_on is None:
        final_time = None
    _validate_schedule(final_on, final_time)

    project_id = data.get("project_id", task.project_id)
    section_id = data.get("section_id", task.section_id)
    if "project_id" in data and "section_id" not in data:
        section_id = None if project_id != task.project_id else task.section_id
    project_id, section_id = await _resolve_project_section(
        db, auth.user.id, project_id, section_id
    )
    if "assignee_user_id" in data:
        data["assignee_user_id"] = await _resolve_assignee(
            db,
            task_user_id=task.app_user_id,
            project_id=project_id,
            assignee_id=data["assignee_user_id"],
        )
    elif task.assignee_user_id is not None and project_id != task.project_id:
        await _resolve_assignee(
            db,
            task_user_id=task.app_user_id,
            project_id=project_id,
            assignee_id=task.assignee_user_id,
        )

    kind = data.get("repeat_kind", task.repeat_kind)
    weekdays = data.get("repeat_weekdays", list(task.repeat_weekdays))
    repeat_end = data.get("repeat_end", task.repeat_end)
    repeat_end_on = data.get("repeat_end_on", task.repeat_end_on)
    repeat_count = data.get("repeat_count", task.repeat_count)
    weekdays, repeat_end_on, repeat_count = _normalise_repeat(
        kind=kind,
        weekdays=weekdays,
        end=repeat_end,
        end_on=repeat_end_on,
        count=repeat_count,
    )
    if kind == "never":
        repeat_end = "never"
        data["repeat_end"] = "never"
    if kind != "never" and final_on is None:
        raise _bad_request("重复任务必须选择开始日期")
    if repeat_end_on is not None and final_on is not None and repeat_end_on < final_on:
        raise _bad_request("重复结束日期不能早于开始日期")

    final_end = data.get("end_on", task.end_on)
    final_daily_time = data.get("daily_reminder_time", task.daily_reminder_time)
    if "scheduled_on" in data and final_on is None:
        final_end = None
        final_daily_time = None
    _validate_span(
        scheduled_on=final_on,
        end_on=final_end,
        daily_reminder_time=final_daily_time,
        repeat_kind=kind,
        series_id=task.series_id,
    )

    recurrence_changed = (
        kind != task.repeat_kind
        or sorted(weekdays) != sorted(task.repeat_weekdays)
        or repeat_end != task.repeat_end
        or repeat_end_on != task.repeat_end_on
        or repeat_count != task.repeat_count
    )
    data.pop("scope", "this")

    subtask_inputs = payload.subtasks if "subtasks" in data else None
    data.pop("subtasks", None)
    done = data.pop("done", None)
    triaged = data.pop("triaged", None)
    skipped = data.pop("skipped", None)

    timezone, quiet_window = await _user_reminder_prefs(db, task.app_user_id)
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("Asia/Shanghai")
    creator_today = datetime.now(UTC).astimezone(zone).date()
    context_on = data.pop("on", None) or creator_today
    was_recurring = task.series_id is not None
    current_series = task.series
    if was_recurring and current_series is not None and current_series.deleted_at is not None:
        current_series = None
    rule = recurrence.rule_for_task(task)
    previous_state = None
    if rule is not None:
        previous_states = await recurrence.load_recurrence_states(db, [task.id], end=context_on)
        previous_state = recurrence.state_status(previous_states.get(task.id, {}), context_on)

    if done is True and skipped is True:
        raise _bad_request("完成和跳过不能同时设置")
    if was_recurring and kind != "never" and (done is True or skipped is True):
        if context_on > creator_today:
            raise _bad_request("不能标记未来日期")
        assert rule is not None
        final_rule = recurrence.RecurrenceRule.from_values(
            kind=kind,
            start_on=final_on or rule.start_on,
            weekdays=weekdays,
            end=repeat_end,
            end_on=repeat_end_on,
            count=repeat_count,
        )
        if not recurrence.is_occurrence(final_rule, context_on):
            raise _bad_request("该日期不是重复任务的计划日期")

    for field, value in data.items():
        if field in {"project_id", "section_id"}:
            continue
        if field == "title" and value is None:
            continue
        setattr(task, field, value)
    task.project_id = project_id
    task.section_id = section_id
    task.repeat_weekdays = weekdays
    task.repeat_end_on = repeat_end_on
    task.repeat_count = repeat_count
    if "scheduled_on" in data and final_on is None:
        task.scheduled_time = None
        task.end_on = None
        task.daily_reminder_time = None
    else:
        task.end_on = final_end
        task.daily_reminder_time = final_daily_time
    # 提醒时刻属于任务创建者：项目成员代编辑时也要用创建者的时区与免打扰设置。
    task.remind_at = compute_remind_at(
        task.scheduled_on,
        task.daily_reminder_time or task.scheduled_time,
        task.reminder,
        timezone,
        quiet_window,
    )

    now = datetime.now(UTC)
    final_state = previous_state
    if was_recurring and kind != "never":
        task.completed_at = None
        task.skipped_at = None
        if done is True or skipped is True:
            final_state = "done" if done is True else "skipped"
            await recurrence.upsert_recurrence_state(
                db,
                task,
                local_date=context_on,
                status=final_state,
                marked_at=now,
                timezone=timezone,
            )
        elif done is False or skipped is False:
            final_state = None
            await recurrence.delete_recurrence_state(db, task, local_date=context_on)
    else:
        if done is not None:
            task.completed_at = now if done else None
            if done:
                task.skipped_at = None
        if skipped is not None:
            task.skipped_at = now if skipped else None
            if skipped:
                task.completed_at = None
        final_state = (
            "done"
            if task.completed_at is not None
            else "skipped"
            if task.skipped_at is not None
            else None
        )
    if triaged is not None:
        task.triaged_at = now if triaged else None
    if final_state is None:
        days = _reminder_days(
            scheduled_on=task.scheduled_on,
            end_on=task.end_on,
            reminder=task.reminder,
            remind_at=task.remind_at,
            timezone=timezone,
            now=now,
            repeat_rule=(
                recurrence.RecurrenceRule.from_values(
                    kind=kind,
                    start_on=final_on,
                    weekdays=weekdays,
                    end=repeat_end,
                    end_on=repeat_end_on,
                    count=repeat_count,
                )
                if kind != "never" and final_on is not None
                else None
            ),
        )
        if days:
            await plan_limits.ensure_reminder_capacity(
                db,
                task.app_user_id,
                days=days,
                exclude_task_id=task.id,
                now=now,
            )
    if task.is_highlighted:
        await _clear_other_highlights(db, task.app_user_id, task.scheduled_on, keep_id=task.id)

    # 重复设置是系列级字段；所有编辑都同步到唯一主记录，不再生成 / 删除 occurrence。
    if kind == "never":
        if was_recurring:
            if "done" not in payload.model_fields_set and "skipped" not in payload.model_fields_set:
                if previous_state == "done":
                    task.completed_at = (
                        await recurrence.load_recurrence_states(db, [task.id], end=context_on)
                    )[task.id][context_on].marked_at
                elif previous_state == "skipped":
                    task.skipped_at = (
                        await recurrence.load_recurrence_states(db, [task.id], end=context_on)
                    )[task.id][context_on].marked_at
            if "scheduled_on" not in payload.model_fields_set:
                task.scheduled_on = context_on
            if current_series is not None:
                current_series.deleted_at = now
        task.series_id = None
        task.occurrence_on = None
        task.occurrence_index = None
        task.remind_at = compute_remind_at(
            task.scheduled_on,
            task.scheduled_time,
            task.reminder,
            timezone,
            quiet_window,
        )
    elif current_series is None:
        # 普通任务转重复：保留原整体完成历史为开始日的按日状态。
        if task.completed_at is not None or task.skipped_at is not None:
            await recurrence.upsert_recurrence_state(
                db,
                task,
                local_date=final_on or creator_today,
                status="done" if task.completed_at is not None else "skipped",
                marked_at=task.completed_at or task.skipped_at,
                timezone=timezone,
            )
        task.completed_at = None
        task.skipped_at = None
        series = _series_from_task(task, timezone=timezone)
        series.start_on = final_on or creator_today
        db.add(series)
        await db.flush()
        task.series_id = series.id
        task.occurrence_on = series.start_on
        task.occurrence_index = 1
        current_series = series
    else:
        series_anchor = (
            max(context_on, rule.start_on)
            if recurrence_changed and was_recurring and rule is not None
            else final_on
        )
        _sync_series_from_task(
            current_series,
            task,
            start_on=(
                series_anchor
                if recurrence_changed or "scheduled_on" in payload.model_fields_set
                else None
            ),
        )
        current_series.timezone = timezone
        task.scheduled_on = current_series.start_on
        task.occurrence_on = current_series.start_on
        task.occurrence_index = 1
        task.completed_at = None
        task.skipped_at = None
        task.remind_at = None

    if subtask_inputs is not None:
        existing = {item.id: item for item in task.subtasks}
        seen: set[UUID] = set()
        for index, item in enumerate(subtask_inputs):
            if item.id is not None:
                if item.id in seen:
                    raise _bad_request("子任务 id 不能重复")
                current = existing.get(item.id)
                if current is None:
                    raise _bad_request("子任务不属于该任务")
                current.title = item.title
                current.done = item.done
                current.position = index
                seen.add(item.id)
            else:
                db.add(
                    TaskSubtask(
                        task_id=task.id,
                        title=item.title,
                        done=item.done,
                        position=index,
                    )
                )
        for subtask_id, orphan in existing.items():
            if subtask_id not in seen:
                await db.delete(orphan)

    before_state = (
        "done" if before_kind["completed"] else "skipped" if before_kind["skipped"] else None
    )
    if not was_recurring or kind == "never":
        before_state = (
            "done" if before_kind["completed"] else "skipped" if before_kind["skipped"] else None
        )
        final_state = (
            "done"
            if task.completed_at is not None
            else "skipped"
            if task.skipped_at is not None
            else None
        )
    if final_state == "done" and before_state != "done":
        await record_activity(
            db, task_id=task.id, actor=auth.user, kind="completed", summary="完成了任务"
        )
    elif final_state is None and before_state == "done":
        await record_activity(
            db, task_id=task.id, actor=auth.user, kind="reopened", summary="重新打开了任务"
        )
    if final_state == "skipped" and before_state != "skipped":
        await record_activity(
            db, task_id=task.id, actor=auth.user, kind="skipped", summary="跳过了本次任务"
        )
    if task.assignee_user_id is not None and task.assignee_user_id != previous_assignee:
        assignee_name = await db.scalar(
            select(AppUser.display_name).where(AppUser.id == task.assignee_user_id)
        )
        await record_activity(
            db,
            task_id=task.id,
            actor=auth.user,
            kind="assigned",
            summary=f"指派给 {assignee_name or '成员'}",
            data={"assignee_user_id": str(task.assignee_user_id)},
        )
    if (task.scheduled_on, task.scheduled_time) != (
        before_kind["scheduled_on"],
        before_kind["scheduled_time"],
    ):
        await record_activity(
            db,
            task_id=task.id,
            actor=auth.user,
            kind="schedule_changed",
            summary="调整了时间",
            data={
                "scheduled_on": task.scheduled_on.isoformat() if task.scheduled_on else None,
                "scheduled_time": task.scheduled_time.isoformat() if task.scheduled_time else None,
            },
        )
    if (
        task.title != before_kind["title"]
        or task.description != before_kind["description"]
        or task.priority != before_kind["priority"]
        or task.project_id != before_kind["project_id"]
    ):
        await record_activity(
            db, task_id=task.id, actor=auth.user, kind="updated", summary="更新了任务"
        )

    legacy_top3_day: date | None = None
    if "today_group" in data:
        if task.today_group == "top3":
            task.top3_on = task.scheduled_on
            legacy_top3_day = task.top3_on
        else:
            task.top3_on = None
            task.top3_position = None
    elif "scheduled_on" in data and task.today_group == "top3":
        task.top3_on = task.scheduled_on
        legacy_top3_day = task.top3_on
    if legacy_top3_day is not None:
        await db.flush()
        await _limit_legacy_top3(db, user_id=auth.user.id, day=legacy_top3_day, keep=task)

    await db.commit()
    await search_events.task_changed(task.id, series_ids={previous_series_id, task.series_id})
    if task.assignee_user_id is not None and task.assignee_user_id != previous_assignee:
        await _notify_task_assignment(db, actor=auth.user, task=task)
    user_id = auth.user.id
    return await _task_out(
        db,
        await _reload_task(db, user_id, task.id),
        user_id=user_id,
        on=context_on,
    )


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    task_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    scope: EditScope = "this",
) -> Response:
    task = await _accessible_task(db, auth.user.id, task_id)
    if not await sharing_service.task_write_access(
        db, auth.user.id, task.app_user_id, task.project_id
    ):
        raise sharing_service.forbidden("当前角色只能查看项目任务")
    now = datetime.now(UTC)
    if task.series_id is not None:
        series = await db.scalar(
            select(TaskSeries).where(
                TaskSeries.id == task.series_id,
                TaskSeries.app_user_id == task.app_user_id,
            )
        )
        if series is not None:
            # 一个系列只有一条活跃主记录；删除系列不删除状态与旧 occurrence 物理行。
            await db.execute(
                update(Task)
                .where(Task.series_id == series.id, Task.deleted_at.is_(None))
                .values(deleted_at=now)
            )
            series.deleted_at = now
        else:
            task.deleted_at = now
    else:
        task.deleted_at = now

    await db.commit()
    await search_events.task_changed(task.id, series_ids={task.series_id})
    return Response(status_code=status.HTTP_204_NO_CONTENT)
