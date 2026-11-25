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
from app.services import getui
from app.services.audit import record_audit
from app.services.getui_settings import (
    GetuiSettingsUpdate,
    GetuiSettingsView,
    get_getui_settings,
    get_getui_settings_view,
    save_getui_settings,
)

router = APIRouter(prefix="/settings", tags=["admin-settings"])


class PushTestIn(BaseModel):
    cid: str = Field(min_length=8, max_length=160)
    title: str = Field(default="Anchor 推送测试", min_length=1, max_length=100)
    body: str = Field(default="如果你看到这条通知，个推通道已打通。", min_length=1, max_length=300)
    kind: Literal["task_reminder", "comment_added"] = "task_reminder"


class PushTestOut(BaseModel):
    accepted: int
    failed: int
    message: str


@router.get("/getui", response_model=GetuiSettingsView)
async def read_getui_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> GetuiSettingsView:
    return await get_getui_settings_view(db)


@router.put("/getui", response_model=GetuiSettingsView)
async def update_getui_settings(
    payload: GetuiSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> GetuiSettingsView:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    if payload.clear_app_secret and payload.app_secret:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新的 App Secret 和清除密钥",
        )
    if payload.clear_master_secret and payload.master_secret:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="不能同时设置新的 Master Secret 和清除密钥",
        )

    after, before = await save_getui_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.getui.updated",
        target_type="app_settings",
        target_id="getui",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after


@router.post("/getui/test", response_model=PushTestOut)
async def send_test_push(
    payload: PushTestIn,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PushTestOut:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")
    settings = await get_getui_settings(db)
    if not settings.configured:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="个推尚未启用或凭证不完整"
        )
    try:
        result = await getui.send_notification(
            settings,
            cids=[payload.cid.strip()],
            title=payload.title.strip(),
            body=payload.body.strip(),
            data={"type": "push_test", "kind": payload.kind},
            ttl_seconds=600,
        )
    except getui.GetuiError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)
        ) from exc

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="push.test",
        target_type="getui",
        after={
            "cid_suffix": payload.cid.strip()[-6:],
            "accepted": result.accepted,
            "failed": result.failed,
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return PushTestOut(
        accepted=result.accepted,
        failed=result.failed,
        message=result.message,
    )
