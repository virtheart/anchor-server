from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from uuid import UUID

import aiosmtplib
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.email import EmailOutbox
from app.services.settings import EmailSettings


class EmailError(Exception):
    pass


class EmailNotConfigured(EmailError):
    pass


class EmailSendError(EmailError):
    pass


def _build_message(
    config: EmailSettings,
    *,
    to: list[str],
    subject: str,
    text_body: str,
    html_body: str | None,
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = formataddr((config.from_name, config.from_address))
    message["To"] = ", ".join(to)
    message["Subject"] = subject
    if config.reply_to:
        message["Reply-To"] = config.reply_to
    message.set_content(text_body)
    if html_body:
        message.add_alternative(html_body, subtype="html")
    return message


async def send_email(
    config: EmailSettings,
    *,
    to: list[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> None:
    if not config.enabled:
        raise EmailNotConfigured("邮件服务未启用")
    if not config.host or not config.from_address:
        raise EmailNotConfigured("SMTP 地址或发件人地址未配置")
    if config.username and not config.password:
        raise EmailNotConfigured("SMTP 密码未配置")

    message = _build_message(
        config,
        to=to,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
    )
    try:
        await aiosmtplib.send(
            message,
            hostname=config.host,
            port=config.port,
            username=config.username or None,
            password=config.password or None,
            use_tls=config.security == "ssl",
            start_tls=config.security == "starttls",
            timeout=config.timeout_seconds,
        )
    except (aiosmtplib.SMTPException, OSError, TimeoutError) as exc:
        raise EmailSendError(f"SMTP 发送失败：{type(exc).__name__}: {exc}") from exc


async def send_test_email(
    session: AsyncSession,
    config: EmailSettings,
    *,
    to: str,
    created_by: UUID | None,
) -> EmailOutbox:
    now = datetime.now(UTC)
    subject = f"Anchor 后台邮件测试 {now:%Y-%m-%d %H:%M} UTC"
    text_body = (
        "这是一封来自 Anchor 管理后台的测试邮件。\n\n"
        "如果你收到这封邮件，说明后台 SMTP 配置可用。\n"
        f"发送时间：{now.isoformat()}\n"
    )
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'max-width:560px;margin:0 auto;padding:24px;color:#15161B">'
        '<h2 style="margin:0 0 12px;font-size:20px">Anchor 邮件服务测试</h2>'
        '<p style="margin:0 0 12px;color:#5E5E5E;line-height:1.6">'
        "如果你收到这封邮件，说明后台 SMTP 配置可用。</p>"
        f'<p style="margin:0;color:#6F6F76;font-size:12px">发送时间：{now.isoformat()}</p>'
        "</div>"
    )

    outbox = EmailOutbox(
        to_addresses=[to],
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        status="sending",
        priority=10,
        attempts=1,
        locked_at=now,
        locked_by="admin-inline",
        next_attempt_at=now,
        template_key="admin.email_test",
        template_data={"to": to},
        created_by=created_by,
    )
    session.add(outbox)
    await session.flush()

    try:
        await send_email(
            config,
            to=[to],
            subject=subject,
            text_body=text_body,
            html_body=html_body,
        )
    except EmailError as exc:
        outbox.status = "failed"
        outbox.last_error = str(exc)[:2000]
        outbox.locked_at = None
        outbox.locked_by = None
        await session.flush()
        raise

    outbox.status = "sent"
    outbox.sent_at = datetime.now(UTC)
    outbox.locked_at = None
    outbox.locked_by = None
    await session.flush()
    return outbox


async def send_feedback_notification(
    config: EmailSettings,
    *,
    to: str,
    feedback_id: UUID,
    user_label: str,
    category: str,
    content: str,
    contact: str | None,
    page: str | None,
    app_version: str | None,
    platform: str | None,
) -> None:
    category_label = {"bug": "问题反馈", "idea": "功能建议", "other": "其他反馈"}.get(
        category, category
    )
    now = datetime.now(UTC)
    lines = [
        "Anchor 收到一条新的意见反馈。",
        "",
        f"反馈编号：{feedback_id}",
        f"用户：{user_label}",
        f"类型：{category_label}",
        f"联系方式：{contact or '未填写'}",
        f"页面：{page or '未填写'}",
        f"版本 / 平台：{app_version or '-'} / {platform or '-'}",
        f"时间：{now.isoformat()}",
        "",
        "反馈内容：",
        content,
    ]
    safe_content = escape(content).replace("\n", "<br>")
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'max-width:640px;margin:0 auto;padding:24px;color:#15161B">'
        '<h2 style="margin:0 0 12px;font-size:20px">新的意见反馈</h2>'
        '<table style="width:100%;border-collapse:collapse;font-size:14px;line-height:1.6">'
        f'<tr><td style="color:#6F6F76;width:96px">用户</td><td>{escape(user_label)}</td></tr>'
        f'<tr><td style="color:#6F6F76">类型</td><td>{escape(category_label)}</td></tr>'
        f'<tr><td style="color:#6F6F76">联系方式</td><td>{escape(contact or "未填写")}</td></tr>'
        f'<tr><td style="color:#6F6F76">页面</td><td>{escape(page or "未填写")}</td></tr>'
        f'<tr><td style="color:#6F6F76">版本 / 平台</td><td>{escape(app_version or "-")} / '
        f'{escape(platform or "-")}</td></tr>'
        f'<tr><td style="color:#6F6F76">时间</td><td>{now.isoformat()}</td></tr>'
        "</table>"
        '<div style="margin-top:20px;padding:16px;background:#F7F7F8;border-radius:10px;'
        'font-size:14px;line-height:1.7;white-space:normal">'
        f"{safe_content}</div>"
        f'<p style="margin:20px 0 0;color:#8A8F99;font-size:12px">反馈编号：{feedback_id}</p>'
        "</div>"
    )
    await send_email(
        config,
        to=[to],
        subject=f"[Anchor 反馈] {category_label} · {user_label}",
        text_body="\n".join(lines),
        html_body=html_body,
    )


async def send_verification_code_email(
    session: AsyncSession,
    config: EmailSettings,
    *,
    to: str,
    code: str,
    ttl_seconds: int,
) -> EmailOutbox:
    now = datetime.now(UTC)
    minutes = max(ttl_seconds // 60, 1)
    subject = "Anchor 登录验证码"
    text_body = (
        f"你的 Anchor 登录验证码是：{code}\n\n"
        f"验证码 {minutes} 分钟内有效，请勿泄露给他人。\n"
        "如果这不是你本人的操作，请忽略本邮件。\n"
    )
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'max-width:560px;margin:0 auto;padding:24px;color:#16181d">'
        '<h2 style="margin:0 0 12px;font-size:20px">Anchor 登录验证码</h2>'
        '<p style="margin:0 0 18px;color:#5f6470;line-height:1.6">'
        '你的验证码是 <strong style="color:#e85d2a;font-size:26px;'
        f'letter-spacing:4px">{code}</strong>'
        "</p>"
        f'<p style="margin:0;color:#8a8f99;font-size:12px">验证码 {minutes} 分钟内有效，'
        "请勿泄露给他人。</p>"
        "</div>"
    )

    outbox = EmailOutbox(
        to_addresses=[to],
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        status="sending",
        priority=10,
        attempts=1,
        locked_at=now,
        locked_by="auth-inline",
        next_attempt_at=now,
        template_key="auth.email_code",
        template_data={"channel": "email", "ttl_seconds": ttl_seconds},
    )
    session.add(outbox)
    await session.flush()

    try:
        await send_email(
            config,
            to=[to],
            subject=subject,
            text_body=text_body,
            html_body=html_body,
        )
    except EmailError as exc:
        outbox.status = "failed"
        outbox.last_error = str(exc)[:2000]
        outbox.locked_at = None
        outbox.locked_by = None
        await session.flush()
        raise

    outbox.status = "sent"
    outbox.sent_at = datetime.now(UTC)
    outbox.locked_at = None
    outbox.locked_by = None
    await session.flush()
    return outbox


async def send_membership_activated_email(
    session: AsyncSession,
    config: EmailSettings,
    *,
    to: str,
    plan_name: str,
    expires_at: datetime,
    duration_days: int,
    lifetime: bool = False,
) -> EmailOutbox:
    """会员开通回执：与短信模板 SMS_512671716 对齐的邮件版。"""
    end_text = "永久" if lifetime else expires_at.astimezone(UTC).strftime("%Y-%m-%d")
    subject = f"Anchor {plan_name} 会员已开通"
    text_body = (
        f"你的 {plan_name} 永久会员已生效，永久有效。\n\n"
        "已解锁全部非 AI 高级功能。\n"
        if lifetime
        else (
            f"你的 {plan_name} 会员已生效，本次开通 {duration_days} 天。\n"
            f"有效期至 {end_text}。\n\n"
            "到期后将自动恢复免费版，已创建的任务不会被删除。\n"
        )
    )
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'max-width:560px;margin:0 auto;padding:24px;color:#16181d">'
        f'<h2 style="margin:0 0 12px;font-size:20px">{escape(plan_name)} 会员已开通</h2>'
        '<p style="margin:0 0 18px;color:#5f6470;line-height:1.6">'
        + (
            "你的 Pro 永久会员已生效，<strong>永久有效</strong>。</p>"
            if lifetime
            else (
                f"你的会员已生效，本次开通 <strong>{duration_days}</strong> 天，"
                f"有效期至 <strong>{end_text}</strong>。</p>"
            )
        )
        + '<p style="margin:0;color:#8a8f99;font-size:12px">'
        + (
            "已解锁全部非 AI 高级功能。</p>"
            if lifetime
            else "到期后将自动恢复免费版，已创建的任务不会被删除。</p>"
        )
        + "</div>"
    )
    return await _deliver_account_email(
        session,
        config,
        to=to,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        template_key="membership.activated",
        template_data={
            "plan_name": plan_name,
            "lifetime": lifetime,
            "expires_at": expires_at.isoformat(),
            "duration_days": duration_days,
        },
    )


