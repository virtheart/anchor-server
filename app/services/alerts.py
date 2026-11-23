import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.health import CRITICAL_CHECKS, dependency_checks
from app.core.config import settings
from app.core.db import SessionLocal
from app.core.rabbit import queue_status
from app.core.redis import redis
from app.models.moderation import ModerationReminder
from app.models.push import PushCampaign
from app.services.backups import list_backups

logger = logging.getLogger(__name__)

ACTIVE_KEY = "ops:alerts:active"
HISTORY_KEY = "ops:alerts:history"
HISTORY_LIMIT = 200
BACKUP_STALE_HOURS = 36
QUEUE_BACKLOG_WARNING = 500
LATENCY_WARNING_MS = 1500

_CRITICAL_LABELS = {
    "postgres": "PostgreSQL",
    "redis": "Redis",
    "meilisearch": "Meilisearch",
    "rabbitmq": "RabbitMQ",
    "s3": "对象存储",
}


def _alert(
    alert_id: str,
    severity: str,
    title: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "id": alert_id,
        "severity": severity,
        "title": title,
        "detail": detail,
    }


async def collect_alerts(db: AsyncSession) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []

    checks = await dependency_checks()
    for name in (*CRITICAL_CHECKS, "s3"):
        check = checks.get(name, {})
        if not check.get("ok", False):
            alerts.append(
                _alert(
                    f"dep.{name}",
                    "critical" if name in CRITICAL_CHECKS else "warning",
                    f"{_CRITICAL_LABELS.get(name, name)} 不可用",
                    str(check.get("error") or "健康检查失败")[:300],
                )
            )
        elif float(check.get("latency_ms") or 0) > LATENCY_WARNING_MS:
            alerts.append(
                _alert(
                    f"latency.{name}",
                    "warning",
                    f"{_CRITICAL_LABELS.get(name, name)} 响应变慢",
                    f"最近一次探测耗时 {check.get('latency_ms')} ms",
                )
            )

    queue = await queue_status()
    if not queue.get("ok", False):
        alerts.append(
            _alert(
                "queue.unavailable",
                "warning",
                "任务队列不可用",
                str(queue.get("error") or "无法连接 RabbitMQ")[:300],
            )
        )
    else:
        dead = int(queue.get("dead_letters") or 0)
        if dead > 0:
            alerts.append(
                _alert(
                    "queue.dead_letters",
                    "warning",
                    "存在死信消息",
                    f"{dead} 条任务进入死信队列，请检查 worker 日志",
                )
            )
        messages = int(queue.get("messages") or 0)
        if messages > QUEUE_BACKLOG_WARNING:
            alerts.append(
                _alert(
                    "queue.backlog",
                    "warning",
                    "任务队列积压",
                    f"{messages} 条消息等待消费（阈值 {QUEUE_BACKLOG_WARNING}）",
                )
            )
        if int(queue.get("consumers") or 0) == 0 and messages > 0:
            alerts.append(
                _alert(
                    "queue.no_consumer",
                    "warning",
                    "队列没有消费者",
                    "任务已积压但 worker 未连接",
                )
            )

    backups = await asyncio.to_thread(list_backups, 1)
    if not backups.get("available"):
        alerts.append(
            _alert(
                "backup.unavailable",
                "warning",
                "备份目录不可用",
                str(backups.get("directory") or ""),
            )
        )
    else:
        items = backups.get("items") or []
        if not items:
            alerts.append(
                _alert("backup.missing", "warning", "还没有数据库备份", "请执行一次手动备份")
            )
        else:
            latest = items[0]["created_at"]
            age = datetime.now(UTC) - latest
            if age > timedelta(hours=BACKUP_STALE_HOURS):
                alerts.append(
                    _alert(
                        "backup.stale",
                        "warning",
                        "数据库备份过期",
                        f"最近一次备份在 {age.total_seconds() / 3600:.1f} 小时前",
                    )
                )

    # 审核提醒无人可发：配置里没有任何启用的收件人，属于需要人工处理的配置问题。
    skipped_reminders = await db.scalar(
        select(func.count())
        .select_from(ModerationReminder)
        .where(
            ModerationReminder.status == "skipped",
            ModerationReminder.created_at >= datetime.now(UTC) - timedelta(hours=24),
        )
    )
    if skipped_reminders:
        alerts.append(
            _alert(
                "moderation.reminder.no_recipient",
                "warning",
                "审核超时提醒无人可发",
                f"近 24 小时有 {skipped_reminders} 条提醒找不到启用的收件人，"
                "请检查管理员角色与状态",
            )
        )

    since = datetime.now(UTC) - timedelta(hours=24)
    failed = (
        await db.execute(
            select(func.count())
            .select_from(PushCampaign)
            .where(
                PushCampaign.created_at >= since,
                PushCampaign.status == "failed",
            )
        )
    ).scalar_one()
    if failed > 0:
        reasons = (
            (
                await db.execute(
                    select(PushCampaign.error)
                    .where(
                        PushCampaign.created_at >= since,
                        PushCampaign.status == "failed",
                    )
                    .order_by(PushCampaign.created_at.desc())
                    .limit(5)
                )
            )
            .scalars()
            .all()
        )
        unique = list(
            dict.fromkeys(
                reason.strip() for reason in reasons if reason and reason.strip()
            )
        )[:3]
        detail = f"过去 24 小时有 {failed} 条推送未送达"
        if unique:
            detail += "：" + "；".join(unique)
        if any("未启用" in reason or "设备" in reason for reason in unique):
            detail += "。请检查「推送设置」与 App 设备注册情况"
        alerts.append(
            _alert("push.failed", "warning", "推送未送达", detail[:400])
        )

    return alerts


