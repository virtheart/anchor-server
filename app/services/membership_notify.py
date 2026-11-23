"""会员相关通知：站内消息 + 短信 + 邮件。

开通发生在后台人工发放或用户兑换成功之后，用户不一定开着 App，所以除了
实时推送和站内通知，还要落到绑定手机号 / 邮箱这两个离线渠道。外部渠道
失败只记日志：会员已经生效，不能因为短信余额不足或 SMTP 抖动让业务回滚。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal
from app.models.app_user import AppUser
from app.models.membership import AppUserMembership
from app.services.email import (
    EmailError,
    send_membership_activated_email,
    send_membership_expiring_email,
)
from app.services.membership import PLAN_PRO
from app.services.notifications import emit_notification, publish_notifications
from app.services.settings import get_email_settings
from app.services.sms import (
    SmsError,
    send_membership_activated_sms,
    send_membership_expiring_sms,
)
from app.services.sms_settings import get_sms_settings

logger = logging.getLogger(__name__)

PLAN_LABEL = "Pro"
EXPIRY_REMINDER_DAYS = 3
EXPIRY_SWEEP_SECONDS = 60 * 60
EXPIRY_FIRST_DELAY_SECONDS = 45


def _end_text(expires_at: datetime) -> str:
    return expires_at.astimezone(UTC).strftime("%Y-%m-%d")


async def notify_membership_activated(
    db: AsyncSession,
    *,
    user_id: UUID,
    duration_days: int,
    expires_at: datetime,
    lifetime: bool = False,
) -> None:
    """会员开通后的三路通知。调用方已提交过发放结果。"""
    user = await db.get(AppUser, user_id)
    if user is None:
        return
    end_text = "永久" if lifetime else _end_text(expires_at)
    body = (
        f"你的 {PLAN_LABEL} 永久会员已生效，永久有效。"
        if lifetime
        else f"你的 {PLAN_LABEL} 会员已生效，本次 {duration_days} 天，有效期至 {end_text}。"
    )
    notification = await emit_notification(
        db,
        app_user_id=user_id,
        kind="membership",
        title=f"{PLAN_LABEL} 会员已开通",
        body=body,
        dedupe_key=f"membership:{uuid4().hex}",
        data={
            "plan": PLAN_PRO,
            "lifetime": lifetime,
            "duration_days": duration_days,
            "expires_at": expires_at.isoformat(),
        },
    )
    if notification is not None:
        await db.commit()
        await publish_notifications(db, [notification])

    await _deliver_sms(
        db,
        user=user,
        template="membership_activated",
        log_label="会员开通短信",
        plan_name=PLAN_LABEL,
        end_time=end_text,
    )
    await _deliver_email(
        db,
        user=user,
        log_label="会员开通邮件",
        plan_name=PLAN_LABEL,
        expires_at=expires_at,
        duration_days=duration_days,
        lifetime=lifetime,
    )


async def notify_membership_expiring(
    db: AsyncSession,
    *,
    user: AppUser,
    expires_at: datetime,
    days_left: int,
) -> bool:
    """到期提醒，返回是否首次发送（去重键按到期日）。"""
    end_text = _end_text(expires_at)
    notification = await emit_notification(
        db,
        app_user_id=user.id,
        kind="membership",
        title=f"{PLAN_LABEL} 会员即将到期",
        body=f"你的 {PLAN_LABEL} 会员将于 {end_text} 到期，剩余 {days_left} 天。",
        dedupe_key=f"membership_expiring:{expires_at.date().isoformat()}",
        data={
            "plan": PLAN_PRO,
            "expires_at": expires_at.isoformat(),
            "days_left": days_left,
        },
    )
    if notification is None:
        return False
    await db.commit()
    await publish_notifications(db, [notification])

    await _deliver_sms(
        db,
        user=user,
        template="membership_expiring",
        log_label="会员到期短信",
        plan_name=PLAN_LABEL,
        end_time=end_text,
        days_left=days_left,
    )
    await _deliver_email(
        db,
        user=user,
        log_label="会员到期邮件",
        plan_name=PLAN_LABEL,
        expires_at=expires_at,
        days_left=days_left,
    )
    return True


async def _deliver_sms(
    db: AsyncSession,
    *,
    user: AppUser,
    template: str,
    log_label: str,
    plan_name: str,
    end_time: str,
    days_left: int | None = None,
) -> None:
    if not user.phone:
        return
    try:
        config = await get_sms_settings(db)
        if template == "membership_expiring" and days_left is not None:
            await send_membership_expiring_sms(
                config,
                phone=user.phone,
                plan_name=plan_name,
                end_time=end_time,
                days_left=days_left,
            )
        else:
            await send_membership_activated_sms(
                config, phone=user.phone, plan_name=plan_name, end_time=end_time
            )
    except SmsError as exc:
        logger.warning("%s发送失败 user=%s：%s", log_label, user.id, exc)
    except Exception:  # noqa: BLE001 - 旁路通知，任何异常都不影响主流程
        logger.exception("%s发送异常 user=%s", log_label, user.id)


async def _deliver_email(
    db: AsyncSession,
    *,
    user: AppUser,
    log_label: str,
    plan_name: str,
    expires_at: datetime,
    duration_days: int | None = None,
    days_left: int | None = None,
    lifetime: bool = False,
) -> None:
    if not user.email:
        return
    try:
        config = await get_email_settings(db)
        if days_left is not None:
            await send_membership_expiring_email(
                db,
                config,
                to=user.email,
                plan_name=plan_name,
                expires_at=expires_at,
                days_left=days_left,
            )
        else:
            await send_membership_activated_email(
                db,
                config,
                to=user.email,
                plan_name=plan_name,
                expires_at=expires_at,
                duration_days=duration_days or 0,
                lifetime=lifetime,
            )
        await db.commit()
    except EmailError as exc:
        logger.warning("%s发送失败 user=%s：%s", log_label, user.id, exc)
        await db.rollback()
    except Exception:  # noqa: BLE001 - 旁路通知，任何异常都不影响主流程
        logger.exception("%s发送异常 user=%s", log_label, user.id)
        await db.rollback()


async def sweep_expiring_memberships(now: datetime | None = None) -> int:
    """给 3 天内到期、且还没提醒过的会员补一条到期提醒。"""
    moment = now or datetime.now(UTC)
    deadline = moment + timedelta(days=EXPIRY_REMINDER_DAYS)
    sent = 0
    async with SessionLocal() as db:
        rows = await db.execute(
            select(AppUserMembership, AppUser)
            .join(AppUser, AppUser.id == AppUserMembership.app_user_id)
            .where(
                AppUserMembership.expires_at > moment,
                AppUserMembership.expires_at <= deadline,
                AppUser.status == "active",
            )
        )
        for membership, user in rows.all():
            days_left = max(
                (membership.expires_at.date() - moment.date()).days, 1
            )
            try:
                if await notify_membership_expiring(
                    db,
                    user=user,
                    expires_at=membership.expires_at,
                    days_left=days_left,
                ):
                    sent += 1
            except Exception:  # noqa: BLE001 - 单个用户失败不能拖垮整轮
                logger.exception("会员到期提醒失败 user=%s", user.id)
                await db.rollback()
    return sent


async def run_membership_expiry_scheduler(stop_event: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=EXPIRY_FIRST_DELAY_SECONDS)
        return
    except TimeoutError:
        pass
    while not stop_event.is_set():
        try:
            count = await sweep_expiring_memberships()
            if count:
                logger.info("会员到期提醒已发送 %s 条", count)
        except Exception:  # noqa: BLE001 - 定时任务不能因为一次失败退出
            logger.exception("会员到期巡检失败")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=EXPIRY_SWEEP_SECONDS)
        except TimeoutError:
            continue
