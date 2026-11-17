from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.api.health import checks_healthy, dependency_checks
from app.core.db import get_session
from app.core.rabbit import queue_status
from app.services.alerts import alert_snapshot
from app.services.audit import record_audit
from app.services.backups import list_backups as read_backups
from app.services.backups import run_backup as execute_backup

router = APIRouter(prefix="/system", tags=["admin-system"])

_READERS = require_roles("superadmin", "admin", "support", "analyst")
_WRITERS = ("superadmin", "admin")


class BackupItem(BaseModel):
    name: str
    size_bytes: int
    created_at: datetime


class BackupList(BaseModel):
    available: bool
    directory: str
    items: list[BackupItem]


class AlertOut(BaseModel):
    id: str
    severity: str
    title: str
    detail: str
    first_seen: str | None = None
    last_seen: str | None = None
    resolved_at: str | None = None


class AlertSnapshot(BaseModel):
    active: list[AlertOut]
    history: list[AlertOut]


class SystemStatusOut(BaseModel):
    status: str
    checks: dict[str, dict[str, Any]]
    queue: dict[str, Any]
    backups: BackupList
    alerts: AlertSnapshot


class BackupRunOut(BaseModel):
    ok: bool
    message: str
    backups: BackupList


def _list_backups() -> BackupList:
    return BackupList.model_validate(read_backups())


@router.get("/status", response_model=SystemStatusOut)
async def system_status(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
) -> SystemStatusOut:
    checks = await dependency_checks()
    return SystemStatusOut(
        status="ok" if checks_healthy(checks) else "degraded",
        checks=checks,
        queue=await queue_status(),
        backups=_list_backups(),
        alerts=AlertSnapshot.model_validate(await alert_snapshot()),
    )


@router.get("/alerts", response_model=AlertSnapshot)
async def list_alerts(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
) -> AlertSnapshot:
    return AlertSnapshot.model_validate(await alert_snapshot())


@router.get("/backups", response_model=BackupList)
async def list_backups(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
) -> BackupList:
    return _list_backups()


@router.post("/backups/run", response_model=BackupRunOut)
async def run_backup(
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BackupRunOut:
    if auth.admin.role not in _WRITERS:
        raise HTTPException(status_code=403, detail="没有操作权限")
    ok, message = await execute_backup()
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=message
        )

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="system.backup",
        target_type="backup",
        after={"message": message[:200]},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return BackupRunOut(
        ok=True,
        message=message or "备份完成",
        backups=_list_backups(),
    )
