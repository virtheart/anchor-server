"""人工审核超时提醒：扫描、投递与发信。

分层职责（不要混在一起）：

- **计时与去重在数据库**：扫描 `status=pending AND stage=manual` 且
  `manual_entered_at` 已越过阈值的单。判定一落定就退出扫描，天然取消提醒。
- **RabbitMQ 只投递「该发提醒了」这个轻量任务**：消息里只有 review_id + level，
  不存收件人快照、不做定时。worker 重启后数据库还在，下一轮扫描会补上。
- **收件人在消费时解析**：发信当下回库读启用的管理员，避免消息在队列里躺了
  半小时后还给已停用的账号发信；同时再校验一次单子还没判定。

发信失败不重投：SMTP 故障通常持续几分钟，立即重投只会把死信队列灌满。
失败落一条 failed 记录，运维告警能看到，人工补救即可。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rabbit import publish_job
from app.models.admin import AdminUser
from app.models.moderation import ContentReview, ModerationReminder
from app.services.email import EmailError, send_email
from app.services.moderation.settings import ModerationSettings
from app.services.settings import get_email_settings

logger = logging.getLogger(__name__)

LEVEL_REVIEWER = "reviewer"
LEVEL_ADMIN = "admin"
REVIEW_ROLES = ("superadmin", "admin", "moderator")


async def scan_due_reminders(db: AsyncSession, config: ModerationSettings) -> int:
    """扫出到点的人工单，为每位应通知的管理员投递一条发信 job。

    返回入队成功的 job 数。投递失败不标记记录，下一轮扫描会重试。
    """
    if not config.manual_reminder_enabled:
        return 0
    now = datetime.now(UTC)
    reviewer_cutoff = now - timedelta(minutes=config.manual_reminder_reviewer_minutes)
    admin_cutoff = now - timedelta(minutes=config.manual_reminder_escalation_minutes)

    # 只取还没进过人工的单；manual_entered_at 为空是老数据，迁移已回填。
    rows = (
        await db.execute(
            select(ContentReview)
            .where(
                ContentReview.status == "pending",
                ContentReview.stage == "manual",
                ContentReview.manual_entered_at.is_not(None),
            )
            .order_by(ContentReview.manual_entered_at.asc())
            .limit(200)
        )
    ).scalars()

    enqueued = 0
    for review in rows:
        entered = review.manual_entered_at
        if entered is None:
            continue
        waited = int((now - entered).total_seconds() // 60)
        for level, cutoff in (
            (LEVEL_REVIEWER, reviewer_cutoff),
            (LEVEL_ADMIN, admin_cutoff),
        ):
            if entered > cutoff:
                continue
            enqueued += await _enqueue_level(db, review, level, waited)
    return enqueued


async def _enqueue_level(
    db: AsyncSession,
    review: ContentReview,
    level: str,
    waited: int,
) -> int:
    """把一级提醒按收件人拆成 job，逐人幂等后再入队。

    先落占位记录再入队：若反过来，worker 可能比 commit 更快消费，同一级会被
    重复投递。占位用 failed + “待投递”，投递成功由消费端改成 sent。
    投递失败撤掉该收件人的占位，下一轮扫描重试，不影响已成功的其他人。
    """
    admins = await _recipients(db, level)
    if not admins:
        # 一个人都找不到：只记一次 skipped，让告警系统接手，也避免每 10 秒重扫。
        if not await already_reminded(db, review.id, level):
            await _record(
                db,
                review_id=review.id,
                level=level,
                admin_id=None,
                email=None,
                status="skipped",
                waited=waited,
                error="没有启用的收件人，无法发送审核提醒",
            )
            await db.commit()
            logger.warning("审核单 %s 的 %s 级提醒无人可发", review.id, level)
        return 0

    existing = await _reminded_admin_ids(db, review.id, level)
    pending = [admin for admin in admins if admin.id not in existing]
    if not pending:
        return 0

    for admin in pending:
        await _record(
            db,
            review_id=review.id,
            level=level,
            admin_id=admin.id,
            email=admin.email,
            status="failed",
            waited=waited,
            error="待投递",
        )
    await db.flush()

    sent = 0
    for admin in pending:
        ok = publish_job(
            "moderation.reminder",
            review_id=str(review.id),
            level=level,
            admin_id=str(admin.id),
            waited_minutes=waited,
        )
        if ok:
            sent += 1
        else:
            # 投递失败：撤掉占位，下一轮扫描重试。
            await db.execute(
                delete(ModerationReminder).where(
                    ModerationReminder.review_id == review.id,
                    ModerationReminder.level == level,
                    ModerationReminder.recipient_admin_id == admin.id,
                )
            )
            logger.warning("审核提醒投递失败：%s -> %s", review.id, admin.email)
    await db.commit()
    return sent


async def already_reminded(db: AsyncSession, review_id: UUID, level: str) -> bool:
    """这一级是否已有记录（发出、失败或无人可发）。"""
    count = await db.scalar(
        select(func.count())
        .select_from(ModerationReminder)
        .where(
            ModerationReminder.review_id == review_id,
            ModerationReminder.level == level,
        )
    )
    return bool(count)


async def _reminded_admin_ids(
    db: AsyncSession, review_id: UUID, level: str
) -> set[UUID]:
    rows = (
        await db.execute(
            select(ModerationReminder.recipient_admin_id).where(
                ModerationReminder.review_id == review_id,
                ModerationReminder.level == level,
            )
        )
    ).scalars()
    return {row for row in rows if row is not None}


async def _recipients(db: AsyncSession, level: str) -> list[AdminUser]:
    if level == LEVEL_REVIEWER:
        statement = select(AdminUser).where(
            AdminUser.status == "active",
            AdminUser.role.in_(REVIEW_ROLES),
        )
    else:
        # 管理员优先；一个启用的都没有才退到超级管理员。
        statement = select(AdminUser).where(
            AdminUser.status == "active", AdminUser.role == "admin"
        )
        admins = list((await db.execute(statement.order_by(AdminUser.email))).scalars())
        if admins:
            return admins
        statement = select(AdminUser).where(
            AdminUser.status == "active", AdminUser.role == "superadmin"
        )
    return list((await db.execute(statement.order_by(AdminUser.email))).scalars())


async def _record(
    db: AsyncSession,
    *,
    review_id: UUID,
    level: str,
    admin_id: UUID | None,
    email: str | None,
    status: str,
    waited: int,
    error: str | None = None,
) -> None:
    db.add(
        ModerationReminder(
            review_id=review_id,
            level=level,
            recipient_admin_id=admin_id,
            recipient_email=email,
            status=status,
            waited_minutes=waited,
            error=error,
            sent_at=datetime.now(UTC) if status == "sent" else None,
        )
    )


async def deliver_reminder(db: AsyncSession, payload: dict) -> None:
    """worker 消费端：回库校验后发一封邮件，并更新去重记录为 sent。"""
    review_id = UUID(str(payload["review_id"]))
    level = str(payload["level"])
    admin_id = UUID(str(payload["admin_id"]))

    review = await db.get(ContentReview, review_id)
    if review is None or review.status != "pending" or review.stage != "manual":
        # 单子已判定：占位记录标记为 skipped，不再显示成「待投递」。
        await db.execute(
            delete(ModerationReminder).where(
                ModerationReminder.review_id == review_id,
                ModerationReminder.level == level,
                ModerationReminder.recipient_admin_id == admin_id,
                ModerationReminder.status == "failed",
                ModerationReminder.error == "待投递",
            )
        )
        await db.commit()
        logger.info("审核单 %s 已判定，跳过超时提醒", review_id)
        return

    record = (
        await db.execute(
            select(ModerationReminder).where(
                ModerationReminder.review_id == review_id,
                ModerationReminder.level == level,
                ModerationReminder.recipient_admin_id == admin_id,
            )
        )
    ).scalar_one_or_none()
    if record is None:
        logger.info("审核提醒记录已不存在，跳过：%s / %s", review_id, level)
        return

    admin = await db.get(AdminUser, admin_id)
    if admin is None or admin.status != "active":
        record.status = "skipped"
        record.error = "收件管理员已停用或不存在"
        await db.commit()
        return

    waited = int(payload.get("waited_minutes") or record.waited_minutes or 0)
    subject, text_body = _compose(review, level, waited, admin)
    try:
        config = await get_email_settings(db)
        await send_email(config, to=[admin.email], subject=subject, text_body=text_body)
    except EmailError as exc:
        record.status = "failed"
        record.error = str(exc)[:300]
        await db.commit()
        logger.warning("审核提醒邮件发送失败：%s -> %s：%s", review_id, admin.email, exc)
        return

    record.status = "sent"
    record.error = None
    record.sent_at = datetime.now(UTC)
    await db.commit()
    logger.info("审核提醒邮件已发送：%s -> %s", review_id, admin.email)


def _compose(review: ContentReview, level: str, waited: int, admin: AdminUser) -> tuple[str, str]:
    target = "昵称" if review.target == "display_name" else "头像"
    who = "审核员" if level == LEVEL_REVIEWER else "管理员"
    subject = f"【HostBox】{target}审核待处理 {waited} 分钟"
    link = f"{settings.public_base_url.rstrip('/')}/virtheart/moderation"
    lines = [
        admin.display_name or admin.email,
        "",
        f"有一条{target}审核单已进入人工队列 {waited} 分钟，尚未处理。",
        f"这是一封发给{who}的提醒。",
        f"用户 ID：{review.app_user_id}",
        f"提交时间：{review.created_at.isoformat()}",
        "",
        f"请尽快前往后台处理：{link}",
        "",
        "这是一封自动提醒邮件。审核完成后本提醒自动失效。",
    ]
    return subject, "\n".join(lines)
