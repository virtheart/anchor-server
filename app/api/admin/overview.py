import csv
import io
import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import AdminAuth, get_current_auth
from app.core.db import get_session
from app.models.admin import AdminAuditLog, AdminUser
from app.models.email import EmailOutbox
from app.services.settings import get_email_settings_view

router = APIRouter(tags=["admin-overview"])


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    admin_user_id: UUID | None
    admin_email: str | None = None
    action: str
    target_type: str | None
    target_id: str | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    ip: str | None
    created_at: datetime

    @field_validator("ip", mode="before")
    @classmethod
    def stringify_ip(cls, value: Any) -> str | None:
        return str(value) if value is not None else None


class AuditLogListResponse(BaseModel):
    items: list[AuditLogOut]
    total: int


class EmailStatusCounts(BaseModel):
    pending: int = 0
    sending: int = 0
    sent: int = 0
    failed: int = 0


class OverviewResponse(BaseModel):
    admin_count: int
    active_admin_count: int
    email: EmailStatusCounts
    email_configured: bool
    email_host: str
    email_from_address: str
    audit_events_7d: int
    recent_audits: list[AuditLogOut]


async def _recent_audits(db: AsyncSession, limit: int) -> list[AuditLogOut]:
    result = await db.execute(
        select(AdminAuditLog, AdminUser.email)
        .outerjoin(AdminUser, AdminUser.id == AdminAuditLog.admin_user_id)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .limit(limit)
    )
    items: list[AuditLogOut] = []
    for log, admin_email in result.all():
        item = AuditLogOut.model_validate(log)
        item.admin_email = admin_email
        items.append(item)
    return items


@router.get("/overview", response_model=OverviewResponse)
async def overview(
    _auth: Annotated[AdminAuth, Depends(get_current_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OverviewResponse:
    admin_count = (
        await db.execute(select(func.count()).select_from(AdminUser))
    ).scalar_one()
    active_admin_count = (
        await db.execute(
            select(func.count()).select_from(AdminUser).where(AdminUser.status == "active")
        )
    ).scalar_one()
    status_rows = await db.execute(
        select(EmailOutbox.status, func.count()).group_by(EmailOutbox.status)
    )
    counts = EmailStatusCounts()
    for email_status, count in status_rows.all():
        if hasattr(counts, email_status):
            setattr(counts, email_status, count)
    since = datetime.now(UTC) - timedelta(days=7)
    audit_events_7d = (
        await db.execute(
            select(func.count())
            .select_from(AdminAuditLog)
            .where(AdminAuditLog.created_at >= since)
        )
    ).scalar_one()
    email_view = await get_email_settings_view(db)

    return OverviewResponse(
        admin_count=admin_count,
        active_admin_count=active_admin_count,
        email=counts,
        email_configured=email_view.password_set,
        email_host=email_view.host,
        email_from_address=email_view.from_address,
        audit_events_7d=audit_events_7d,
        recent_audits=await _recent_audits(db, 8),
    )


@router.get("/audit-logs", response_model=AuditLogListResponse)
async def list_audit_logs(
    _auth: Annotated[AdminAuth, Depends(get_current_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    action: Annotated[str | None, Query(max_length=120)] = None,
    target_type: Annotated[str | None, Query(max_length=60)] = None,
    target_id: Annotated[str | None, Query(max_length=120)] = None,
    admin_user_id: Annotated[UUID | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query()] = None,
) -> AuditLogListResponse:
    filters = _audit_filters(
        action=action,
        target_type=target_type,
        target_id=target_id,
        admin_user_id=admin_user_id,
        q=q,
        start=start,
        end=end,
    )
    result = await db.execute(
        select(AdminAuditLog, AdminUser.email)
        .outerjoin(AdminUser, AdminUser.id == AdminAuditLog.admin_user_id)
        .where(*filters)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    )
    items: list[AuditLogOut] = []
    for log, admin_email in result.all():
        item = AuditLogOut.model_validate(log)
        item.admin_email = admin_email
        items.append(item)
    total = (
        await db.execute(select(func.count()).select_from(AdminAuditLog).where(*filters))
    ).scalar_one()
    return AuditLogListResponse(items=items, total=int(total))


def _audit_filters(
    *,
    action: str | None,
    target_type: str | None,
    target_id: str | None,
    admin_user_id: UUID | None,
    q: str | None,
    start: date | None,
    end: date | None,
) -> list[Any]:
    filters: list[Any] = []
    if action and action.strip():
        filters.append(AdminAuditLog.action.ilike(f"{action.strip()}%"))
    if target_type and target_type.strip():
        filters.append(AdminAuditLog.target_type == target_type.strip())
    if target_id and target_id.strip():
        filters.append(AdminAuditLog.target_id == target_id.strip())
    if admin_user_id is not None:
        filters.append(AdminAuditLog.admin_user_id == admin_user_id)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        filters.append(
            or_(
                AdminAuditLog.action.ilike(pattern),
                AdminAuditLog.target_id.ilike(pattern),
                cast(AdminAuditLog.ip, String).ilike(pattern),
            )
        )
    tz = ZoneInfo("Asia/Shanghai")
    if start is not None:
        filters.append(
            AdminAuditLog.created_at >= datetime.combine(start, time.min, tzinfo=tz)
        )
    if end is not None:
        filters.append(
            AdminAuditLog.created_at
            < datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
        )
    return filters


@router.get("/audit-logs/export")
async def export_audit_logs(
    _auth: Annotated[AdminAuth, Depends(get_current_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    action: Annotated[str | None, Query(max_length=120)] = None,
    target_type: Annotated[str | None, Query(max_length=60)] = None,
    target_id: Annotated[str | None, Query(max_length=120)] = None,
    admin_user_id: Annotated[UUID | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query()] = None,
) -> Response:
    filters = _audit_filters(
        action=action,
        target_type=target_type,
        target_id=target_id,
        admin_user_id=admin_user_id,
        q=q,
        start=start,
        end=end,
    )
    rows = await db.execute(
        select(AdminAuditLog, AdminUser.email)
        .outerjoin(AdminUser, AdminUser.id == AdminAuditLog.admin_user_id)
        .where(*filters)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .limit(10000)
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["时间", "管理员", "操作", "对象类型", "对象 ID", "IP", "变更前", "变更后"]
    )
    for log, admin_email in rows.all():
        writer.writerow(
            [
                log.created_at.isoformat(),
                admin_email or "",
                log.action,
                log.target_type or "",
                log.target_id or "",
                str(log.ip) if log.ip is not None else "",
                json.dumps(log.before, ensure_ascii=False) if log.before else "",
                json.dumps(log.after, ensure_ascii=False) if log.after else "",
            ]
        )
    filename = f"audit-logs-{datetime.now(UTC).date().isoformat()}.csv"
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
