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
from app.services.free_limits_settings import (
    FreeLimitsSettingsUpdate,
    FreeLimitsSettingsView,
    get_free_limits_settings_view,
    save_free_limits_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


@router.get("/free-limits", response_model=FreeLimitsSettingsView)
async def read_free_limits_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> FreeLimitsSettingsView:
    return await get_free_limits_settings_view(db)


@router.put("/free-limits", response_model=FreeLimitsSettingsView)
async def update_free_limits_settings(
    payload: FreeLimitsSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> FreeLimitsSettingsView:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")

    after, before = await save_free_limits_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.free_limits.updated",
        target_type="app_settings",
        target_id="free_limits",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after
