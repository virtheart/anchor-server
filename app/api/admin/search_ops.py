from typing import Annotated, Any, Literal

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
from app.core.db import get_session
from app.core.rabbit import publish_job, queue_status
from app.services import search as search_service
from app.services.audit import record_audit

router = APIRouter(prefix="/search", tags=["admin-search"])

_READERS = require_roles("superadmin", "admin", "support", "analyst")
_WRITERS = ("superadmin", "admin")


class SearchStatusOut(BaseModel):
    meilisearch: dict[str, Any]
    queue: dict[str, Any]


class ReindexRequest(BaseModel):
    mode: Literal["queue", "sync"] = "queue"


class ReindexOut(BaseModel):
    mode: str
    queued: bool
    tasks: int | None = None
    projects: int | None = None
    queue: dict[str, Any]


@router.get("/status", response_model=SearchStatusOut)
async def status_overview(
    _auth: Annotated[AdminAuth, Depends(_READERS)],
) -> SearchStatusOut:
    return SearchStatusOut(
        meilisearch=await search_service.index_status(),
        queue=await queue_status(),
    )


@router.post("/reindex", response_model=ReindexOut)
async def reindex(
    payload: ReindexRequest,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ReindexOut:
    if auth.admin.role not in _WRITERS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限"
        )
    if payload.mode == "queue":
        queued = await publish_job("search.reindex")
        if not queued:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="任务队列不可用，无法投递重建任务",
            )
        after: dict[str, Any] = {"mode": "queue"}
        tasks = projects = None
    else:
        counts = await search_service.reindex_all()
        after = {"mode": "sync", **counts}
        tasks = counts["tasks"]
        projects = counts["projects"]

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="search.reindex",
        target_type="search_index",
        after=after,
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return ReindexOut(
        mode=payload.mode,
        queued=payload.mode == "queue",
        tasks=tasks,
        projects=projects,
        queue=await queue_status(),
    )
