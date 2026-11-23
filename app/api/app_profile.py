import re
from datetime import UTC, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.api.app_schemas import AppUserOut
from app.api.request_meta import get_client_ip
from app.core.db import get_session
from app.models.app_user import AppUser, AppUserProfile
from app.services import s3_media
from app.services.avatars import (
    AVATAR_VERSION_PATTERN,
    avatar_object_key,
    legacy_avatar_object_key,
)
from app.services.moderation import orchestrator as moderation_ops
from app.services.moderation.quota import CN_TZ, quota_state
from app.services.moderation.settings import get_moderation_settings
from app.services.reminders import recompute_user_reminders, resolve_timezone
from app.services.storage import require_storage
from app.services.storage_settings import get_storage_settings

router = APIRouter(prefix="/app", tags=["app-profile"])

_AVATAR_VERSION_RE = re.compile(AVATAR_VERSION_PATTERN)

Gender = Literal["male", "female", "other", "undisclosed"]
EnergyPeak = Literal["morning", "afternoon", "evening"]
FocusArea = Literal[
    "work",
    "side_project",
    "home",
    "health",
    "study",
    "family",
    "money",
    "creative",
]


class OnboardingRequest(BaseModel):
    version: Literal[1] = 1
    nickname: str = Field(min_length=2, max_length=24)
    age: int = Field(ge=14, le=100)
    gender: Gender
    focus_areas: list[FocusArea] = Field(min_length=1, max_length=8)
    work_start: time
    work_end: time
    energy_peak: EnergyPeak
    timezone: str = Field(min_length=1, max_length=64)
    notifications_opt_in: bool

    @field_validator("nickname", mode="before")
    @classmethod
    def strip_nickname(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("focus_areas")
    @classmethod
    def unique_focus_areas(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("关注领域不能重复")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        return resolve_timezone(value)

    @model_validator(mode="after")
    def check_work_hours(self) -> "OnboardingRequest":
        if self.work_end <= self.work_start:
            raise ValueError("下班时间需晚于上班时间")
        return self


class AppProfileOut(BaseModel):
    age: int
    gender: str
    focus_areas: list[str]
    work_start: str
    work_end: str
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
    quiet_hours_start: str
    quiet_hours_end: str
    morning_brief_enabled: bool
    morning_brief_time: str
    evening_review_enabled: bool
    evening_review_time: str
    onboarding_version: int
    onboarding_completed_at: datetime | None

    @classmethod
    def from_model(cls, profile: AppUserProfile) -> "AppProfileOut":
        return cls(
            age=profile.age,
            gender=profile.gender,
            focus_areas=list(profile.focus_areas),
            work_start=profile.work_start.strftime("%H:%M"),
            work_end=profile.work_end.strftime("%H:%M"),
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
            quiet_hours_start=profile.quiet_hours_start.strftime("%H:%M"),
            quiet_hours_end=profile.quiet_hours_end.strftime("%H:%M"),
            morning_brief_enabled=profile.morning_brief_enabled,
            morning_brief_time=profile.morning_brief_time.strftime("%H:%M"),
            evening_review_enabled=profile.evening_review_enabled,
            evening_review_time=profile.evening_review_time.strftime("%H:%M"),
            onboarding_version=profile.onboarding_version,
            onboarding_completed_at=profile.onboarding_completed_at,
        )


class PendingReviewOut(BaseModel):
    """审核中的变更。期间 `user.display_name` / `user.avatar_url` 仍是旧值。"""

    id: UUID
    target: str
    stage: str
    submitted_at: datetime


class ModerationQuotaOut(BaseModel):
    target: str
    limit: int
    used: int
    remaining: int | None
    resets_at: datetime


class AppMeOut(BaseModel):
    user: AppUserOut
    has_password: bool
    profile: AppProfileOut | None
    onboarding_completed: bool
    onboarding_version: int
    pending_reviews: list[PendingReviewOut] = Field(default_factory=list)
    moderation_quota: list[ModerationQuotaOut] = Field(default_factory=list)


async def load_me(db: AsyncSession, user: AppUser) -> AppMeOut:
    profile = await db.get(AppUserProfile, user.id)
    config = await get_moderation_settings(db)
    pending: list[PendingReviewOut] = []
    quotas: list[ModerationQuotaOut] = []
    if config.enabled:
        for review in await moderation_ops.pending_reviews(db, user.id):
            pending.append(
                PendingReviewOut(
                    id=review.id,
                    target=review.target,
                    stage=review.stage,
                    submitted_at=review.created_at,
                )
            )
        for target in ("display_name", "avatar"):
            state = await quota_state(
                db, app_user_id=user.id, target=target, config=config
            )
            quotas.append(
                ModerationQuotaOut(
                    target=target,
                    limit=state.limit,
                    used=state.used,
                    remaining=state.remaining,
                    resets_at=state.resets_at,
                )
            )
    return AppMeOut(
        user=AppUserOut.model_validate(user),
        has_password=bool(user.password_hash),
        profile=AppProfileOut.from_model(profile) if profile else None,
        onboarding_completed=bool(profile and profile.onboarding_completed_at),
        onboarding_version=profile.onboarding_version if profile else 1,
        pending_reviews=pending,
        moderation_quota=quotas,
    )


@router.put("/onboarding", response_model=AppMeOut)
async def submit_onboarding(
    payload: OnboardingRequest,
    request: Request,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppMeOut:
    profile = await db.get(AppUserProfile, auth.user.id)
    previous_timezone = profile.timezone if profile is not None else None
    if profile is None:
        profile = AppUserProfile(
            app_user_id=auth.user.id,
            age=payload.age,
            gender=payload.gender,
            focus_areas=list(payload.focus_areas),
            work_start=payload.work_start,
            work_end=payload.work_end,
            energy_peak=payload.energy_peak,
            timezone=payload.timezone,
            notifications_opt_in=payload.notifications_opt_in,
            onboarding_version=payload.version,
            onboarding_completed_at=datetime.now(UTC),
        )
        db.add(profile)
    else:
        profile.age = payload.age
        profile.gender = payload.gender
        profile.focus_areas = list(payload.focus_areas)
        profile.work_start = payload.work_start
        profile.work_end = payload.work_end
        profile.energy_peak = payload.energy_peak
        profile.timezone = payload.timezone
        profile.notifications_opt_in = payload.notifications_opt_in
        profile.onboarding_version = payload.version
        if profile.onboarding_completed_at is None:
            profile.onboarding_completed_at = datetime.now(UTC)

    if previous_timezone != payload.timezone:
        await recompute_user_reminders(db, auth.user.id, timezone=payload.timezone)

    # 引导阶段也要过审：注册时填违规昵称正是最需要拦的入口。
    # 审核中 profile 仍然保存，用户看到的是旧昵称 + 一条待审提示。
    if payload.nickname != auth.user.display_name:
        try:
            await moderation_ops.submit_display_name(
                db,
                user=auth.user,
                new_name=payload.nickname,
                ip=get_client_ip(request),
                config=await get_moderation_settings(db),
            )
        except moderation_ops.ModerationRejected as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail
            ) from exc
    else:
        await db.commit()
    return await load_me(db, auth.user)


class ProfileUpdate(BaseModel):
    # 昵称存在 AppUser 上，不属于 AppUserProfile，所以没完成引导也能改。
    display_name: str | None = Field(default=None, min_length=1, max_length=24)
    age: int | None = Field(default=None, ge=14, le=100)
    gender: Gender | None = None
    focus_areas: list[FocusArea] | None = Field(default=None, min_length=1, max_length=8)
    work_start: time | None = None
    work_end: time | None = None
    energy_peak: EnergyPeak | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("display_name", mode="before")
    @classmethod
    def strip_display_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("focus_areas")
    @classmethod
    def unique_focus_areas(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("关注领域不能重复")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        return resolve_timezone(value) if value is not None else value

    @model_validator(mode="after")
    def require_one_field(self) -> "ProfileUpdate":
        if self.model_fields_set == set():
            raise ValueError("至少需要修改一项资料")
        return self


async def _apply_display_name(
    db: AsyncSession,
    request: Request,
    user: AppUser,
    display_name: str | None,
) -> None:
    """昵称变更一律走审核；没提交或没变化就直接落库。

    审核中不会写 `user.display_name`，所以接口返回的仍是旧昵称，
    客户端靠 `pending_reviews` 展示「审核中」。
    """
    if display_name is None or display_name == user.display_name:
        await db.commit()
        return
    try:
        await moderation_ops.submit_display_name(
            db,
            user=user,
            new_name=display_name,
            ip=get_client_ip(request),
            config=await get_moderation_settings(db),
        )
    except moderation_ops.ModerationRejected as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail
        ) from exc
    except moderation_ops.QuotaExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                "本月昵称修改次数已用完，"
                f"{exc.resets_at.astimezone(CN_TZ):%m月%d日} 恢复"
            ),
        ) from exc


