"""把任务 / 项目的变更翻译成索引队列消息。

API 在事务提交后调用；消息里只带 id，worker 回库读取最新状态，避免把
过期的请求数据写进索引。
"""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from app.core.rabbit import publish_job


async def task_changed(task_id: UUID, *, series_ids: Iterable[UUID] = ()) -> None:
    await publish_job("task.sync", task_id=str(task_id))
    for series_id in {item for item in series_ids if item is not None}:
        await publish_job("series.sync", series_id=str(series_id))


async def project_changed(project_id: UUID) -> None:
    await publish_job("project.sync", project_id=str(project_id))


async def project_removed(project_id: UUID) -> None:
    await publish_job("project.delete", project_id=str(project_id))
