from typing import Annotated

from fastapi import APIRouter, Depends, Request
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
from app.services.auth_settings import (
    AuthPolicyUpdate,
    AuthPolicyView,
    get_auth_policy_view,
    save_auth_policy,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


@router.get("/auth", response_model=AuthPolicyView)
async def read_auth_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AuthPolicyView:
    return await get_auth_policy_view(db)


@router.put("/auth", response_model=AuthPolicyView)
async def update_auth_settings(
    payload: AuthPolicyUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AuthPolicyView:
    after, before = await save_auth_policy(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.auth.updated",
        target_type="app_settings",
        target_id="auth",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after