@router.patch("/profile", response_model=AppMeOut)
async def update_profile(
    payload: ProfileUpdate,
    request: Request,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppMeOut:
    profile = await db.get(AppUserProfile, auth.user.id)

    # 只改昵称时不需要引导档案；动了档案字段才要求先完成引导。
    profile_fields = payload.model_fields_set - {"display_name"}
    if profile is None:
        if not profile_fields:
            await _apply_display_name(db, request, auth.user, payload.display_name)
            return await load_me(db, auth.user)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="请先完成引导再修改资料")

    work_start = payload.work_start if payload.work_start is not None else profile.work_start
    work_end = payload.work_end if payload.work_end is not None else profile.work_end
    if work_end <= work_start:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="下班时间需晚于上班时间",
        )

    previous_timezone = profile.timezone
    if payload.age is not None:
        profile.age = payload.age
    if payload.gender is not None:
        profile.gender = payload.gender
    if payload.focus_areas is not None:
        profile.focus_areas = list(payload.focus_areas)
    profile.work_start = work_start
    profile.work_end = work_end
    if payload.energy_peak is not None:
        profile.energy_peak = payload.energy_peak
    if payload.timezone is not None:
        profile.timezone = payload.timezone

    if profile.timezone != previous_timezone:
        await recompute_user_reminders(db, auth.user.id, timezone=profile.timezone)

    await _apply_display_name(db, request, auth.user, payload.display_name)
    return await load_me(db, auth.user)


