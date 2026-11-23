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
from app.models.app_release import AppRelease
from app.models.app_user import AppUser
from app.models.assistant import AssistantUsage
from app.models.billing import BillingOrder
from app.models.email import EmailOutbox
from app.models.feedback import AppFeedback
from app.models.membership import AppUserMembership
from app.services.alipay_settings import get_alipay_settings
from app.services.assistant_settings import get_assistant_settings
from app.services.getui_settings import get_getui_settings
from app.services.settings import get_email_settings_view
from app.services.storage_settings import get_storage_settings

router = APIRouter(tags=["admin-overview"])

TZ = ZoneInfo("Asia/Shanghai")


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


class OverviewUsers(BaseModel):
    total: int
    active: int
    disabled: int
    new_today: int
    new_7d: int
    pro: int
    pro_lifetime: int


class RevenueDay(BaseModel):
    date: str
    orders: int
    amount_cents: int


class ProductSales(BaseModel):
    product_code: str
    product_name: str
    orders: int
    amount_cents: int


class OverviewBilling(BaseModel):
    paid_orders: int
    paid_amount_cents: int
    today_orders: int
    today_amount_cents: int
    pending_orders: int
    failed_orders: int
    trend: list[RevenueDay]
    products: list[ProductSales]


class OverviewAssistant(BaseModel):
    calls_today: int
    users_today: int
    calls_7d: int
    free_daily_limit: int
    pro_daily_limit: int


class OverviewFeedback(BaseModel):
    open: int
    in_progress: int
    resolved_7d: int


class OverviewRelease(BaseModel):
    platform: str
    version_label: str
    created_at: datetime
    download_count: int


class OverviewServices(BaseModel):
    email: bool
    alipay_payment: bool
    storage: bool
    assistant: bool
    push: bool


class OverviewResponse(BaseModel):
    admin_count: int
    active_admin_count: int
    users: OverviewUsers
    billing: OverviewBilling
    assistant: OverviewAssistant
    feedback: OverviewFeedback
    releases: list[OverviewRelease]
    services: OverviewServices
    email: EmailStatusCounts
    email_configured: bool
    email_host: str
    email_from_address: str
    audit_events_7d: int
    recent_audits: list[AuditLogOut]


def _day_start(offset_days: int = 0) -> datetime:
    """返回上海时区某天的零点，offset_days 表示往前推几天。"""
    day = datetime.now(TZ).date() - timedelta(days=offset_days)
    return datetime.combine(day, time.min, tzinfo=TZ)


async def _user_stats(db: AsyncSession) -> OverviewUsers:
    total = (await db.execute(select(func.count()).select_from(AppUser))).scalar_one()
    active = (
        await db.execute(
            select(func.count()).select_from(AppUser).where(AppUser.status == "active")
        )
    ).scalar_one()
    new_today = (
        await db.execute(
            select(func.count())
            .select_from(AppUser)
            .where(AppUser.created_at >= _day_start())
        )
    ).scalar_one()
    new_7d = (
        await db.execute(
            select(func.count())
            .select_from(AppUser)
            .where(AppUser.created_at >= _day_start(6))
        )
    ).scalar_one()
    now = datetime.now(UTC)
    pro = (
        await db.execute(
            select(func.count())
            .select_from(AppUserMembership)
            .where(
                AppUserMembership.plan == "pro",
                (AppUserMembership.lifetime.is_(True))
                | (AppUserMembership.expires_at > now),
            )
        )
    ).scalar_one()
    pro_lifetime = (
        await db.execute(
            select(func.count())
            .select_from(AppUserMembership)
            .where(
                AppUserMembership.plan == "pro",
                AppUserMembership.lifetime.is_(True),
                AppUserMembership.expires_at > now,
            )
        )
    ).scalar_one()
    return OverviewUsers(
        total=int(total),
        active=int(active),
        disabled=int(total - active),
        new_today=int(new_today),
        new_7d=int(new_7d),
        pro=int(pro),
        pro_lifetime=int(pro_lifetime),
    )


