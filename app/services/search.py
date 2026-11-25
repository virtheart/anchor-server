"""任务与项目的全文检索。

Meilisearch 只负责「命中哪些 id」：可见性、过滤条件与排序键写进索引，
标题、项目、完成状态等展示字段始终从 PostgreSQL 回读。这样索引文档小、
重建快，也不会出现搜索结果里显示旧标题的问题。

Meilisearch 不可用时（或索引尚未建好导致零命中）自动降级为数据库 ILIKE，
保证搜索页永远有结果。索引维护走 RabbitMQ，见 app/worker.py。
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.app_user import AppUserProfile
from app.models.sharing import ProjectMember
from app.models.task import Project, Task
from app.services import task_recurrence as recurrence

logger = logging.getLogger(__name__)

SearchSource = Literal["meilisearch", "database"]
DuePreset = Literal["today", "week", "overdue"]
FALLBACK_TIMEZONE = "Asia/Shanghai"
BATCH_SIZE = 500
WAIT_TIMEOUT_SECONDS = 10.0

TASK_INDEX_SETTINGS: dict[str, Any] = {
    "searchableAttributes": ["title", "description", "labels"],
    "filterableAttributes": [
        "visible_user_ids",
        "app_user_id",
        "project_id",
        "priority",
        "completed",
        "skipped",
        "is_recurring",
        "deleted",
        "assignee_user_id",
        "scheduled_ts",
    ],
    "sortableAttributes": ["scheduled_ts", "created_ts"],
}

PROJECT_INDEX_SETTINGS: dict[str, Any] = {
    "searchableAttributes": ["name"],
    "filterableAttributes": ["visible_user_ids", "app_user_id"],
    "sortableAttributes": ["created_ts"],
}


class SearchUnavailable(Exception):
    """Meilisearch 请求失败，调用方应降级到数据库搜索。"""


def tasks_index() -> str:
    return f"{settings.search_index_prefix}_tasks"


def projects_index() -> str:
    return f"{settings.search_index_prefix}_projects"


# ── Meilisearch HTTP ────────────────────────────────────────────────────────
async def _request(
    method: str,
    path: str,
    *,
    json: Any = None,
    allow_not_found: bool = False,
) -> Any:
    if not settings.search_enabled:
        raise SearchUnavailable("search disabled")
    url = f"{settings.meili_url.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {settings.meili_master_key}"}
    try:
        async with httpx.AsyncClient(
            timeout=settings.search_timeout_seconds, trust_env=False
        ) as client:
            response = await client.request(method, url, json=json, headers=headers)
    except httpx.HTTPError as exc:
        raise SearchUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if response.status_code == 404 and allow_not_found:
        return None
    if response.status_code >= 400:
        raise SearchUnavailable(f"{response.status_code}: {response.text[:300]}")
    if not response.content:
        return None
    return response.json()


async def _wait_task(task_uid: int | None) -> None:
    if task_uid is None:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_TIMEOUT_SECONDS
    while loop.time() < deadline:
        result = await _request("GET", f"/tasks/{task_uid}")
        status = result.get("status")
        if status == "succeeded":
            return
        if status in {"failed", "canceled"}:
            raise SearchUnavailable(f"index task {task_uid} {status}: {result.get('error')}")
        await asyncio.sleep(0.1)
    raise SearchUnavailable(f"index task {task_uid} timed out")


_ready = False
_ready_lock = asyncio.Lock()


async def ensure_indexes(*, wait: bool = True) -> None:
    global _ready
    if _ready or not settings.search_enabled:
        return
    async with _ready_lock:
        if _ready:
            return
        for uid, definition in (
            (tasks_index(), TASK_INDEX_SETTINGS),
            (projects_index(), PROJECT_INDEX_SETTINGS),
        ):
            if await _request("GET", f"/indexes/{uid}", allow_not_found=True) is None:
                await _request("POST", "/indexes", json={"uid": uid, "primaryKey": "id"})
            settings_task = await _request("PATCH", f"/indexes/{uid}/settings", json=definition)
            if wait:
                await _wait_task((settings_task or {}).get("taskUid"))
        _ready = True
        logger.info("Meilisearch 索引已就绪：%s / %s", tasks_index(), projects_index())


async def index_status() -> dict[str, Any]:
    stats: dict[str, Any] = {
        "enabled": settings.search_enabled,
        "tasks_index": tasks_index(),
        "projects_index": projects_index(),
        "ok": False,
    }
    try:
        task_stats = await _request("GET", f"/indexes/{tasks_index()}/stats")
        project_stats = await _request("GET", f"/indexes/{projects_index()}/stats")
        stats.update(
            ok=True,
            task_documents=int((task_stats or {}).get("numberOfDocuments") or 0),
            project_documents=int((project_stats or {}).get("numberOfDocuments") or 0),
        )
    except SearchUnavailable as exc:
        stats["error"] = str(exc)
    return stats


# ── 索引文档 ────────────────────────────────────────────────────────────────
def _scheduled_ts(value: date | None) -> int | None:
    if value is None:
        return None
    return int(datetime.combine(value, datetime.min.time(), tzinfo=UTC).timestamp())


def _task_document(task: Task, visible_user_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "id": str(task.id),
        "title": task.title,
        "description": task.description,
        "labels": list(task.labels or []),
        "app_user_id": str(task.app_user_id),
        "project_id": str(task.project_id) if task.project_id else None,
        "priority": task.priority,
        "completed": task.completed_at is not None,
        "skipped": task.skipped_at is not None,
        "is_recurring": task.series_id is not None,
        "deleted": task.deleted_at is not None,
        "assignee_user_id": str(task.assignee_user_id) if task.assignee_user_id else None,
        "scheduled_ts": _scheduled_ts(task.scheduled_on),
        "created_ts": int(task.created_at.timestamp()),
        "visible_user_ids": list(visible_user_ids),
    }


def _project_document(project: Project, visible_user_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "id": str(project.id),
        "name": project.name,
        "app_user_id": str(project.app_user_id),
        "created_ts": int(project.created_at.timestamp()),
        "visible_user_ids": list(visible_user_ids),
    }


async def _member_map(db: AsyncSession, project_ids: Iterable[UUID]) -> dict[UUID, set[str]]:
    ids = list({pid for pid in project_ids if pid is not None})
    if not ids:
        return {}
    rows = await db.execute(
        select(ProjectMember.project_id, ProjectMember.app_user_id).where(
            ProjectMember.project_id.in_(ids)
        )
    )
    mapping: dict[UUID, set[str]] = defaultdict(set)
    for project_id, user_id in rows.all():
        mapping[project_id].add(str(user_id))
    return mapping


def _visible(owner_id: UUID, project_id: UUID | None, members: dict[UUID, set[str]]) -> list[str]:
    visible = set(members.get(project_id, set())) if project_id else set()
    visible.add(str(owner_id))
    return sorted(visible)


async def _upsert(index: str, documents: list[dict[str, Any]]) -> None:
    if not documents:
        return
    result = await _request("POST", f"/indexes/{index}/documents", json=documents)
    await _wait_task((result or {}).get("taskUid"))


async def _delete_documents(index: str, ids: Sequence[str]) -> None:
    if not ids:
        return
    result = await _request("POST", f"/indexes/{index}/documents/delete-batch", json=list(ids))
    await _wait_task((result or {}).get("taskUid"))


async def _delete_document(index: str, document_id: str) -> None:
    result = await _request(
        "DELETE", f"/indexes/{index}/documents/{document_id}", allow_not_found=True
    )
    if isinstance(result, dict):
        await _wait_task(result.get("taskUid"))


async def sync_task(task_id: UUID) -> None:
    await ensure_indexes()
    async with SessionLocal() as db:
        task = await db.get(Task, task_id)
        if task is None or task.deleted_at is not None:
            await _delete_document(tasks_index(), str(task_id))
            return
        members = await _member_map(db, [task.project_id] if task.project_id else [])
        document = _task_document(task, _visible(task.app_user_id, task.project_id, members))
    await _upsert(tasks_index(), [document])


async def delete_task(task_id: UUID) -> None:
    await ensure_indexes()
    await _delete_document(tasks_index(), str(task_id))


async def sync_series(series_id: UUID) -> None:
    """重复任务的某次改动可能连带生成/删除其它 occurrence，按系列整体重算。"""
    await ensure_indexes()
    async with SessionLocal() as db:
        tasks = (await db.scalars(select(Task).where(Task.series_id == series_id))).all()
        if not tasks:
            return
        members = await _member_map(db, {task.project_id for task in tasks})
        live = [
            _task_document(task, _visible(task.app_user_id, task.project_id, members))
            for task in tasks
            if task.deleted_at is None
        ]
        removed = [str(task.id) for task in tasks if task.deleted_at is not None]
    await _upsert(tasks_index(), live)
    await _delete_documents(tasks_index(), removed)


async def sync_project(project_id: UUID) -> None:
    """项目改名 / 成员变化后刷新项目文档与项目内任务的可见成员。"""
    await ensure_indexes()
    async with SessionLocal() as db:
        project = await db.get(Project, project_id)
        if project is None or project.deleted_at is not None:
            await _delete_project_index(project_id)
            return
        members = await _member_map(db, [project_id])
        visible = _visible(project.app_user_id, project_id, members)
        tasks = (
            await db.scalars(
                select(Task).where(Task.project_id == project_id, Task.deleted_at.is_(None))
            )
        ).all()
        task_documents = [_task_document(task, visible) for task in tasks]
        project_document = _project_document(project, visible)
    await _upsert(tasks_index(), task_documents)
    await _upsert(projects_index(), [project_document])


async def _delete_project_index(project_id: UUID) -> None:
    async with SessionLocal() as db:
        task_ids = (await db.scalars(select(Task.id).where(Task.project_id == project_id))).all()
    await _delete_documents(tasks_index(), [str(item) for item in task_ids])
    await _delete_document(projects_index(), str(project_id))


async def delete_project(project_id: UUID) -> None:
    await ensure_indexes()
    await _delete_project_index(project_id)


async def reindex_all() -> dict[str, int]:
    """全量重建：先清空两个索引，再按批次回填。管理员触发。"""
    await ensure_indexes()
    for index in (tasks_index(), projects_index()):
        result = await _request("DELETE", f"/indexes/{index}/documents")
        await _wait_task((result or {}).get("taskUid"))

    task_count = 0
    project_count = 0
    async with SessionLocal() as db:
        projects = (await db.scalars(select(Project).where(Project.deleted_at.is_(None)))).all()
        members = await _member_map(db, [project.id for project in projects])
        project_documents = [
            _project_document(project, _visible(project.app_user_id, project.id, members))
            for project in projects
        ]
        for start in range(0, len(project_documents), BATCH_SIZE):
            await _upsert(projects_index(), project_documents[start : start + BATCH_SIZE])
            project_count += len(project_documents[start : start + BATCH_SIZE])

        result = await db.stream_scalars(
            select(Task).where(Task.deleted_at.is_(None)).execution_options(yield_per=BATCH_SIZE)
        )
        buffer: list[dict[str, Any]] = []
        async for task in result:
            buffer.append(
                _task_document(task, _visible(task.app_user_id, task.project_id, members))
            )
            if len(buffer) >= BATCH_SIZE:
                await _upsert(tasks_index(), buffer)
                task_count += len(buffer)
                buffer = []
        if buffer:
            await _upsert(tasks_index(), buffer)
            task_count += len(buffer)
    logger.info("搜索索引重建完成：%s 条任务 / %s 个项目", task_count, project_count)
    return {"tasks": task_count, "projects": project_count}


# ── 搜索 ────────────────────────────────────────────────────────────────────
async def _local_today(db: AsyncSession, user_id: UUID) -> date:
    timezone_name = await db.scalar(
        select(AppUserProfile.timezone).where(AppUserProfile.app_user_id == user_id)
    )
    try:
        zone = ZoneInfo(timezone_name or FALLBACK_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(FALLBACK_TIMEZONE)
    return datetime.now(UTC).astimezone(zone).date()


def _due_range(due: DuePreset, today: date) -> tuple[date | None, date | None]:
    if due == "today":
        return today, today
    if due == "week":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    return None, today - timedelta(days=1)


def _meili_filter(
    user_id: UUID,
    due: DuePreset | None,
    priority: int | None,
    assigned: bool,
    today: date,
) -> list[str]:
    parts = [
        f'visible_user_ids = "{user_id}"',
        "deleted = false",
        "skipped = false",
    ]
    if due is not None:
        start, end = _due_range(due, today)
        if due == "overdue":
            parts.append("is_recurring = false")
            parts.append(f"scheduled_ts < {_scheduled_ts(today)}")
            parts.append("completed = false")
        else:
            assert start is not None and end is not None
            # 重复主记录的 scheduled_on 是系列锚点；日期命中的 occurrence 由数据库补选。
            parts.append("is_recurring = false")
            parts.append(f"scheduled_ts >= {_scheduled_ts(start)}")
            parts.append(f"scheduled_ts <= {_scheduled_ts(end)}")
    if priority is not None:
        parts.append(f"priority = {priority}")
    if assigned:
        parts.append(f'assignee_user_id = "{user_id}"')
    return parts


async def _meili_ids(
    index: str, query: str, filters: list[str], limit: int, sort: list[str]
) -> list[UUID]:
    result = await _request(
        "POST",
        f"/indexes/{index}/search",
        json={
            "q": query,
            "limit": limit,
            "filter": filters,
            "attributesToRetrieve": ["id"],
            "sort": sort,
        },
    )
    ids: list[UUID] = []
    for hit in (result or {}).get("hits", []):
        try:
            ids.append(UUID(str(hit.get("id"))))
        except (ValueError, TypeError):
            continue
    return ids


def _task_summary(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "title": task.title,
        "project_id": task.project_id,
        "project_name": task.project.name if task.project else None,
        "project_color": task.project.color if task.project else None,
        "priority": task.priority,
        "done": task.completed_at is not None,
        "scheduled_on": task.scheduled_on,
        "assignee_id": task.assignee_user_id,
        "assignee_name": task.assignee.display_name if task.assignee else None,
    }


async def _task_summaries(
    db: AsyncSession, ids: Sequence[UUID], *, today: date
) -> list[dict[str, Any]]:
    if not ids:
        return []
    tasks = (
        await db.scalars(select(Task).where(Task.id.in_(ids), Task.deleted_at.is_(None)))
    ).all()
    states = await recurrence.load_recurrence_states(
        db, [task.id for task in tasks], start=today, end=today
    )
    by_id = {task.id: task for task in tasks}
    summaries = []
    for item in ids:
        task = by_id.get(item)
        if task is None:
            continue
        summary = _task_summary(task)
        rule = recurrence.rule_for_task(task)
        if rule is not None:
            summary["done"] = recurrence.state_status(states.get(task.id, {}), today) == "done"
            summary["scheduled_on"] = (
                recurrence.next_occurrence(rule, today, include_on=True) or task.scheduled_on
            )
        summaries.append(summary)
    return summaries


async def _project_summaries(db: AsyncSession, ids: Sequence[UUID]) -> list[dict[str, Any]]:
    if not ids:
        return []
    projects = (
        await db.scalars(select(Project).where(Project.id.in_(ids), Project.deleted_at.is_(None)))
    ).all()
    counts = await recurrence.project_completion_counts(db, list(ids))
    by_id = {project.id: project for project in projects}
    summaries = []
    for item in ids:
        project = by_id.get(item)
        if project is None:
            continue
        total, done = counts.get(item, (0, 0))
        summaries.append(
            {
                "id": project.id,
                "name": project.name,
                "icon": project.icon,
                "color": project.color,
                "task_count": int(total),
                "done_count": int(done),
            }
        )
    return summaries


def _accessible_condition(user_id: UUID):
    member_projects = select(ProjectMember.project_id).where(ProjectMember.app_user_id == user_id)
    return or_(Task.app_user_id == user_id, Task.project_id.in_(member_projects))


async def _database_tasks(
    db: AsyncSession,
    user_id: UUID,
    query: str,
    due: DuePreset | None,
    priority: int | None,
    assigned: bool,
    today: date,
    limit: int,
) -> list[dict[str, Any]]:
    conditions = [
        Task.deleted_at.is_(None),
        Task.skipped_at.is_(None),
        _accessible_condition(user_id),
    ]
    if query:
        pattern = f"%{query}%"
        conditions.append(
            or_(
                Task.title.ilike(pattern),
                Task.description.ilike(pattern),
                Task.project.has(Project.name.ilike(pattern)),
            )
        )
    if due is not None:
        start, end = _due_range(due, today)
        if due == "overdue":
            conditions.append(Task.series_id.is_(None))
            conditions.append(Task.scheduled_on < today)
            conditions.append(Task.completed_at.is_(None))
        else:
            assert start is not None and end is not None
            conditions.append(Task.series_id.is_(None))
            conditions.append(Task.scheduled_on >= start)
            conditions.append(Task.scheduled_on <= end)
    if priority is not None:
        conditions.append(Task.priority == priority)
    if assigned:
        conditions.append(Task.assignee_user_id == user_id)
    tasks = (
        await db.scalars(
            select(Task)
            .where(*conditions)
            .order_by(
                Task.completed_at.is_not(None),
                Task.scheduled_on.asc().nulls_last(),
                Task.created_at.desc(),
            )
            .limit(limit)
        )
    ).all()
    summaries = [_task_summary(task) for task in tasks]
    if due in {"today", "week"}:
        recurring = await _database_recurring_tasks(
            db, user_id, query, priority, assigned, today, due, limit
        )
        summaries = (recurring + summaries)[:limit]
    return summaries


async def _database_recurring_tasks(
    db: AsyncSession,
    user_id: UUID,
    query: str,
    priority: int | None,
    assigned: bool,
    today: date,
    due: DuePreset,
    limit: int,
) -> list[dict[str, Any]]:
    conditions = [
        Task.deleted_at.is_(None),
        Task.series_id.is_not(None),
        _accessible_condition(user_id),
    ]
    if query:
        pattern = f"%{query}%"
        conditions.append(
            or_(
                Task.title.ilike(pattern),
                Task.description.ilike(pattern),
                Task.project.has(Project.name.ilike(pattern)),
            )
        )
    if priority is not None:
        conditions.append(Task.priority == priority)
    if assigned:
        conditions.append(Task.assignee_user_id == user_id)
    tasks = (await db.scalars(select(Task).where(*conditions).limit(limit * 5))).all()
    states = await recurrence.load_recurrence_states(
        db,
        [task.id for task in tasks],
        start=today,
        end=today + timedelta(days=6 if due == "week" else 0),
    )
    summaries = []
    last_day = today + timedelta(days=6 if due == "week" else 0)
    for task in tasks:
        rule = recurrence.rule_for_task(task)
        if rule is None:
            continue
        task_states = states.get(task.id, {})
        day = today
        planned_on: date | None = None
        status: str | None = None
        while day <= last_day:
            if recurrence.is_occurrence(rule, day):
                planned_on = day
                status = recurrence.state_status(task_states, day)
                break
            day += timedelta(days=1)
        if planned_on is not None and status != "skipped":
            summary = _task_summary(task)
            summary["done"] = status == "done"
            summary["scheduled_on"] = planned_on
            summaries.append(summary)
            if len(summaries) >= limit:
                break
    return summaries


async def _database_projects(
    db: AsyncSession, user_id: UUID, query: str, limit: int
) -> list[dict[str, Any]]:
    member_projects = select(ProjectMember.project_id).where(ProjectMember.app_user_id == user_id)
    conditions = [
        Project.deleted_at.is_(None),
        or_(Project.app_user_id == user_id, Project.id.in_(member_projects)),
    ]
    if query:
        conditions.append(Project.name.ilike(f"%{query}%"))
    projects = (
        await db.scalars(
            select(Project).where(*conditions).order_by(Project.created_at.desc()).limit(limit)
        )
    ).all()
    return await _project_summaries(db, [project.id for project in projects])


async def search(
    db: AsyncSession,
    user_id: UUID,
    query: str,
    *,
    due: DuePreset | None = None,
    priority: int | None = None,
    assigned: bool = False,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], SearchSource]:
    """按访问权限搜索任务与项目；Meilisearch 不可用或冷索引时回退数据库。"""
    today = await _local_today(db, user_id)
    projects_only = query.startswith("#")
    text = query.lstrip("#").strip()

    if settings.search_enabled:
        try:
            await ensure_indexes()
            filter_parts = _meili_filter(user_id, due, priority, assigned, today)
            task_ids = (
                []
                if projects_only
                else await _meili_ids(
                    tasks_index(),
                    text,
                    filter_parts,
                    limit,
                    ["scheduled_ts:asc", "created_ts:desc"],
                )
            )
            project_ids = await _meili_ids(
                projects_index(),
                text,
                [f'visible_user_ids = "{user_id}"'],
                min(limit, 10),
                ["created_ts:desc"],
            )
            if task_ids or project_ids:
                recurring_ids: list[UUID] = []
                if not projects_only and due in {"today", "week"}:
                    recurring_ids = [
                        UUID(item["id"])
                        for item in await _database_recurring_tasks(
                            db, user_id, text, priority, assigned, today, due, limit
                        )
                    ]
                tasks = await _task_summaries(db, [*recurring_ids, *task_ids], today=today)
                projects = await _project_summaries(db, project_ids)
                return tasks[:limit], projects, "meilisearch"
        except SearchUnavailable as exc:
            logger.warning("Meilisearch 查询失败，降级数据库：%s", exc)

    tasks = (
        []
        if projects_only
        else await _database_tasks(db, user_id, text, due, priority, assigned, today, limit)
    )
    projects = await _database_projects(db, user_id, text, min(limit, 10))
    return tasks, projects, "database"