class NotificationSettingsUpdate(BaseModel):
    task_reminders_enabled: bool | None = None
    habit_reminders_enabled: bool | None = None
    project_activity_enabled: bool | None = None
    mentions_enabled: bool | None = None
    comments_enabled: bool | None = None
    assigned_to_me_enabled: bool | None = None
    quiet_hours_enabled: bool | None = None
    quiet_hours_start: time | None = None
    quiet_hours_end: time | None = None
    morning_brief_enabled: bool | None = None
    morning_brief_time: time | None = None
    evening_review_enabled: bool | None = None
    evening_review_time: time | None = None

    @model_validator(mode="after")
    def require_one_field(self) -> "NotificationSettingsUpdate":
        if self.model_fields_set == set():
            raise ValueError("至少需要设置一项通知偏好")
        if (
            self.quiet_hours_start is not None
            and self.quiet_hours_end is not None
            and self.quiet_hours_start == self.quiet_hours_end
        ):
            raise ValueError("免打扰开始与结束时间不能相同")
        return self


@router.patch("/profile/notifications", response_model=AppMeOut)
async def update_notification_settings(
    payload: NotificationSettingsUpdate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppMeOut:
    profile = await db.get(AppUserProfile, auth.user.id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="请先完成引导再设置提醒")
    if payload.task_reminders_enabled is not None:
        profile.task_reminders_enabled = payload.task_reminders_enabled
    if payload.habit_reminders_enabled is not None:
        profile.habit_reminders_enabled = payload.habit_reminders_enabled
    if payload.project_activity_enabled is not None:
        profile.project_activity_enabled = payload.project_activity_enabled
    if payload.mentions_enabled is not None:
        profile.mentions_enabled = payload.mentions_enabled
    if payload.comments_enabled is not None:
        profile.comments_enabled = payload.comments_enabled
    if payload.assigned_to_me_enabled is not None:
        profile.assigned_to_me_enabled = payload.assigned_to_me_enabled
    if payload.quiet_hours_enabled is not None:
        profile.quiet_hours_enabled = payload.quiet_hours_enabled
    if payload.quiet_hours_start is not None:
        profile.quiet_hours_start = payload.quiet_hours_start
    if payload.quiet_hours_end is not None:
        profile.quiet_hours_end = payload.quiet_hours_end
    if profile.quiet_hours_start == profile.quiet_hours_end:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="免打扰开始与结束时间不能相同",
        )
    if payload.morning_brief_enabled is not None:
        profile.morning_brief_enabled = payload.morning_brief_enabled
    if payload.morning_brief_time is not None:
        profile.morning_brief_time = payload.morning_brief_time
    if payload.evening_review_enabled is not None:
        profile.evening_review_enabled = payload.evening_review_enabled
    if payload.evening_review_time is not None:
        profile.evening_review_time = payload.evening_review_time
    if {"quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end"} & payload.model_fields_set:
        await recompute_user_reminders(db, auth.user.id)
    await db.commit()
    return await load_me(db, auth.user)


