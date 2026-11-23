"""登录设备、换绑联系方式、账号注销与数据导出。"""

from datetime import UTC, date, datetime, time
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.api.app_profile import AppMeOut, load_me
from app.api.otp_http import otp_http_error
from app.api.request_meta import get_client_ip
from app.core.config import settings
from app.core.db import get_session
from app.core.security import verify_password
from app.models.app_user import AppUser, AppUserIdentity, AppUserProfile, AppUserSession
from app.models.focus import FocusSession
from app.models.habit import Habit, HabitCheckIn
from app.models.notification import Notification
from app.models.sharing import ProjectMember
from app.models.task import Project, Task
from app.services.devices import display_device_name
from app.services.email import EmailError, send_verification_code_email
from app.services.otp import (
    OtpChannel,
    OtpError,
    OtpTargetError,
    discard_code,
    issue_code,
    normalize_otp_target,
    verify_code,
)
from app.services.settings import get_email_settings
from app.services.sms import SmsError, send_sms_code
from app.services.sms_settings import get_sms_settings

router = APIRouter(prefix="/app/account", tags=["app-account"])


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    device_name: str | None
    ip: str | None
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    current: bool


class SessionListOut(BaseModel):
    items: list[SessionOut]


@router.get("/sessions", response_model=SessionListOut)
async def list_sessions(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SessionListOut:
    now = datetime.now(UTC)
    rows = (
        await db.scalars(
            select(AppUserSession)
            .where(
                AppUserSession.app_user_id == auth.user.id,
                AppUserSession.revoked_at.is_(None),
                AppUserSession.expires_at > now,
            )
            .order_by(AppUserSession.last_seen_at.desc())
            .limit(100)
        )
    ).all()
    sessions: list[AppUserSession] = []
    seen_devices: set[str] = set()
    for row in rows:
        device_key = display_device_name(row.device_name, row.user_agent) or str(row.id)
        if device_key in seen_devices:
            continue
        seen_devices.add(device_key)
        sessions.append(row)
        if len(sessions) == 50:
            break
    return SessionListOut(
        items=[
            SessionOut(
                id=row.id,
                device_name=display_device_name(row.device_name, row.user_agent),
                ip=str(row.ip) if row.ip is not None else None,
                created_at=row.created_at,
                last_seen_at=row.last_seen_at,
                expires_at=row.expires_at,
                current=row.id == auth.session.id,
            )
            for row in sessions
        ]
    )


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_session(
    session_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    target = await db.scalar(
        select(AppUserSession).where(
            AppUserSession.id == session_id,
            AppUserSession.app_user_id == auth.user.id,
        )
    )
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="登录设备不存在")
    now = datetime.now(UTC)
    if target.revoked_at is None:
        if target.device_name:
            await db.execute(
                update(AppUserSession)
                .where(
                    AppUserSession.app_user_id == auth.user.id,
                    AppUserSession.device_name == target.device_name,
                    AppUserSession.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
        else:
            target.revoked_at = now
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/sessions", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_other_sessions(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.app_user_id == auth.user.id,
            AppUserSession.id != auth.session.id,
            AppUserSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class ContactCodeRequest(BaseModel):
    channel: OtpChannel
    target: str = Field(min_length=3, max_length=320)


class ContactCodeResponse(BaseModel):
    status: Literal["sent"] = "sent"
    channel: OtpChannel
    target: str
    expires_in: int
    retry_after: int


async def _normalized_target(payload: ContactCodeRequest) -> str:
    try:
        return normalize_otp_target(payload.channel, payload.target)
    except OtpTargetError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


def _current_value(user: AppUser, channel: OtpChannel) -> str | None:
    return user.phone if channel == "phone" else user.email


async def _ensure_target_available(
    db: AsyncSession, user: AppUser, channel: OtpChannel, target: str
) -> None:
    if _current_value(user, channel) == target:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="新联系方式与当前绑定相同"
        )
    column = AppUser.phone if channel == "phone" else AppUser.email
    if channel == "email":
        condition = func.lower(column) == target
    else:
        condition = column == target
    owner = await db.scalar(select(AppUser.id).where(condition, AppUser.id != user.id))
    if owner is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="该联系方式已被其他账号绑定"
        )


@router.post("/contact/codes", response_model=ContactCodeResponse)
async def send_contact_code(
    payload: ContactCodeRequest,
    request: Request,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ContactCodeResponse:
    target = await _normalized_target(payload)
    await _ensure_target_available(db, auth.user, payload.channel, target)

    ip = get_client_ip(request)
    try:
        code = await issue_code(channel=payload.channel, target=target, ip=ip)
    except OtpError as exc:
        raise otp_http_error(exc) from exc

    try:
        if payload.channel == "phone":
            sms_config = await get_sms_settings(db)
            await send_sms_code(sms_config, phone=target, code=code)
        else:
            email_config = await get_email_settings(db)
            await send_verification_code_email(
                db,
                email_config,
                to=target,
                code=code,
                ttl_seconds=settings.app_otp_ttl_seconds,
            )
    except (SmsError, EmailError) as exc:
        await discard_code(channel=payload.channel, target=target)
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    await db.commit()
    return ContactCodeResponse(
        channel=payload.channel,
        target=target,
        expires_in=settings.app_otp_ttl_seconds,
        retry_after=settings.app_otp_cooldown_seconds,
    )


class ContactUpdate(ContactCodeRequest):
    code: str = Field(pattern=r"^\d{6}$")


@router.put("/contact", response_model=AppMeOut)
async def update_contact(
    payload: ContactUpdate,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AppMeOut:
    target = await _normalized_target(payload)
    await _ensure_target_available(db, auth.user, payload.channel, target)
    try:
        await verify_code(channel=payload.channel, target=target, code=payload.code)
    except OtpError as exc:
        raise otp_http_error(exc) from exc

    if payload.channel == "phone":
        auth.user.phone = target
    else:
        auth.user.email = target
    # 联系方式是找回账号的依据，换绑后让其他设备重新登录。
    await db.execute(
        update(AppUserSession)
        .where(
            AppUserSession.app_user_id == auth.user.id,
            AppUserSession.id != auth.session.id,
            AppUserSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    await db.commit()
    return await load_me(db, auth.user)


class AccountDeleteRequest(BaseModel):
    password: str | None = Field(default=None, max_length=64)
    channel: OtpChannel | None = None
    code: str | None = Field(default=None, pattern=r"^\d{6}$")


@router.post("/delete", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    payload: AccountDeleteRequest,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if auth.user.password_hash:
        if not payload.password or not verify_password(auth.user.password_hash, payload.password):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="密码不正确")
    else:
        if payload.channel is None or not payload.code:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="请通过绑定手机或邮箱验证身份"
            )
        bound = _current_value(auth.user, payload.channel)
        if not bound:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="账号未绑定该联系方式"
            )
        try:
            await verify_code(channel=payload.channel, target=bound, code=payload.code)
        except OtpError as exc:
            raise otp_http_error(exc) from exc

    await db.delete(auth.user)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _dump(model: Any, *, exclude: tuple[str, ...] = ()) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for attr in sa_inspect(model).mapper.column_attrs:
        key = attr.key
        if key in exclude:
            continue
        value = getattr(model, key)
        if isinstance(value, (datetime, date, time)):
            value = value.isoformat()
        elif isinstance(value, UUID):
            value = str(value)
        elif value is not None and not isinstance(value, (str, int, float, bool, list, dict)):
            value = str(value)
        data[key] = value
    return data


@router.get("/export")
async def export_account(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> JSONResponse:
    user_id = auth.user.id
    profile = await db.get(AppUserProfile, user_id)
    identities = (
        await db.scalars(select(AppUserIdentity).where(AppUserIdentity.app_user_id == user_id))
    ).all()
    projects = (
        await db.scalars(select(Project).where(Project.app_user_id == user_id))
    ).all()
    memberships = (
        await db.scalars(select(ProjectMember).where(ProjectMember.app_user_id == user_id))
    ).all()
    tasks = (
        await db.scalars(
            select(Task).where(or_(Task.app_user_id == user_id, Task.assignee_user_id == user_id))
        )
    ).all()
    habits = (await db.scalars(select(Habit).where(Habit.app_user_id == user_id))).all()
    check_ins = (
        await db.scalars(select(HabitCheckIn).where(HabitCheckIn.app_user_id == user_id))
    ).all()
    focus_sessions = (
        await db.scalars(select(FocusSession).where(FocusSession.app_user_id == user_id))
    ).all()
    notifications = (
        await db.scalars(select(Notification).where(Notification.app_user_id == user_id))
    ).all()
    sessions = (
        await db.scalars(select(AppUserSession).where(AppUserSession.app_user_id == user_id))
    ).all()

    payload = jsonable_encoder(
        {
            "exported_at": datetime.now(UTC).isoformat(),
            "user": _dump(auth.user, exclude=("password_hash",)),
            "profile": _dump(profile) if profile is not None else None,
            "identities": [_dump(item, exclude=("raw_profile",)) for item in identities],
            "projects": [_dump(item) for item in projects],
            "memberships": [_dump(item) for item in memberships],
            "tasks": [_dump(item) for item in tasks],
            "habits": [_dump(item) for item in habits],
            "habit_check_ins": [_dump(item) for item in check_ins],
            "focus_sessions": [_dump(item) for item in focus_sessions],
            "notifications": [_dump(item) for item in notifications],
            "sessions": [
                _dump(item, exclude=("refresh_token_hash",)) for item in sessions
            ],
        }
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": f'attachment; filename="anchor-export-{stamp}.json"'},
    )
