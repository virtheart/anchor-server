"""个推 REST v2 客户端：创建消息任务并按 CID 分批下发通知。

token 缓存在 Redis（个推默认 24 小时有效），过期或服务端返回 10001 时
自动重新鉴权并重试一次。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import httpx
from redis.exceptions import RedisError

from app.core.redis import redis
from app.services.getui_settings import GetuiSettings

logger = logging.getLogger(__name__)

GETUI_BASE_URL = "https://restapi.getui.com/v2"
TOKEN_CACHE_PREFIX = "getui:token:"
CID_BATCH_SIZE = 200
TOKEN_INVALID_CODE = 10001
SUCCESS_STATUSES = {"successed_online", "successed_offline"}
COLLABORATION_KINDS = {
    "task_assigned",
    "comment_added",
    "project_invitation",
    "member_removed",
    "invitation_accepted",
    "invitation_declined",
}


class GetuiError(RuntimeError):
    pass


@dataclass(slots=True)
class GetuiSendResult:
    code: int
    message: str
    accepted: int = 0
    failed: int = 0
    detail: dict[str, Any] = field(default_factory=dict)


def _sign(app_key: str, timestamp: str, master_secret: str) -> str:
    return hashlib.sha256(
        f"{app_key}{timestamp}{master_secret}".encode()
    ).hexdigest()


async def _request(
    settings: GetuiSettings,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"{GETUI_BASE_URL}/{settings.app_id}{path}"
    headers = {"Content-Type": "application/json;charset=utf-8"}
    if token:
        headers["token"] = token
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0), trust_env=False) as client:
            response = await client.request(method, url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise GetuiError(f"个推接口不可用：{exc}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise GetuiError(f"个推返回非 JSON（HTTP {response.status_code}）") from exc
    if not isinstance(payload, dict):
        raise GetuiError("个推返回格式异常")
    return payload


async def _fetch_token(settings: GetuiSettings) -> str:
    timestamp = str(int(time.time() * 1000))
    payload = await _request(
        settings,
        "POST",
        "/auth",
        body={
            "sign": _sign(settings.app_key, timestamp, settings.master_secret or ""),
            "timestamp": timestamp,
            "appkey": settings.app_key,
        },
    )
    if payload.get("code") != 0:
        raise GetuiError(f"个推鉴权失败：{payload.get('msg') or payload.get('code')}")
    data = payload.get("data")
    token = data.get("token") if isinstance(data, dict) else None
    expire_time = data.get("expire_time") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise GetuiError("个推鉴权未返回 token")

    ttl = 23 * 3600
    if isinstance(expire_time, int):
        ttl = max(int(expire_time / 1000) - int(time.time()) - 300, 60)
    try:
        await redis.set(f"{TOKEN_CACHE_PREFIX}{settings.app_id}", token, ex=ttl)
    except RedisError:
        logger.warning("个推 token 写入 Redis 失败，本次直接使用")
    return token


async def get_token(settings: GetuiSettings, *, refresh: bool = False) -> str:
    key = f"{TOKEN_CACHE_PREFIX}{settings.app_id}"
    if not refresh:
        try:
            cached = await redis.get(key)
        except RedisError:
            cached = None
        if isinstance(cached, str) and cached:
            return cached
    return await _fetch_token(settings)


def build_push_payload(
    *,
    title: str,
    body: str,
    data: dict[str, Any],
    xiaomi_channel_id: str | None = None,
    oppo_channel_id: str | None = None,
    oppo_category: str | None = None,
    oppo_notify_level: int | None = None,
    vivo_category: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (push_message, push_channel)。

    Getui 在线通道用 payload 点击类型，客户端可拿到结构化数据；
    Android 厂商离线通道只支持 startapp，点击直接拉起 App。
    """
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    push_message = {
        "notification": {
            "title": title,
            "body": body,
            "click_type": "payload",
            "payload": serialized,
        }
    }
    vendor_notification: dict[str, Any] = {
        "title": title,
        "body": body,
        "click_type": "startapp",
    }
    options: dict[str, Any] = {}
    if xiaomi_channel_id:
        options["XM"] = {"/extra.channel_id": xiaomi_channel_id}
    oppo_options: dict[str, Any] = {}
    if oppo_channel_id:
        oppo_options["/channel_id"] = oppo_channel_id
    if oppo_category:
        oppo_options["/category"] = oppo_category
        if oppo_notify_level is not None:
            oppo_options["/notify_level"] = oppo_notify_level
    if oppo_options:
        options["OP"] = oppo_options
    if vivo_category:
        options["VV"] = {"/category": vivo_category}
    android: dict[str, Any] = {"ups": {"notification": vendor_notification}}
    if options:
        android["ups"]["options"] = options
    push_channel: dict[str, Any] = {
        "android": android,
        "ios": {
            "type": "notify",
            "payload": serialized,
            "aps": {
                "alert": {"title": title, "body": body},
                "sound": "default",
                "content-available": 0,
            },
            "auto_badge": "+1",
        },
    }
    return push_message, push_channel