@router.post("/profile/avatar", response_model=AppMeOut)
async def upload_avatar(
    request: Request,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    file: Annotated[UploadFile, File()],
) -> AppMeOut:
    """上传头像。

    图片按版本写到 `avatars/{user_id}/{version}`，审核通过才切指针，
    所以审核期间、以及被拒之后，用户看到的都还是旧头像。
    """
    storage = await get_storage_settings(db)
    config = await get_moderation_settings(db)
    try:
        await moderation_ops.submit_avatar(
            db,
            user=auth.user,
            upload=file,
            storage=storage,
            ip=get_client_ip(request),
            config=config,
        )
    except moderation_ops.QuotaExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"本月头像只能修改 {exc.limit} 次，"
                f"{exc.resets_at.astimezone(CN_TZ):%m月%d日} 恢复"
            ),
        ) from exc
    except moderation_ops.ModerationRejected as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail
        ) from exc
    return await load_me(db, auth.user)


@router.get("/avatars/{user_id}")
async def get_avatar(
    user_id: UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    v: str | None = None,
) -> StreamingResponse:
    """头像由后端从私有桶流式转发。

    不走 307 跳转签名地址：签名地址依赖对象存储对外可达，且会过期，
    在私有桶/内网 endpoint/HTTP 场景下手机端经常加载失败。

    `v` 是对象版本：合法 32 位 hex 就按它取，能命中客户端手里尚未过期的旧链接；
    `legacy` 取版本化之前的固定 key，供后台审核详情回看「审核前」头像；
    不合法（含版本化之前 12 位随机串的老链接）则忽略，回落到当前版本或老 key，
    这样老用户的头像不会因为改造而 404。
    """
    user = await db.get(AppUser, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="头像不存在")
    config = await get_storage_settings(db)
    require_storage(config)
    legacy = v == "legacy"
    if legacy:
        key = legacy_avatar_object_key(config, user_id)
    elif v is not None and _AVATAR_VERSION_RE.fullmatch(v):
        # 指定版本就直接取：用户首次上传、审核中的头像还没有生效指针，
        # 后台仍需要按版本预览「审核后」的图。
        key = avatar_object_key(config, user_id, v)
    elif not user.avatar_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="头像不存在")
    elif user.avatar_version:
        key = avatar_object_key(config, user_id, user.avatar_version)
    else:
        key = legacy_avatar_object_key(config, user_id)
    try:
        meta = await s3_media.head_object(config, key)
    except s3_media.ObjectNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="头像不存在"
        ) from exc
    except s3_media.ObjectStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="头像读取失败，请稍后重试"
        ) from exc
    # 版本化 key 的内容永不改变，可以强缓存；老 key 仍可能被替换，保持短缓存。
    versioned = (not legacy) and (
        bool(v and _AVATAR_VERSION_RE.fullmatch(v)) or bool(user.avatar_version)
    )
    return StreamingResponse(
        s3_media.iter_object(config, key),
        media_type=str(meta["content_type"]),
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": (
                "private, max-age=31536000, immutable"
                if versioned
                else "private, max-age=3600"
            ),
            "Content-Length": str(meta["content_length"]),
        },
    )
