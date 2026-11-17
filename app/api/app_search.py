from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.services import search as search_service

router = APIRouter(prefix="/app", tags=["app-search"])


class SearchTaskOut(BaseModel):
    id: UUID
    title: str
    project_id: UUID | None
    project_name: str | None
    project_color: str | None
    priority: int
    done: bool
    scheduled_on: date | None
    assignee_id: UUID | None
    assignee_name: str | None


class SearchProjectOut(BaseModel):
    id: UUID
    name: str
    icon: str
    color: str
    task_count: int
    done_count: int


class SearchOut(BaseModel):
    tasks: list[SearchTaskOut]
    projects: list[SearchProjectOut]
    source: Literal["meilisearch", "database"]


@router.get("/search", response_model=SearchOut)
async def search(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100)] = "",
    due: search_service.DuePreset | None = None,
    priority: Annotated[int | None, Query(ge=1, le=4)] = None,
    assigned: bool = False,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> SearchOut:
    query = q.strip()
    if not query and due is None and priority is None and not assigned:
        return SearchOut(tasks=[], projects=[], source="database")
    tasks, projects, source = await search_service.search(
        db,
        auth.user.id,
        query,
        due=due,
        priority=priority,
        assigned=assigned,
        limit=limit,
    )
    return SearchOut(tasks=tasks, projects=projects, source=source)
