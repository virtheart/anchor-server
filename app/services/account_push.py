"""账号状态实时下发。

会员开通、账号被停用这类变化都发生在后台，App 自己不会知道；用户如果一直
开着 App，只能等下一次冷启动或手动刷新才看到。这里在业务提交后把最新的
账号状态沿已有的通知 WebSocket 推下去，客户端收到 `type=account` 直接覆盖
本地缓存。

载荷刻意复用 `/api/app/auth/me` 里的 `user` 结构和 `/api/app/membership`
的字段子集，三端（iOS / Android / 桌面）用同一套解析，不用为推送单独建模型。
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_schemas import AppUserOut
from app.models.app_user import AppUser
from app.services import membership as membership_service
from app.services.notification_hub import notification_hub

logger = logging.getLogger(__name__)


async def build_account_payload(
    db: AsyncSession, user: AppUser, *, reason: str
) -> dict[str, Any]:
    state = await membership_service.membership_state(db, user.id)
    return {
        "type": "account",
        "reason": reason,
        "user": AppUserOut.model_validate(user).model_dump(mode="json"),
        "membership": {
            "plan": state.plan,
            "plan_name": state.plan_name,
            "active": state.active,
            "expires_at": state.expires_at.isoformat() if state.expires_at else None,
            "assistant_daily_limit": state.daily_limit,
            "pro_daily_limit": state.pro_daily_limit,
        },
    }


async def push_account(db: AsyncSession, user_id: UUID, *, reason: str) -> None:
    """把账号最新状态推给该用户的在线连接。

    必须在业务 commit 之后再调，否则并发连接读到的是旧快照。推送失败只记
    日志：客户端下次冷启动会重新拉 `/me`，不能因为推送把业务请求带崩。
    """
    try:
        user = await db.get(AppUser, user_id)
        if user is None:
            return
        payload = await build_account_payload(db, user, reason=reason)
    except Exception:  # noqa: BLE001 - 推送属于旁路，任何异常都不该影响主流程
        logger.exception("组装账号推送失败：%s", user_id)
        return
    await notification_hub.publish(user_id, payload)
