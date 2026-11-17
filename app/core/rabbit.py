"""RabbitMQ 队列：任务索引等后台工作的生产者。

API 只负责把「哪个任务变了」丢进队列，worker 再回库读最新数据写索引。
发布失败不影响主流程：搜索侧有数据库降级，管理员也可以触发全量重建。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractRobustConnection

from app.core.config import settings

logger = logging.getLogger(__name__)

JOB_QUEUE = "anchor.jobs"
DEAD_QUEUE = "anchor.jobs.dead"
PUBLISH_RETRY_SECONDS = 30.0

_connection: AbstractRobustConnection | None = None
_channel: AbstractChannel | None = None
_lock = asyncio.Lock()
_retry_after = 0.0


async def ping_rabbitmq() -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=3)
    await connection.close()


async def declare_job_queues(channel: AbstractChannel) -> Any:
    await channel.declare_queue(DEAD_QUEUE, durable=True)
    return await channel.declare_queue(
        JOB_QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": DEAD_QUEUE,
        },
    )


async def _get_channel() -> AbstractChannel:
    global _connection, _channel, _retry_after
    if time.monotonic() < _retry_after:
        raise ConnectionError("RabbitMQ 暂不可用")
    async with _lock:
        if _channel is not None and not _channel.is_closed:
            return _channel
        try:
            _connection = await aio_pika.connect_robust(
                settings.rabbitmq_url, timeout=3
            )
            _channel = await _connection.channel()
            await declare_job_queues(_channel)
        except Exception:
            _connection = None
            _channel = None
            _retry_after = time.monotonic() + PUBLISH_RETRY_SECONDS
            raise
    return _channel


async def publish_job(kind: str, **payload: Any) -> bool:
    """投递一条持久化任务；失败只记日志，不影响请求本身。"""
    body = {
        "kind": kind,
        **payload,
        "enqueued_at": datetime.now(UTC).isoformat(),
    }
    try:
        channel = await _get_channel()
        await channel.default_exchange.publish(
            aio_pika.Message(
                body=json.dumps(body, ensure_ascii=False).encode(),
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                timestamp=datetime.now(UTC),
            ),
            routing_key=JOB_QUEUE,
        )
        return True
    except Exception as exc:
        logger.warning("RabbitMQ 投递失败（%s）：%s", kind, exc)
        return False


async def queue_status() -> dict[str, Any]:
    try:
        channel = await _get_channel()
        queue = await channel.declare_queue(JOB_QUEUE, passive=True)
        dead = await channel.declare_queue(DEAD_QUEUE, passive=True)
        return {
            "ok": True,
            "queue": JOB_QUEUE,
            "messages": queue.declaration_result.message_count,
            "consumers": queue.declaration_result.consumer_count,
            "dead_letters": dead.declaration_result.message_count,
        }
    except Exception as exc:
        return {
            "ok": False,
            "queue": JOB_QUEUE,
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        }
