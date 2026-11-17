import asyncio
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, bearer_token, get_current_app_auth, resolve_app_auth
from app.core.app_tokens import decode_access_token
from app.core.db import SessionLocal, get_session
from app.models.notification import Notification
from app.services.notification_hub import notification_hub
from app.services.reminders import broadcast_unread, unread_count

router = APIRouter(prefix="/app", tags=["app-notifications"])


class NotificationOut(BaseModel):
    id: UUID
    kind: str
    title: str
    body: str
    task_id: UUID | None
    scheduled_for: datetime
    data: dict[str, Any] = {}
    read_at: datetime | None
    created_at: datetime

    @classmethod
    def from_model(cls, item: Notification) -> "NotificationOut":
        return cls(
            id=item.id,
            kind=item.kind,
            title=item.title,
            body=item.body,
            task_id=item.task_id,
            scheduled_for=item.scheduled_for,
            data=item.data or {},
            read_at=item.read_at,
            created_at=item.created_at,
        )


class NotificationListOut(BaseModel):
    items: list[NotificationOut]
    unread_count: int


@router.get("/notifications", response_model=NotificationListOut)
async def list_notifications(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: datetime | None = None,
    unread_only: bool = False,
) -> NotificationListOut:
    conditions = [Notification.app_user_id == auth.user.id]
    if before is not None:
        conditions.append(Notification.created_at < before)
    if unread_only:
        conditions.append(Notification.read_at.is_(None))
    items = (
        await db.scalars(
            select(Notification)
            .where(*conditions)
            .order_by(Notification.created_at.desc())
            .limit(limit)
        )
    ).all()
    return NotificationListOut(
        items=[NotificationOut.from_model(item) for item in items],
        unread_count=await unread_count(db, auth.user.id),
    )


@router.post("/notifications/{notification_id}/read", response_model=NotificationOut)
async def mark_notification_read(
    notification_id: UUID,
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> NotificationOut:
    item = await db.scalar(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.app_user_id == auth.user.id,
        )
    )
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="通知不存在")
    if item.read_at is None:
        item.read_at = datetime.now(UTC)
        await db.commit()
        await broadcast_unread(db, auth.user.id)
    return NotificationOut.from_model(item)


@router.post("/notifications/read-all", status_code=status.HTTP_204_NO_CONTENT)
async def mark_all_notifications_read(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await db.execute(
        update(Notification)
        .where(
            Notification.app_user_id == auth.user.id,
            Notification.read_at.is_(None),
        )
        .values(read_at=datetime.now(UTC))
    )
    await db.commit()
    await broadcast_unread(db, auth.user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/notifications", status_code=status.HTTP_204_NO_CONTENT)
async def clear_notifications(
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await db.execute(delete(Notification).where(Notification.app_user_id == auth.user.id))
    await db.commit()
    await broadcast_unread(db, auth.user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.websocket("/notifications/ws")
async def notifications_ws(websocket: WebSocket) -> None:
    """带鉴权的实时通知通道。

    通知本身先落库，这里只推送「有新通知 / 未读数变化」；
    连接断开或 token 过期时客户端重新握手，然后通过 REST 补齐。
    """
    await websocket.accept()

    try:
        token = bearer_token(websocket.headers.get("authorization", ""))
        async with SessionLocal() as db:
            auth = await resolve_app_auth(db, token)
            user_id = auth.user.id
            count = await unread_count(db, user_id)
    except HTTPException as exc:
        await websocket.send_json({"type": "error", "detail": exc.detail})
        await websocket.close(code=4401)
        return

    expires_at = decode_access_token(token).expires_at
    queue = notification_hub.subscribe(user_id)
    await websocket.send_json({"type": "ready", "unread_count": count})

    async def sender() -> None:
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=10)
            except TimeoutError:
                if datetime.now(UTC) >= expires_at:
                    await websocket.send_json({"type": "error", "detail": "登录已过期"})
                    await websocket.close(code=4401)
                    return
                await websocket.send_json({"type": "ping"})
                continue
            await websocket.send_json(payload)

    sender_task = asyncio.create_task(sender())
    try:
        while True:
            message = await websocket.receive_text()
            if message.strip() in {"ping", '"ping"'}:
                await websocket.send_json({"type": "pong"})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        sender_task.cancel()
        await asyncio.gather(sender_task, return_exceptions=True)
        notification_hub.unsubscribe(user_id, queue)