def _parse_cid_result(
    payload: dict[str, Any],
    *,
    task_id: str,
    cids: list[str],
) -> tuple[int, int, dict[str, Any]]:
    data = payload.get("data")
    task_data = data.get(task_id) if isinstance(data, dict) else None
    if not isinstance(task_data, dict):
        return 0, len(cids), {"code": payload.get("code"), "msg": payload.get("msg")}
    statuses = {cid: task_data.get(cid) for cid in cids}
    accepted = sum(
        isinstance(status, str) and status in SUCCESS_STATUSES
        for status in statuses.values()
    )
    return accepted, len(cids) - accepted, statuses


async def send_notification(
    settings: GetuiSettings,
    *,
    cids: list[str],
    title: str,
    body: str,
    data: dict[str, Any],
    ttl_seconds: int = 24 * 3600,
) -> GetuiSendResult:
    if not settings.configured:
        raise GetuiError("个推未配置完整")
    unique_cids = list(dict.fromkeys(cid for cid in cids if cid))
    if not unique_cids:
        return GetuiSendResult(code=0, message="没有可推送的 CID")

    notification_kind = str(data.get("kind") or data.get("type") or "")
    collaboration = notification_kind in COLLABORATION_KINDS
    xiaomi_channel_id = settings.xiaomi_channel_id
    if collaboration and settings.xiaomi_collaboration_channel_id:
        xiaomi_channel_id = settings.xiaomi_collaboration_channel_id
    push_message, push_channel = build_push_payload(
        title=title,
        body=body,
        data=data,
        xiaomi_channel_id=xiaomi_channel_id,
        oppo_channel_id=settings.oppo_channel_id,
        oppo_category=settings.oppo_category,
        oppo_notify_level=settings.oppo_notify_level,
        vivo_category=settings.vivo_category,
    )
    message_body = {
        "settings": {"ttl": ttl_seconds * 1000},
        "push_message": push_message,
        "push_channel": push_channel,
    }

    accepted_total = 0
    failed_total = 0
    messages: list[str] = []
    detail: dict[str, Any] = {}
    failed_statuses: Counter[str] = Counter()

    token = await get_token(settings)
    task_result = await _request(
        settings,
        "POST",
        "/push/list/message",
        token=token,
        body=message_body,
    )
    if task_result.get("code") == TOKEN_INVALID_CODE:
        token = await get_token(settings, refresh=True)
        task_result = await _request(
            settings,
            "POST",
            "/push/list/message",
            token=token,
            body=message_body,
        )
    task_data = task_result.get("data")
    task_id = task_data.get("taskid") if isinstance(task_data, dict) else None
    if task_result.get("code") != 0 or not isinstance(task_id, str) or not task_id:
        message = str(task_result.get("msg") or f"code={task_result.get('code')}")
        if task_result.get("code") == 0:
            message = "个推创建消息任务未返回 taskid"
        return GetuiSendResult(
            code=-1,
            message=message,
            failed=len(unique_cids),
            detail={"create_message": task_result},
        )

    async def _send_chunk(target_cids: list[str], active_token: str) -> dict[str, Any]:
        return await _request(
            settings,
            "POST",
            "/push/list/cid",
            token=active_token,
            body={
                "audience": {"cid": target_cids},
                "taskid": task_id,
                "is_async": False,
            },
        )

    detail["task_id"] = task_id
    for chunk_index, index in enumerate(range(0, len(unique_cids), CID_BATCH_SIZE), start=1):
        chunk = unique_cids[index : index + CID_BATCH_SIZE]
        result = await _send_chunk(chunk, token)
        if result.get("code") == TOKEN_INVALID_CODE:
            token = await get_token(settings, refresh=True)
            result = await _send_chunk(chunk, token)
        code = result.get("code")
        if code == 0:
            accepted, failed, statuses = _parse_cid_result(
                result,
                task_id=task_id,
                cids=chunk,
            )
            accepted_total += accepted
            failed_total += failed
            failed_statuses.update(
                str(status or "unknown")
                for status in statuses.values()
                if not isinstance(status, str) or status not in SUCCESS_STATUSES
            )
            detail[f"chunk_{chunk_index}"] = statuses
        else:
            failed_total += len(chunk)
            message = str(result.get("msg") or f"code={code}")
            messages.append(message)
            detail[f"chunk_{chunk_index}"] = {"code": code, "msg": message}

    if failed_statuses:
        messages.append(
            "、".join(f"{status}: {count}" for status, count in failed_statuses.items())
        )
    return GetuiSendResult(
        code=0 if failed_total == 0 else -1,
        message="; ".join(dict.fromkeys(messages)) or "ok",
        accepted=accepted_total,
        failed=failed_total,
        detail=detail,
    )


async def notify_configured(settings: GetuiSettings) -> bool:
    if not settings.configured:
        return False
    try:
        await get_token(settings)
    except GetuiError as exc:
        logger.warning("个推鉴权检查失败：%s", exc)
        return False
    return True
