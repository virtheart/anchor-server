"""推送编排：站内通知落库后，把同一条消息通过个推送到用户设备。

WebSocket 只覆盖 App 在前台/后台存活的情况；个推负责进程被杀或离线时的
系统通知栏。开关、凭证与厂商渠道都在后台「推送设置」里配置。
"""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.rabbit import publish_job
from app.models.notification import Notification
from app.models.push import AppDeviceToken
from app.models.app_user import AppUser
from app.services import getui
from app.services.getui_settings import get_getui_settings

logger = logging.getLogger(__name__)


async def enqueue_notification_push(notification: Notification) -> None:
    """站内通知提交后投递一个轻量任务，由 worker 读取设备并下发。"""
    if notification.kind == "announcement":
        return
    delivered = await publish_job("push.notification", notification_id=str(notification.id))
    if not delivered:
        logger.warning("推送入队失败，通知 %s 将只保留站内记录", notification.id)


async def dispatch_notification(notification_id: UUID) -> getui.GetuiSendResult | None:
    async with SessionLocal() as db:
        notification = await db.get(Notification, notification_id)
        if notification is None or notification.read_at is not None:
            return None
        user = await db.get(AppUser, notification.app_user_id)
        if user is None or user.status != "active":
            return None
        settings = await get_getui_settings(db)
        if not settings.configured:
            return None
        cids = list(
            (
                await db.scalars(
                    select(AppDeviceToken.client_id).where(
                        AppDeviceToken.app_user_id == notification.app_user_id,
                        AppDeviceToken.push_enabled.is_(True),
                        AppDeviceToken.provider == "getui",
                    )
                )
            ).all()
        )
        if not cids:
            return None
        try:
            result = await getui.send_notification(
                settings,
                cids=cids,
                title=notification.title,
                body=notification.body,
                data={
                    "type": "notification",
                    "notification_id": str(notification.id),
                    "kind": notification.kind,
                    "task_id": str(notification.task_id) if notification.task_id else None,
                    "payload": notification.data or {},
                },
                ttl_seconds=24 * 3600,
            )
        except getui.GetuiError as exc:
            logger.warning("个推下发失败（通知 %s）：%s", notification.id, exc)
            return None
        logger.info(
            "个推下发通知 %s：受理 %s / 失败 %s",
            notification.id,
            result.accepted,
            result.failed,
        )
        return result
