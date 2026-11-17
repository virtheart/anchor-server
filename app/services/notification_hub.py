import asyncio
from collections import defaultdict
from typing import Any
from uuid import UUID


class NotificationHub:
    """进程内 WebSocket 订阅表：user_id -> 若干连接队列。

    只负责把事件塞进各连接的队列，真正的发送由各 WebSocket 连接自己完成，
    所以发布方（调度器 / REST）永远不会被慢客户端阻塞。
    """

    def __init__(self, *, queue_size: int = 100) -> None:
        self._queue_size = queue_size
        self._queues: dict[UUID, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    def subscribe(self, user_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._queue_size)
        self._queues[user_id].add(queue)
        return queue

    def unsubscribe(self, user_id: UUID, queue: asyncio.Queue[dict[str, Any]]) -> None:
        queues = self._queues.get(user_id)
        if not queues:
            return
        queues.discard(queue)
        if not queues:
            self._queues.pop(user_id, None)

    async def publish(self, user_id: UUID, payload: dict[str, Any]) -> None:
        for queue in list(self._queues.get(user_id, ())):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)


notification_hub = NotificationHub()
