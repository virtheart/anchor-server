from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserIdentity, AppUserProfile, AppUserSession
from app.models.assistant import AssistantUsage
from app.models.feedback import AppFeedback
from app.models.focus import FocusSession
from app.models.habit import Habit, HabitCheckIn
from app.models.membership import AppUserMembership
from app.models.notification import Notification
from app.models.sharing import ProjectMember
from app.models.task import Project, Task
from app.services.account_push import push_account
from app.services.audit import record_audit
from app.services.devices import display_device_name

router = APIRouter(prefix="/app-users", tags=["admin-app-users"])


class AppUserListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    phone: str | None
    email: str | None
    display_name: str
    avatar_url: str | None
    status: str
    cohort: str
    last_login_at: datetime | None
    registration_ip: str | None
    created_at: datetime
    active_sessions: int

    @field_validator("registration_ip", mode="before")
    @classmethod
    def stringify_registration_ip(cls, value: Any) -> str | None:
        return str(value) if value is not None else None


class AppUserList(BaseModel):
    items: list[AppUserListItem]
    total: int


class AppUserUpdate(BaseModel):
    status: Literal["active", "disabled"] | None = None
    cohort: Literal["standard", "beta"] | None = None

    @model_validator(mode="after")
    def require_field(self) -> "AppUserUpdate":
        if self.status is None and self.cohort is None:
            raise ValueError("至少提供一个要更新的字段")
        return self


_READERS = require_roles("superadmin", "admin", "support", "analyst")

_IDENTITY_LABELS = {"wechat": "微信", "alipay": "支付宝", "douyin": "抖音"}

_IDENTITY_ORDER = ("wechat", "alipay", "douyin")


class AppUserProfileSummary(BaseModel):
    age: int
    gender: str
    focus_areas: list[str]
    work_start: time
    work_end: time
    energy_peak: str
    timezone: str
    notifications_opt_in: bool
    task_reminders_enabled: bool
    habit_reminders_enabled: bool
    project_activity_enabled: bool
    mentions_enabled: bool
    comments_enabled: bool
    assigned_to_me_enabled: bool
    quiet_hours_enabled: bool
    quiet_hours_start: time
    quiet_hours_end: time
    morning_brief_enabled: bool
    morning_brief_time: time
    evening_review_enabled: bool
    evening_review_time: time
    onboarding_completed_at: datetime | None


class AppUserStats(BaseModel):
    tasks_total: int
    tasks_open: int
    tasks_completed: int
    projects_owned: int
    projects_shared: int
    habits_active: int
    habit_checkins_30d: int
    focus_sessions_30d: int
    focus_minutes_30d: int
    notifications_unread: int
    feedback_total: int
    assistant_calls_30d: int


class AppUserSessionItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    device_name: str | None
    ip: str | None
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    revoked_at: datetime | None

    @field_validator("ip", mode="before")
    @classmethod
    def stringify_ip(cls, value: Any) -> str | None:
        return str(value) if value is not None else None


class AppUserFeedbackItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    category: str
    status: str
    content: str
    admin_note: str | None
    created_at: datetime
    resolved_at: datetime | None


class AppUserMembershipSummary(BaseModel):
    plan: str
    active: bool
    source: str
    expires_at: datetime


class AppUserIdentityItem(BaseModel):
    """互联登录绑定；后台只读展示 + 解绑，不提供代绑。"""

    id: UUID
    provider: str
    provider_user_id: str
    nickname: str | None
    open_id: str | None
    union_id: str | None
    last_login_at: datetime | None
    created_at: datetime
    # 解绑后是否会让用户失去所有登录方式（唯一绑定 + 无密码/手机号/邮箱）。
    unbindable: bool


class AppUserDetail(AppUserListItem):
    profile: AppUserProfileSummary | None
    membership: AppUserMembershipSummary | None
    stats: AppUserStats
    recent_sessions: list[AppUserSessionItem]
    recent_feedback: list[AppUserFeedbackItem]
    identities: list[AppUserIdentityItem]


async def _active_session_count(db: AsyncSession, user_id: UUID) -> int:
    now = datetime.now(UTC)
    result = await db.execute(
        select(
            func.count(
                func.distinct(
                    func.coalesce(AppUserSession.device_name, AppUserSession.user_agent, "未知设备")
                )
            )
        )
        .select_from(AppUserSession)
        .where(
            AppUserSession.app_user_id == user_id,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > now,
        )
    )
    return int(result.scalar_one())