async def sync_alerts(db: AsyncSession) -> dict[str, Any]:
    """计算当前告警并与 Redis 中的活动集合对账，记录新告警与恢复历史。"""
    active = await collect_alerts(db)
    now = datetime.now(UTC).isoformat()
    try:
        raw = await redis.get(ACTIVE_KEY)
        previous: list[dict[str, Any]] = json.loads(raw) if raw else []
    except Exception:  # Redis 掉线不应影响后台页面
        previous = []

    previous_by_id = {item["id"]: item for item in previous}
    merged: list[dict[str, Any]] = []
    for alert in active:
        existing = previous_by_id.pop(alert["id"], None)
        entry = {**alert, "first_seen": (existing or {}).get("first_seen", now)}
        entry["last_seen"] = now
        merged.append(entry)

    for recovered in previous_by_id.values():
        try:
            await redis.lpush(
                HISTORY_KEY,
                json.dumps(
                    {
                        **recovered,
                        "resolved_at": now,
                    },
                    ensure_ascii=False,
                ),
            )
            await redis.ltrim(HISTORY_KEY, 0, HISTORY_LIMIT - 1)
        except Exception:
            logger.exception("写入告警历史失败")

    previous_ids = {item["id"] for item in previous}
    for entry in merged:
        if entry["id"] not in previous_ids:
            logger.warning(
                "运维告警 [%s] %s：%s", entry["severity"], entry["title"], entry["detail"]
            )

    try:
        await redis.set(ACTIVE_KEY, json.dumps(merged, ensure_ascii=False))
    except Exception:
        logger.exception("保存活动告警失败")
    return {"active": merged, "history": await _read_history()}


async def _read_history() -> list[dict[str, Any]]:
    try:
        rows = await redis.lrange(HISTORY_KEY, 0, 19)
    except Exception:
        return []
    history: list[dict[str, Any]] = []
    for row in rows:
        try:
            history.append(json.loads(row))
        except json.JSONDecodeError:
            continue
    return history


async def alert_snapshot() -> dict[str, Any]:
    try:
        raw = await redis.get(ACTIVE_KEY)
        active = json.loads(raw) if raw else []
    except Exception:
        active = []
    return {"active": active, "history": await _read_history()}


async def run_alert_scheduler(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            async with SessionLocal() as db:
                await sync_alerts(db)
        except Exception:
            logger.exception("运维告警巡检失败")
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=settings.alert_poll_seconds
            )
        except TimeoutError:
            continue
