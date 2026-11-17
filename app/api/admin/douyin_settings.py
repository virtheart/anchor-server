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
from app.services.audit import record_audit
from app.services.douyin_settings import (
    DouyinOAuthSettingsUpdate,
    DouyinOAuthSettingsView,
    get_douyin_settings_view,
    save_douyin_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


@router.get("/douyin", response_model=DouyinOAuthSettingsView)
async def read_douyin_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> DouyinOAuthSettingsView:
    return await get_douyin_settings_view(db)


@router.put("/douyin", response_model=DouyinOAuthSettingsView)
async def update_douyin_settings(
    payload: DouyinOAuthSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> DouyinOAuthSettingsView:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    if payload.clear_client_secret and payload.client_secret:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新的 Client Secret 和清除密钥",
        )

    after, before = await save_douyin_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.douyin.updated",
        target_type="app_settings",
        target_id="douyin",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after