@router.get("", response_model=AppUserList)
async def list_app_users(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin", "support", "analyst"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    query: Annotated[str | None, Query(max_length=120)] = None,
    status_filter: Annotated[Literal["active", "disabled"] | None, Query(alias="status")] = None,
    cohort_filter: Annotated[Literal["standard", "beta"] | None, Query(alias="cohort")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AppUserList:
    filters = []
    if query and query.strip():
        pattern = f"%{query.strip()}%"
        filters.append(
            or_(
                AppUser.phone.ilike(pattern),
                AppUser.email.ilike(pattern),
                AppUser.display_name.ilike(pattern),
            )
        )
    if status_filter:
        filters.append(AppUser.status == status_filter)
    if cohort_filter:
        filters.append(AppUser.cohort == cohort_filter)

    total_result = await db.execute(
        select(func.count()).select_from(AppUser).where(*filters)
    )
    total = int(total_result.scalar_one())

    result = await db.execute(
        select(AppUser)
        .where(*filters)
        .order_by(AppUser.last_login_at.desc().nulls_last(), AppUser.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    users = list(result.scalars())
    counts: dict[UUID, int] = {}
    if users:
        now = datetime.now(UTC)
        count_result = await db.execute(
            select(
                AppUserSession.app_user_id,
                func.count(
                    func.distinct(
                        func.coalesce(
                            AppUserSession.device_name,
                            AppUserSession.user_agent,
                            "未知设备",
                        )
                    )
                ),
            )
            .where(
                AppUserSession.app_user_id.in_([user.id for user in users]),
                AppUserSession.revoked_at.is_(None),
                AppUserSession.expires_at > now,
            )
            .group_by(AppUserSession.app_user_id)
        )
        counts = {user_id: int(count) for user_id, count in count_result.all()}

    items = [
        AppUserListItem(
            id=user.id,
            phone=user.phone,
            email=user.email,
            display_name=user.display_name,
            avatar_url=user.avatar_url,
            status=user.status,
            cohort=user.cohort,
            last_login_at=user.last_login_at,
            registration_ip=user.registration_ip,
            created_at=user.created_at,
            active_sessions=counts.get(user.id, 0),
        )
        for user in users
    ]
    return AppUserList(items=items, total=total)


@router.patch("/{user_id}", response_model=AppUserListItem)
async def update_app_user(
    user_id: UUID,
    payload: AppUserUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppUserListItem:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")

    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")

    status_changed = payload.status is not None and payload.status != user.status
    cohort_changed = payload.cohort is not None and payload.cohort != user.cohort

    if status_changed:
        before = {"status": user.status}
        user.status = payload.status
        if payload.status == "disabled":
            await db.execute(
                update(AppUserSession)
                .where(
                    AppUserSession.app_user_id == user.id,
                    AppUserSession.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC))
            )
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action=f"app_user.{'disabled' if payload.status == 'disabled' else 'enabled'}",
            target_type="app_user",
            target_id=str(user.id),
            before=before,
            after={"status": payload.status},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )

    if cohort_changed:
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="app_user.cohort.updated",
            target_type="app_user",
            target_id=str(user.id),
            before={"cohort": user.cohort},
            after={"cohort": payload.cohort},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        user.cohort = payload.cohort

    if not status_changed and not cohort_changed:
        return AppUserListItem(
            id=user.id,
            phone=user.phone,
            email=user.email,
            display_name=user.display_name,
            avatar_url=user.avatar_url,
            status=user.status,
            cohort=user.cohort,
            last_login_at=user.last_login_at,
            registration_ip=user.registration_ip,
            created_at=user.created_at,
            active_sessions=await _active_session_count(db, user.id),
        )

    await db.commit()
    # 在线 App 需要立刻切换入口：停用会退出登录，分组变化会显示/隐藏 AI 入口。
    await push_account(
        db,
        user.id,
        reason="account_status" if status_changed else "cohort",
    )

    return AppUserListItem(
        id=user.id,
        phone=user.phone,
        email=user.email,
        display_name=user.display_name,
        avatar_url=user.avatar_url,
        status=user.status,
        cohort=user.cohort,
        last_login_at=user.last_login_at,
        registration_ip=user.registration_ip,
        created_at=user.created_at,
        active_sessions=await _active_session_count(db, user.id),
    )


@router.delete("/{user_id}/sessions", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_app_user_sessions(
    user_id: UUID,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if auth.admin.role not in ("superadmin", "admin", "support"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    now = datetime.now(UTC)
    result = await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.app_user_id == user.id,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > now,
        )
        .values(revoked_at=now)
    )
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_user.sessions.revoked",
        target_type="app_user",
        target_id=str(user.id),
        after={"revoked": int(result.rowcount or 0)},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _scalar(db: AsyncSession, statement: Any) -> int:
    return int((await db.execute(statement)).scalar_one())


@router.delete("/{user_id}/identities/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def unbind_app_user_identity(
    user_id: UUID,
    provider: str,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """运营代解绑：只在用户自己解不了（如换手机、账号被别人绑过）时使用。"""

    if auth.admin.role not in ("superadmin", "admin", "support"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    label = _IDENTITY_LABELS.get(provider)
    if label is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="不支持的登录渠道")

    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")

    stored = await db.scalar(
        select(AppUserIdentity).where(
            AppUserIdentity.app_user_id == user.id,
            AppUserIdentity.provider == provider,
        )
    )
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"该用户未绑定{label}"
        )

    total = await _scalar(
        db,
        select(func.count())
        .select_from(AppUserIdentity)
        .where(AppUserIdentity.app_user_id == user.id),
    )
    if total <= 1 and not (user.password_hash or user.phone or user.email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="这是该用户唯一的登录方式，解绑后将无法登录；请先为其设置密码或联系方式",
        )

    before = {"provider": provider, "provider_user_id": stored.provider_user_id}
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="app_user.identity.unbound",
        target_type="app_user",
        target_id=str(user.id),
        before=before,
        after={"unbound": True},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.delete(stored)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{user_id}", response_model=AppUserDetail)
async def get_app_user_detail(
    user_id: UUID,
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppUserDetail:
    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")

    profile = await db.get(AppUserProfile, user.id)
    membership = await db.get(AppUserMembership, user.id)
    now = datetime.now(UTC)
    since = now - timedelta(days=30)
    today = now.date()

    active_task = (Task.app_user_id == user.id, Task.deleted_at.is_(None))
    stats = AppUserStats(
        tasks_total=await _scalar(
            db, select(func.count()).select_from(Task).where(*active_task)
        ),
        tasks_open=await _scalar(
            db,
            select(func.count())
            .select_from(Task)
            .where(*active_task, Task.completed_at.is_(None)),
        ),
        tasks_completed=await _scalar(
            db,
            select(func.count())
            .select_from(Task)
            .where(*active_task, Task.completed_at.is_not(None)),
        ),
        projects_owned=await _scalar(
            db,
            select(func.count())
            .select_from(Project)
            .where(Project.app_user_id == user.id, Project.deleted_at.is_(None)),
        ),
        projects_shared=await _scalar(
            db,
            select(func.count(func.distinct(ProjectMember.project_id))).where(
                ProjectMember.app_user_id == user.id
            ),
        ),
        habits_active=await _scalar(
            db,
            select(func.count())
            .select_from(Habit)
            .where(Habit.app_user_id == user.id, Habit.deleted_at.is_(None)),
        ),
        habit_checkins_30d=await _scalar(
            db,
            select(func.count())
            .select_from(HabitCheckIn)
            .where(
                HabitCheckIn.app_user_id == user.id,
                HabitCheckIn.local_date >= today - timedelta(days=29),
            ),
        ),
        focus_sessions_30d=await _scalar(
            db,
            select(func.count())
            .select_from(FocusSession)
            .where(FocusSession.app_user_id == user.id, FocusSession.completed_at >= since),
        ),
        focus_minutes_30d=await _scalar(
            db,
            select(func.coalesce(func.sum(FocusSession.minutes), 0)).where(
                FocusSession.app_user_id == user.id, FocusSession.completed_at >= since
            ),
        ),
        notifications_unread=await _scalar(
            db,
            select(func.count())
            .select_from(Notification)
            .where(Notification.app_user_id == user.id, Notification.read_at.is_(None)),
        ),
        feedback_total=await _scalar(
            db,
            select(func.count())
            .select_from(AppFeedback)
            .where(AppFeedback.app_user_id == user.id),
        ),
        assistant_calls_30d=await _scalar(
            db,
            select(func.count())
            .select_from(AssistantUsage)
            .where(
                AssistantUsage.app_user_id == user.id,
                AssistantUsage.created_at >= since,
            ),
        ),
    )

    session_rows = await db.execute(
        select(AppUserSession)
        .where(
            AppUserSession.app_user_id == user.id,
            AppUserSession.revoked_at.is_(None),
            AppUserSession.expires_at > datetime.now(UTC),
        )
        .order_by(AppUserSession.last_seen_at.desc())
        .limit(50)
    )
    sessions: list[AppUserSession] = []
    seen_devices: set[str] = set()
    for session in session_rows.scalars():
        device_key = display_device_name(
            session.device_name, session.user_agent
        ) or str(session.id)
        if device_key in seen_devices:
            continue
        seen_devices.add(device_key)
        sessions.append(session)
        if len(sessions) == 5:
            break
    feedback_rows = await db.execute(
        select(AppFeedback)
        .where(AppFeedback.app_user_id == user.id)
        .order_by(AppFeedback.created_at.desc())
        .limit(5)
    )

    identity_rows = list(
        (
            await db.scalars(
                select(AppUserIdentity).where(AppUserIdentity.app_user_id == user.id)
            )
        ).all()
    )
    order = {provider: index for index, provider in enumerate(_IDENTITY_ORDER)}
    identity_rows.sort(key=lambda item: order.get(item.provider, 99))
    keep_other_login = bool(
        user.password_hash or user.phone or user.email or len(identity_rows) > 1
    )

    return AppUserDetail(
        id=user.id,
        phone=user.phone,
        email=user.email,
        display_name=user.display_name,
        avatar_url=user.avatar_url,
        status=user.status,
        cohort=user.cohort,
        last_login_at=user.last_login_at,
        registration_ip=user.registration_ip,
        created_at=user.created_at,
        active_sessions=await _active_session_count(db, user.id),
        profile=(
            AppUserProfileSummary(
                age=profile.age,
                gender=profile.gender,
                focus_areas=list(profile.focus_areas),
                work_start=profile.work_start,
                work_end=profile.work_end,
                energy_peak=profile.energy_peak,
                timezone=profile.timezone,
                notifications_opt_in=profile.notifications_opt_in,
                task_reminders_enabled=profile.task_reminders_enabled,
                habit_reminders_enabled=profile.habit_reminders_enabled,
                project_activity_enabled=profile.project_activity_enabled,
                mentions_enabled=profile.mentions_enabled,
                comments_enabled=profile.comments_enabled,
                assigned_to_me_enabled=profile.assigned_to_me_enabled,
                quiet_hours_enabled=profile.quiet_hours_enabled,
                quiet_hours_start=profile.quiet_hours_start,
                quiet_hours_end=profile.quiet_hours_end,
                morning_brief_enabled=profile.morning_brief_enabled,
                morning_brief_time=profile.morning_brief_time,
                evening_review_enabled=profile.evening_review_enabled,
                evening_review_time=profile.evening_review_time,
                onboarding_completed_at=profile.onboarding_completed_at,
            )
            if profile is not None
            else None
        ),
        membership=(
            AppUserMembershipSummary(
                plan=membership.plan,
                active=membership.expires_at > now,
                source=membership.source,
                expires_at=membership.expires_at,
            )
            if membership is not None
            else None
        ),
        stats=stats,
        recent_sessions=[
            AppUserSessionItem(
                id=item.id,
                device_name=display_device_name(item.device_name, item.user_agent),
                ip=item.ip,
                created_at=item.created_at,
                last_seen_at=item.last_seen_at,
                expires_at=item.expires_at,
                revoked_at=item.revoked_at,
            )
            for item in sessions
        ],
        recent_feedback=[
            AppUserFeedbackItem.model_validate(item) for item in feedback_rows.scalars()
        ],
        identities=[
            AppUserIdentityItem(
                id=item.id,
                provider=item.provider,
                provider_user_id=item.provider_user_id,
                nickname=item.nickname,
                open_id=item.open_id,
                union_id=item.union_id,
                last_login_at=item.last_login_at,
                created_at=item.created_at,
                unbindable=keep_other_login,
            )
            for item in identity_rows
        ],
    )
