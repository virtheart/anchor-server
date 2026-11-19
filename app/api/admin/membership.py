from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.admin import AdminUser
from app.models.app_user import AppUser
from app.models.membership import MembershipRedemption, RedemptionCode
from app.services import membership as membership_service
from app.services.account_push import push_account
from app.services.audit import record_audit
from app.services.membership import MembershipError
from app.services.notifications import emit_notification, publish_notifications

router = APIRouter(prefix="/membership", tags=["admin-membership"])

_READERS = require_roles("superadmin", "admin", "support", "analyst")
_WRITERS = ("superadmin", "admin")

CodeStatus = Literal["active", "disabled"]


class CreateCodesRequest(BaseModel):
    plan: Literal["pro"] = "pro"
    duration_days: int = Field(ge=1, le=3650)
    max_uses: int = Field(default=1, ge=1, le=100000)
    count: int = Field(default=1, ge=1, le=200)
    expires_at: datetime | None = None
    note: str | None = Field(default=None, max_length=200)


class CodeItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    plan: str
    duration_days: int
    max_uses: int
    used_count: int
    status: str
    expires_at: datetime | None
    note: str | None
    created_by_admin_id: UUID | None
    created_by_email: str | None = None
    created_at: datetime


class CodeList(BaseModel):
    items: list[CodeItem]
    total: int


class CodeUpdate(BaseModel):
    status: CodeStatus


class RedemptionItem(BaseModel):
    id: UUID
    code: str | None
    app_user_id: UUID
    user_display_name: str | None
    user_phone: str | None
    user_email: str | None
    plan: str
    duration_days: int
    expires_at: datetime
    source: str
    created_by_admin_id: UUID | None
    created_at: datetime


class RedemptionList(BaseModel):
    items: list[RedemptionItem]
    total: int


class GrantRequest(BaseModel):
    app_user_id: UUID
    duration_days: int = Field(ge=1, le=3650)
    note: str | None = Field(default=None, max_length=200)


class GrantOut(BaseModel):
    app_user_id: UUID
    plan: str
    expires_at: datetime
    duration_days: int


def _ensure_writer(auth: AdminAuth) -> None:
    if auth.admin.role not in _WRITERS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限"
        )


