from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.services.alipay_settings import (
    AlipayOAuthSettingsUpdate,
    AlipayOAuthSettingsView,
    get_alipay_settings_view,
    save_alipay_settings,
)
from app.services.audit import record_audit

router = APIRouter(prefix="/settings", tags=["admin-settings"])


@router.get("/alipay", response_model=AlipayOAuthSettingsView)
async def read_alipay_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AlipayOAuthSettingsView:
    return await get_alipay_settings_view(db)


@router.put("/alipay", response_model=AlipayOAuthSettingsView)
async def update_alipay_settings(
    payload: AlipayOAuthSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AlipayOAuthSettingsView:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    if payload.clear_app_private_key and payload.app_private_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新的应用私钥和清除私钥",
        )

    after, before = await save_alipay_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.alipay.updated",
        target_type="app_settings",
        target_id="alipay",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after
