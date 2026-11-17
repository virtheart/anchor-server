from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.app_user import AppUser
from app.models.notification import Notification
from app.models.push import AppDeviceToken, PushCampaign
from app.services import getui
from app.services.audit import record_audit
from app.services.getui_settings import get_getui_settings
from app.services.notifications import publish_notifications

router = APIRouter(prefix="/push", tags=["admin-push"])

_READERS = require_roles("superadmin", "admin", "support")
_MAX_TARGET_USERS = 1000


class CampaignOut(BaseModel):
    id: UUID
    title: str
    body: str
    target: str
    status: str
    user_count: int
    cid_count: int
    sent_count: int
    failed_count: int
    error: str | None
    detail: dict
    created_at: datetime
    sent_at: datetime | None

    @classmethod
    def from_model(cls, item: PushCampaign) -> "CampaignOut":
        return cls(
            id=item.id,
            title=item.title,
            body=item.body,
            target=item.target,
            status=item.status,
            user_count=item.user_count,
            cid_count=item.cid_count,
            sent_count=item.sent_count,
            failed_count=item.failed_count,
            error=item.error,
            detail=item.detail or {},
            created_at=item.created_at,
            sent_at=item.sent_at,
        )


class CampaignListOut(BaseModel):
    items: list[CampaignOut]


class PushTargetsOut(BaseModel):
    active_users: int
    devices: int
    push_users: int
    getui_configured: bool


class CampaignSendIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=500)
    target: Literal["all", "users"] = "all"
    user_ids: list[UUID] = []

    @field_validator("title", "body")
    @classmethod
    def strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("内容不能为空")
        return value


@router.get("/targets", response_model=PushTargetsOut)
async def read_targets(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PushTargetsOut:
    active_users = int(
        await db.scalar(
            select(func.count(AppUser.id)).where(AppUser.status == "active")
        )
        or 0
    )
    devices = int(
        await db.scalar(
            select(func.count(AppDeviceToken.id)).where(AppDeviceToken.push_enabled.is_(True))
        )
        or 0
    )
    push_users = int(
        await db.scalar(
            select(func.count(func.distinct(AppDeviceToken.app_user_id))).where(
                AppDeviceToken.push_enabled.is_(True)
            )
        )
        or 0
    )
    settings = await get_getui_settings(db)
    return PushTargetsOut(
        active_users=active_users,
        devices=devices,
        push_users=push_users,
        getui_configured=settings.configured,
    )


@router.get("/campaigns", response_model=CampaignListOut)
async def list_campaigns(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> CampaignListOut:
    items = (
        await db.scalars(
            select(PushCampaign).order_by(PushCampaign.created_at.desc()).limit(limit)
        )
    ).all()
    return CampaignListOut(items=[CampaignOut.from_model(item) for item in items])


@router.post("/campaigns", response_model=CampaignOut)
async def send_campaign(
    payload: CampaignSendIn,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CampaignOut:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")

    user_filter = []
    if payload.target == "users":
        selected = list(dict.fromkeys(payload.user_ids))
        if not selected:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="请选择目标用户"
            )
        if len(selected) > _MAX_TARGET_USERS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"单次最多选择 {_MAX_TARGET_USERS} 位用户",
            )
        user_filter.append(AppUser.id.in_(selected))

    users = (
        await db.scalars(
            select(AppUser).where(AppUser.status == "active", *user_filter)
        )
    ).all()
    if not users:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="没有匹配的活跃用户"
        )
    user_ids = [user.id for user in users]

    campaign = PushCampaign(
        admin_user_id=auth.admin.id,
        title=payload.title,
        body=payload.body,
        target=payload.target,
        status="pending",
        user_count=len(user_ids),
    )
    db.add(campaign)
    await db.flush()

    now = datetime.now(UTC)
    inserted = (
        (
            await db.execute(
                pg_insert(Notification)
                .values(
                    [
                        {
                            "app_user_id": user_id,
                            "kind": "announcement",
                            "title": payload.title,
                            "body": payload.body,
                            "scheduled_for": now,
                            "dedupe_key": f"announcement:{campaign.id}",
                            "data": {"campaign_id": str(campaign.id)},
                        }
                        for user_id in user_ids
                    ]
                )
                .on_conflict_do_nothing(
                    index_elements=[Notification.app_user_id, Notification.dedupe_key]
                )
                .returning(Notification)
            )
        )
        .scalars()
        .all()
    )
    await db.commit()

    await publish_notifications(db, list(inserted))

    settings = await get_getui_settings(db)
    cids = list(
        (
            await db.scalars(
                select(AppDeviceToken.client_id).where(
                    AppDeviceToken.app_user_id.in_(user_ids),
                    AppDeviceToken.push_enabled.is_(True),
                    AppDeviceToken.provider == "getui",
                )
            )
        ).all()
    )
    campaign.cid_count = len(cids)

    error: str | None = None
    detail: dict = {"notified_in_app": len(inserted)}
    if not settings.configured:
        campaign.status = "failed"
        error = "个推未启用或凭证不完整，本次仅发送站内通知"
    elif not cids:
        campaign.status = "failed"
        error = "目标用户还没有注册个推设备的记录"
    else:
        try:
            result = await getui.send_notification(
                settings,
                cids=cids,
                title=payload.title,
                body=payload.body,
                data={
                    "type": "announcement",
                    "campaign_id": str(campaign.id),
                },
                ttl_seconds=72 * 3600,
            )
            campaign.sent_count = result.accepted
            campaign.failed_count = result.failed
            detail.update(
                {
                    "code": result.code,
                    "message": result.message,
                    "accepted": result.accepted,
                    "failed": result.failed,
                }
            )
            if result.accepted > 0 and result.failed == 0:
                campaign.status = "sent"
            elif result.accepted > 0:
                campaign.status = "partial"
            else:
                campaign.status = "failed"
                error = result.message
        except getui.GetuiError as exc:
            campaign.status = "failed"
            error = str(exc)
    campaign.error = error
    campaign.detail = detail
    campaign.sent_at = datetime.now(UTC)
    await db.commit()

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="push.campaign.sent",
        target_type="push_campaign",
        target_id=str(campaign.id),
        after={
            "title": payload.title,
            "target": payload.target,
            "user_count": campaign.user_count,
            "cid_count": campaign.cid_count,
            "sent_count": campaign.sent_count,
            "failed_count": campaign.failed_count,
            "status": campaign.status,
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return CampaignOut.from_model(campaign)