async def _billing_stats(db: AsyncSession) -> OverviewBilling:
    product_rows = (
        await db.execute(
            select(
                BillingOrder.product_code,
                BillingOrder.product_name,
                func.count(),
                func.coalesce(func.sum(BillingOrder.amount_cents), 0),
            )
            .where(BillingOrder.status == "paid")
            .group_by(BillingOrder.product_code, BillingOrder.product_name)
            .order_by(func.sum(BillingOrder.amount_cents).desc())
        )
    ).all()
    products = [
        ProductSales(
            product_code=code,
            product_name=name,
            orders=int(orders),
            amount_cents=int(amount),
        )
        for code, name, orders, amount in product_rows
    ]
    paid_orders = sum(item.orders for item in products)
    paid_amount_cents = sum(item.amount_cents for item in products)

    today_rows = (
        await db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(BillingOrder.amount_cents), 0),
            ).where(BillingOrder.status == "paid", BillingOrder.paid_at >= _day_start())
        )
    ).one()

    status_rows = (
        await db.execute(select(BillingOrder.status, func.count()).group_by(BillingOrder.status))
    ).all()
    status_counts = {status: int(count) for status, count in status_rows}

    buckets: dict[str, list[int]] = {}
    days: list[str] = []
    for offset in range(6, -1, -1):
        key = (_day_start(offset)).date().isoformat()
        days.append(key)
        buckets[key] = [0, 0]
    paid_rows = (
        await db.execute(
            select(BillingOrder.paid_at, BillingOrder.amount_cents).where(
                BillingOrder.status == "paid",
                BillingOrder.paid_at.is_not(None),
                BillingOrder.paid_at >= _day_start(6),
            )
        )
    ).all()
    for paid_at, amount_cents in paid_rows:
        key = paid_at.astimezone(TZ).date().isoformat()
        if key in buckets:
            buckets[key][0] += 1
            buckets[key][1] += int(amount_cents)

    return OverviewBilling(
        paid_orders=paid_orders,
        paid_amount_cents=paid_amount_cents,
        today_orders=int(today_rows[0]),
        today_amount_cents=int(today_rows[1]),
        pending_orders=status_counts.get("pending", 0),
        failed_orders=status_counts.get("failed", 0),
        trend=[
            RevenueDay(date=key, orders=buckets[key][0], amount_cents=buckets[key][1])
            for key in days
        ],
        products=products,
    )


async def _assistant_stats(db: AsyncSession) -> OverviewAssistant:
    config = await get_assistant_settings(db)
    calls_today = (
        await db.execute(
            select(func.count())
            .select_from(AssistantUsage)
            .where(AssistantUsage.created_at >= _day_start())
        )
    ).scalar_one()
    users_today = (
        await db.execute(
            select(func.count(func.distinct(AssistantUsage.app_user_id))).where(
                AssistantUsage.created_at >= _day_start()
            )
        )
    ).scalar_one()
    calls_7d = (
        await db.execute(
            select(func.count())
            .select_from(AssistantUsage)
            .where(AssistantUsage.created_at >= _day_start(6))
        )
    ).scalar_one()
    return OverviewAssistant(
        calls_today=int(calls_today),
        users_today=int(users_today),
        calls_7d=int(calls_7d),
        free_daily_limit=config.free_daily_limit,
        pro_daily_limit=config.pro_daily_limit,
    )


async def _feedback_stats(db: AsyncSession) -> OverviewFeedback:
    rows = (
        await db.execute(select(AppFeedback.status, func.count()).group_by(AppFeedback.status))
    ).all()
    counts = {status: int(count) for status, count in rows}
    resolved_7d = (
        await db.execute(
            select(func.count())
            .select_from(AppFeedback)
            .where(AppFeedback.resolved_at >= _day_start(6))
        )
    ).scalar_one()
    return OverviewFeedback(
        open=counts.get("open", 0),
        in_progress=counts.get("in_progress", 0),
        resolved_7d=int(resolved_7d),
    )


async def _latest_releases(db: AsyncSession) -> list[OverviewRelease]:
    releases: list[OverviewRelease] = []
    for platform in ("android", "ios"):
        row = (
            await db.execute(
                select(AppRelease)
                .where(AppRelease.platform == platform, AppRelease.published.is_(True))
                .order_by(AppRelease.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is not None:
            releases.append(
                OverviewRelease(
                    platform=row.platform,
                    version_label=row.version_label,
                    created_at=row.created_at,
                    download_count=row.download_count,
                )
            )
    return releases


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
    alipay_config = await get_alipay_settings(db)
    assistant_config = await get_assistant_settings(db)
    storage_config = await get_storage_settings(db)
    push_config = await get_getui_settings(db)

    return OverviewResponse(
        admin_count=admin_count,
        active_admin_count=active_admin_count,
        users=await _user_stats(db),
        billing=await _billing_stats(db),
        assistant=await _assistant_stats(db),
        feedback=await _feedback_stats(db),
        releases=await _latest_releases(db),
        services=OverviewServices(
            email=bool(email_view.enabled and email_view.host and email_view.password_set),
            alipay_payment=alipay_config.payment_configured,
            storage=storage_config.ready,
            assistant=assistant_config.ready,
            push=push_config.configured,
        ),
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
