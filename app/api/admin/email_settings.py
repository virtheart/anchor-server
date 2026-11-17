from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.services.audit import record_audit
from app.services.email import EmailError, send_test_email
from app.services.settings import (
    EmailSettingsUpdate,
    EmailSettingsView,
    get_email_settings,
    get_email_settings_view,
    save_email_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


class EmailTestRequest(BaseModel):
    to: EmailStr | None = None


class EmailTestResponse(BaseModel):
    status: Literal["sent"]
    message: str
    outbox_id: UUID
    to: str


def _ensure_config_role(auth: AdminAuth) -> None:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")


@router.get("/email", response_model=EmailSettingsView)
async def read_email_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailSettingsView:
    return await get_email_settings_view(db)


@router.put("/email", response_model=EmailSettingsView)
async def update_email_settings(
    payload: EmailSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailSettingsView:
    _ensure_config_role(auth)
    if payload.clear_password and payload.password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新密码和清除密码",
        )

    after, before = await save_email_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.email.updated",
        target_type="app_settings",
        target_id="email",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after


@router.post("/email/test", response_model=EmailTestResponse)
async def send_email_test(
    payload: EmailTestRequest,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailTestResponse:
    _ensure_config_role(auth)
    recipient = str(payload.to or auth.admin.email)
    config = await get_email_settings(db)
    try:
        outbox = await send_test_email(
            db,
            config,
            to=recipient,
            created_by=auth.admin.id,
        )
    except EmailError as exc:
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="settings.email.test_failed",
            target_type="email",
            target_id=recipient,
            after={"to": recipient, "error": str(exc)[:500]},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.email.test_sent",
        target_type="email",
        target_id=recipient,
        after={"to": recipient, "outbox_id": str(outbox.id)},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return EmailTestResponse(
        status="sent",
        message="测试邮件已发送",
        outbox_id=outbox.id,
        to=recipient,
    )
