"""站内通知的统一落库与推送。

通知先写数据库再推 WebSocket；调用方负责 commit，之后调用
[publish_notifications] 把新记录与未读数发给在线连接。
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification
from app.services.notification_hub import notification_hub
from app.services.push import enqueue_notification_push


async def emit_notification(
    db: AsyncSession,
    *,
    app_user_id: UUID,
    kind: str,
    title: str,
    body: str,
    dedupe_key: str,
    data: dict[str, Any] | None = None,
    scheduled_for: datetime | None = None,
    task_id: UUID | None = None,
) -> Notification | None:
    statement = (
        pg_insert(Notification)
        .values(
            app_user_id=app_user_id,
            kind=kind,
            title=title,
            body=body,
            dedupe_key=dedupe_key,
            data=data or {},
            scheduled_for=scheduled_for or datetime.now(UTC),
            task_id=task_id,
        )
        .on_conflict_do_nothing(
            index_elements=[Notification.app_user_id, Notification.dedupe_key]
        )
        .returning(Notification)
    )
    return (await db.execute(statement)).scalars().first()


async def publish_notifications(
    db: AsyncSession, items: list[Notification]
) -> None:
    if not items:
        return
    user_ids = {item.app_user_id for item in items}
    counts = dict(
        (
            await db.execute(
                select(Notification.app_user_id, func.count(Notification.id))
                .where(
                    Notification.app_user_id.in_(user_ids),
                    Notification.read_at.is_(None),
                )
                .group_by(Notification.app_user_id)
            )
        ).all()
    )
    for item in items:
        await notification_hub.publish(
            item.app_user_id,
            {
                "type": "notification",
                "notification": {
                    "id": str(item.id),
                    "kind": item.kind,
                    "title": item.title,
                    "body": item.body,
                    "task_id": str(item.task_id) if item.task_id else None,
                    "data": item.data or {},
                    "scheduled_for": item.scheduled_for.isoformat(),
                    "read_at": item.read_at.isoformat() if item.read_at else None,
                    "created_at": item.created_at.isoformat(),
                },
            },
        )
    for user_id in user_ids:
        await notification_hub.publish(
            user_id, {"type": "unread", "unread_count": int(counts.get(user_id, 0))}
        )
    for item in items:
        await enqueue_notification_push(item)