async def send_membership_expiring_email(
    session: AsyncSession,
    config: EmailSettings,
    *,
    to: str,
    plan_name: str,
    expires_at: datetime,
    days_left: int,
) -> EmailOutbox:
    """会员到期提醒：与短信模板 SMS_512561708 对齐。"""
    end_text = expires_at.astimezone(UTC).strftime("%Y-%m-%d")
    subject = f"Anchor {plan_name} 会员将在 {end_text} 到期"
    text_body = (
        f"你的 {plan_name} 会员将于 {end_text} 到期，剩余 {days_left} 天。\n\n"
        "到期后将恢复免费版，续费后可继续使用 Pro 权益。\n"
    )
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'max-width:560px;margin:0 auto;padding:24px;color:#16181d">'
        f'<h2 style="margin:0 0 12px;font-size:20px">{escape(plan_name)} 会员即将到期</h2>'
        '<p style="margin:0 0 18px;color:#5f6470;line-height:1.6">'
        f"你的会员将于 <strong>{end_text}</strong> 到期，剩余 "
        f"<strong>{days_left}</strong> 天。</p>"
        '<p style="margin:0;color:#8a8f99;font-size:12px">'
        "到期后将恢复免费版，续费后可继续使用 Pro 权益。</p>"
        "</div>"
    )
    return await _deliver_account_email(
        session,
        config,
        to=to,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        template_key="membership.expiring",
        template_data={
            "plan_name": plan_name,
            "expires_at": expires_at.isoformat(),
            "days_left": days_left,
        },
    )


async def _deliver_account_email(
    session: AsyncSession,
    config: EmailSettings,
    *,
    to: str,
    subject: str,
    text_body: str,
    html_body: str,
    template_key: str,
    template_data: dict[str, object],
) -> EmailOutbox:
    """账号类通知邮件：先落 outbox 再发，发件失败留痕便于补发。"""
    now = datetime.now(UTC)
    outbox = EmailOutbox(
        to_addresses=[to],
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        status="sending",
        priority=5,
        attempts=1,
        locked_at=now,
        locked_by="account-inline",
        next_attempt_at=now,
        template_key=template_key,
        template_data=template_data,
    )
    session.add(outbox)
    await session.flush()

    try:
        await send_email(
            config,
            to=[to],
            subject=subject,
            text_body=text_body,
            html_body=html_body,
        )
    except EmailError as exc:
        outbox.status = "failed"
        outbox.last_error = str(exc)[:2000]
        outbox.locked_at = None
        outbox.locked_by = None
        await session.flush()
        raise

    outbox.status = "sent"
    outbox.sent_at = datetime.now(UTC)
    outbox.locked_at = None
    outbox.locked_by = None
    await session.flush()
    return outbox
