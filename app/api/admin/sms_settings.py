from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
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
from app.services.otp import OtpTargetError, normalize_phone
from app.services.sms import SmsError, send_test_sms
from app.services.sms_settings import (
    SmsSettingsUpdate,
    SmsSettingsView,
    get_sms_settings,
    get_sms_settings_view,
    save_sms_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


class SmsTestRequest(BaseModel):
    to: str = Field(min_length=11, max_length=20)
    template: str = Field(default="login", max_length=40)


class SmsTestResponse(BaseModel):
    status: Literal["sent"]
    message: str
    to: str


def _ensure_config_role(auth: AdminAuth) -> None:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")


@router.get("/sms", response_model=SmsSettingsView)
async def read_sms_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SmsSettingsView:
    return await get_sms_settings_view(db)


@router.put("/sms", response_model=SmsSettingsView)
async def update_sms_settings(
    payload: SmsSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SmsSettingsView:
    _ensure_config_role(auth)
    if payload.clear_access_key_secret and payload.access_key_secret:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新的 AccessKey Secret 和清除密钥",
        )

    after, before = await save_sms_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.sms.updated",
        target_type="app_settings",
        target_id="sms",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after


@router.post("/sms/test", response_model=SmsTestResponse)
async def send_sms_test(
    payload: SmsTestRequest,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> SmsTestResponse:
    _ensure_config_role(auth)
    try:
        phone = normalize_phone(payload.to)
    except OtpTargetError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    config = await get_sms_settings(db)
    try:
        await send_test_sms(config, phone=phone, template_key=payload.template)
    except SmsError as exc:
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="settings.sms.test_failed",
            target_type="phone",
            target_id=phone,
            after={"to": phone, "template": payload.template, "error": str(exc)[:500]},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.sms.test_sent",
        target_type="phone",
        target_id=phone,
        after={"to": phone, "template": payload.template},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return SmsTestResponse(status="sent", message="测试短信已发送", to=phone)
