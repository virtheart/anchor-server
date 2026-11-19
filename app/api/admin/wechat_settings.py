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
from app.services.wechat_settings import (
    WeChatOAuthSettingsUpdate,
    WeChatOAuthSettingsView,
    get_wechat_settings_view,
    save_wechat_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


@router.get("/wechat", response_model=WeChatOAuthSettingsView)
async def read_wechat_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WeChatOAuthSettingsView:
    return await get_wechat_settings_view(db)


@router.put("/wechat", response_model=WeChatOAuthSettingsView)
async def update_wechat_settings(
    payload: WeChatOAuthSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WeChatOAuthSettingsView:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    if payload.clear_app_secret and payload.app_secret:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新的 AppSecret 和清除密钥",
        )
    if payload.universal_link and not payload.universal_link.startswith("https://"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Universal Link 必须是 https:// 开头的完整地址",
        )

    after, before = await save_wechat_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.wechat.updated",
        target_type="app_settings",
        target_id="wechat",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after