@router.get("/codes", response_model=CodeList)
async def list_codes(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    status_filter: Annotated[CodeStatus | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CodeList:
    filters = []
    if status_filter is not None:
        filters.append(RedemptionCode.status == status_filter)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        filters.append(
            or_(
                RedemptionCode.code.ilike(pattern),
                RedemptionCode.note.ilike(pattern),
            )
        )
    rows = await db.execute(
        select(RedemptionCode, AdminUser.email)
        .outerjoin(AdminUser, AdminUser.id == RedemptionCode.created_by_admin_id)
        .where(*filters)
        .order_by(RedemptionCode.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    items = []
    for code, email in rows.all():
        item = CodeItem.model_validate(code)
        item.created_by_email = email
        items.append(item)
    total = (
        await db.execute(
            select(func.count()).select_from(RedemptionCode).where(*filters)
        )
    ).scalar_one()
    return CodeList(items=items, total=int(total))


@router.post("/codes", response_model=list[CodeItem], status_code=status.HTTP_201_CREATED)
async def create_codes(
    payload: CreateCodesRequest,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[CodeItem]:
    _ensure_writer(auth)
    if payload.expires_at is not None and payload.expires_at <= datetime.now(UTC):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="兑换截止时间必须晚于现在",
        )
    generated: list[str] = []
    while len(generated) < payload.count:
        batch = {membership_service.generate_code() for _ in range(payload.count * 2)}
        existing = await db.execute(
            select(RedemptionCode.code).where(RedemptionCode.code.in_(batch))
        )
        taken = set(existing.scalars().all())
        for code in batch:
            if code in taken or code in generated:
                continue
            generated.append(code)
            if len(generated) >= payload.count:
                break
    codes = [
        RedemptionCode(
            code=value,
            plan=payload.plan,
            duration_days=payload.duration_days,
            max_uses=payload.max_uses,
            expires_at=payload.expires_at,
            note=payload.note,
            created_by_admin_id=auth.admin.id,
        )
        for value in generated
    ]
    db.add_all(codes)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="membership.codes_created",
        target_type="redemption_code",
        target_id=str(codes[0].id) if codes else None,
        after={
            "count": len(codes),
            "plan": payload.plan,
            "duration_days": payload.duration_days,
            "max_uses": payload.max_uses,
            "expires_at": payload.expires_at.isoformat() if payload.expires_at else None,
            "note": payload.note,
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    for code in codes:
        await db.refresh(code)
    items = [CodeItem.model_validate(code) for code in codes]
    for item in items:
        item.created_by_email = auth.admin.email
    return items


@router.patch("/codes/{code_id}", response_model=CodeItem)
async def update_code(
    code_id: UUID,
    payload: CodeUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CodeItem:
    _ensure_writer(auth)
    code = await db.get(RedemptionCode, code_id)
    if code is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="兑换码不存在"
        )
    before = {"status": code.status}
    code.status = payload.status
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="membership.code_updated",
        target_type="redemption_code",
        target_id=str(code.id),
        before=before,
        after={"status": code.status},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    await db.refresh(code)
    return CodeItem.model_validate(code)


@router.get("/redemptions", response_model=RedemptionList)
async def list_redemptions(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str | None, Query(max_length=120)] = None,
    plan: Annotated[Literal["pro"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RedemptionList:
    filters = []
    if plan is not None:
        filters.append(MembershipRedemption.plan == plan)
    statement = (
        select(MembershipRedemption, RedemptionCode.code, AppUser)
        .outerjoin(RedemptionCode, RedemptionCode.id == MembershipRedemption.code_id)
        .join(AppUser, AppUser.id == MembershipRedemption.app_user_id)
    )
    count_statement = (
        select(func.count())
        .select_from(MembershipRedemption)
        .join(AppUser, AppUser.id == MembershipRedemption.app_user_id)
        .outerjoin(RedemptionCode, RedemptionCode.id == MembershipRedemption.code_id)
    )
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        search = or_(
            RedemptionCode.code.ilike(pattern),
            AppUser.display_name.ilike(pattern),
            AppUser.phone.ilike(pattern),
            AppUser.email.ilike(pattern),
        )
        filters.append(search)
    rows = await db.execute(
        statement.where(*filters)
        .order_by(MembershipRedemption.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    items = [
        RedemptionItem(
            id=item.id,
            code=code,
            app_user_id=user.id,
            user_display_name=user.display_name,
            user_phone=user.phone,
            user_email=user.email,
            plan=item.plan,
            duration_days=item.duration_days,
            expires_at=item.expires_at,
            source=item.source,
            created_by_admin_id=item.created_by_admin_id,
            created_at=item.created_at,
        )
        for item, code, user in rows.all()
    ]
    total = (
        await db.execute(count_statement.where(*filters))
    ).scalar_one()
    return RedemptionList(items=items, total=int(total))


@router.post("/grants", response_model=GrantOut, status_code=status.HTTP_201_CREATED)
async def grant_membership(
    payload: GrantRequest,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> GrantOut:
    _ensure_writer(auth)
    try:
        membership = await membership_service.grant_membership(
            db,
            payload.app_user_id,
            duration_days=payload.duration_days,
            source="manual",
            admin_id=auth.admin.id,
        )
    except MembershipError as error:
        raise HTTPException(
            status_code=error.status_code, detail=error.detail
        ) from error
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="membership.manual_grant",
        target_type="app_user",
        target_id=str(payload.app_user_id),
        after={
            "duration_days": payload.duration_days,
            "expires_at": membership.expires_at.isoformat(),
            "note": payload.note,
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    # 会员落库后再推：先给通知中心留一条记录（同时走个推），再推实时账号状态，
    # 让一直开着 App 的用户立刻看到 Pro 生效，而不必等下次冷启动。
    notification = await emit_notification(
        db,
        app_user_id=payload.app_user_id,
        kind="membership",
        title="Pro 会员已开通",
        body=(
            f"你的 Pro 会员已生效，本次 {payload.duration_days} 天，"
            f"有效期至 {membership.expires_at.astimezone(UTC):%Y-%m-%d}。"
        ),
        dedupe_key=f"membership:{uuid4().hex}",
        data={
            "plan": membership.plan,
            "duration_days": payload.duration_days,
            "expires_at": membership.expires_at.isoformat(),
        },
    )
    if notification is not None:
        await db.commit()
        await publish_notifications(db, [notification])
    await push_account(db, payload.app_user_id, reason="membership_grant")
    return GrantOut(
        app_user_id=payload.app_user_id,
        plan=membership.plan,
        expires_at=membership.expires_at,
        duration_days=payload.duration_days,
    )
