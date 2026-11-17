"""后台 worker：消费 RabbitMQ 索引任务，维护 Meilisearch。

独立进程运行（launchd `com.anchor.worker`）。API 只投递「任务变了」的
轻量消息，worker 回库读最新数据再写索引，保证索引最终与数据库一致。
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from typing import Any
from uuid import UUID

import aio_pika
from aio_pika.abc import AbstractIncomingMessage
from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.logging import configure_logging
from app.core.rabbit import declare_job_queues
from app.models.task import Project, Task
from app.services import push as push_service
from app.services import search as search_service

logger = logging.getLogger(__name__)

RECONNECT_SECONDS = 5.0
BOOTSTRAP_RETRY_SECONDS = 5.0


def _uuid(payload: dict[str, Any], key: str) -> UUID:
    try:
        return UUID(str(payload[key]))
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError(f"任务消息缺少有效的 {key}") from exc


async def handle_job(payload: dict[str, Any]) -> None:
    kind = payload.get("kind")
    if kind == "task.sync":
        await search_service.sync_task(_uuid(payload, "task_id"))
    elif kind == "task.delete":
        await search_service.delete_task(_uuid(payload, "task_id"))
    elif kind == "series.sync":
        await search_service.sync_series(_uuid(payload, "series_id"))
    elif kind == "project.sync":
        await search_service.sync_project(_uuid(payload, "project_id"))
    elif kind == "project.delete":
        await search_service.delete_project(_uuid(payload, "project_id"))
    elif kind == "search.reindex":
        await search_service.reindex_all()
    elif kind == "push.notification":
        await push_service.dispatch_notification(_uuid(payload, "notification_id"))
    else:
        raise ValueError(f"未知任务类型：{kind}")


async def _handle_message(message: AbstractIncomingMessage) -> None:
    async with message.process(requeue=False, reject_on_redelivered=True):
        payload = json.loads(message.body)
        if not isinstance(payload, dict):
            raise ValueError("任务消息必须是 JSON 对象")
        logger.info("处理索引任务：%s", payload.get("kind"))
        await handle_job(payload)


async def bootstrap_indexes() -> None:
    """索引为空而数据库有数据时自动全量补齐（首次部署 / 索引被清空）。"""
    while True:
        try:
            await search_service.ensure_indexes()
            status = await search_service.index_status()
            if not status.get("ok"):
                raise search_service.SearchUnavailable(str(status.get("error")))
            if status.get("task_documents", 0) == 0 or status.get("project_documents", 0) == 0:
                async with SessionLocal() as db:
                    has_data = bool(
                        await db.scalar(
                            select(
                                select(Task.id)
                                .where(Task.deleted_at.is_(None))
                                .limit(1)
                                .exists()
                            )
                        )
                        or await db.scalar(
                            select(
                                select(Project.id)
                                .where(Project.deleted_at.is_(None))
                                .limit(1)
                                .exists()
                            )
                        )
                    )
                if has_data:
                    logger.info("索引为空，开始全量重建")
                    await search_service.reindex_all()
            logger.info(
                "搜索索引就绪：任务 %s / 项目 %s",
                status.get("task_documents"),
                status.get("project_documents"),
            )
            return
        except Exception as exc:
            logger.warning("索引初始化失败，%s 秒后重试：%s", BOOTSTRAP_RETRY_SECONDS, exc)
            await asyncio.sleep(BOOTSTRAP_RETRY_SECONDS)


async def _consume_once(stop_event: asyncio.Event) -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=10)
    try:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=8)
        queue = await declare_job_queues(channel)
        await queue.consume(_handle_message)
        logger.info("worker 已连接 RabbitMQ，等待索引任务")
        await stop_event.wait()
    finally:
        if not connection.is_closed:
            await connection.close()


async def run_worker(stop_event: asyncio.Event) -> None:
    configure_logging()
    logger.info("Anchor worker 启动")
    await bootstrap_indexes()
    while not stop_event.is_set():
        try:
            await _consume_once(stop_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("队列连接断开，%s 秒后重连：%s", RECONNECT_SECONDS, exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=RECONNECT_SECONDS)
            except TimeoutError:
                continue
    await engine.dispose()
    logger.info("Anchor worker 已停止")


async def main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)
    await run_worker(stop_event)


if __name__ == "__main__":
    asyncio.run(main())
