import argparse
import asyncio
import getpass
from datetime import UTC, datetime

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.core.security import (
    PasswordPolicyError,
    hash_password,
    normalize_email,
)
from app.models.admin import AdminSession, AdminUser
from app.services.audit import record_audit
from app.services.backups import run_backup
from app.services.email import EmailError, send_test_email
from app.services.settings import EmailSettingsUpdate, get_email_settings, save_email_settings

ROLES = ("superadmin", "admin", "support", "analyst")


def _prompt_password(*, confirm: bool) -> str:
    password = getpass.getpass("密码: ")
    if confirm:
        repeated = getpass.getpass("再次输入密码: ")
        if password != repeated:
            raise ValueError("两次输入的密码不一致")
    return password


async def create_admin(args: argparse.Namespace) -> int:
    email = normalize_email(args.email)
    password = args.password or _prompt_password(confirm=True)
    async with SessionLocal() as session:
        existing = await session.scalar(select(AdminUser).where(AdminUser.email == email))
        if existing is not None:
            print(f"管理员已存在: {email}")
            return 1
        admin = AdminUser(
            email=email,
            password_hash=hash_password(password),
            display_name=args.display_name,
            role=args.role,
            status="active",
        )
        session.add(admin)
        await session.flush()
        await record_audit(
            session,
            admin_user_id=None,
            action="cli.admin.created",
            target_type="admin_user",
            target_id=str(admin.id),
            after={"email": email, "display_name": args.display_name, "role": args.role},
        )
        await session.commit()
        print(f"已创建管理员: {email} ({admin.id})")
    return 0


async def reset_password(args: argparse.Namespace) -> int:
    email = normalize_email(args.email)
    password = args.password or _prompt_password(confirm=True)
    async with SessionLocal() as session:
        admin = await session.scalar(select(AdminUser).where(AdminUser.email == email))
        if admin is None:
            print(f"管理员不存在: {email}")
            return 1
        admin.password_hash = hash_password(password)
        admin.password_changed_at = datetime.now(UTC)
        await session.execute(
            update(AdminSession)
            .where(
                AdminSession.admin_user_id == admin.id,
                AdminSession.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )
        await record_audit(
            session,
            admin_user_id=None,
            action="cli.admin.password_reset",
            target_type="admin_user",
            target_id=str(admin.id),
            after={"email": email},
        )
        await session.commit()
        print(f"已重置密码并注销现有会话: {email}")
    return 0


async def set_email(args: argparse.Namespace) -> int:
    password = args.password
    if password is None and not args.clear_password:
        password = getpass.getpass("SMTP 密码（留空表示不修改）: ")
    update_payload = EmailSettingsUpdate(
        enabled=args.enabled,
        host=args.host,
        port=args.port,
        security=args.security,
        username=args.username or args.from_address,
        password=password or None,
        from_name=args.from_name,
        from_address=args.from_address,
        reply_to=args.reply_to,
        timeout_seconds=args.timeout,
        clear_password=args.clear_password,
    )
    async with SessionLocal() as session:
        after, before = await save_email_settings(
            session,
            update_payload,
            updated_by=None,
        )
        await record_audit(
            session,
            admin_user_id=None,
            action="cli.settings.email.updated",
            target_type="app_settings",
            target_id="email",
            before=before.model_dump(mode="json"),
            after=after.model_dump(mode="json"),
        )
        await session.commit()
        print(
            f"邮件配置已保存: {after.from_address} via {after.host}:{after.port} "
            f"({after.security}), password_set={after.password_set}"
        )
    return 0


async def send_test(args: argparse.Namespace) -> int:
    async with SessionLocal() as session:
        config = await get_email_settings(session)
        try:
            outbox = await send_test_email(
                session,
                config,
                to=args.to,
                created_by=None,
            )
        except EmailError as exc:
            await session.commit()
            print(f"测试邮件发送失败: {exc}")
            return 1
        await record_audit(
            session,
            admin_user_id=None,
            action="cli.settings.email.test_sent",
            target_type="email",
            target_id=args.to,
            after={"to": args.to, "outbox_id": str(outbox.id)},
        )
        await session.commit()
        print(f"测试邮件已发送: {args.to} (outbox={outbox.id})")
    return 0


async def run_backup_command(args: argparse.Namespace) -> int:
    ok, message = await run_backup()
    print(message)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="anchor-admin", description="Anchor 后台运维命令")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create-admin", help="创建后台管理员")
    create.add_argument("--email", required=True)
    create.add_argument("--display-name", default="Anchor Admin")
    create.add_argument("--role", choices=ROLES, default="superadmin")
    create.add_argument("--password", help="非交互模式下直接提供密码")
    create.set_defaults(func=create_admin)

    reset = sub.add_parser("reset-password", help="重置管理员密码并注销现有会话")
    reset.add_argument("--email", required=True)
    reset.add_argument("--password", help="非交互模式下直接提供密码")
    reset.set_defaults(func=reset_password)

    email = sub.add_parser("set-email", help="写入 SMTP 邮件配置")
    email.add_argument("--host", default="smtp.feishu.cn")
    email.add_argument("--port", type=int, default=465)
    email.add_argument("--security", choices=("ssl", "starttls", "none"), default="ssl")
    email.add_argument("--username", default="")
    email.add_argument("--password", help="非交互模式下直接提供 SMTP 密码")
    email.add_argument("--clear-password", action="store_true")
    email.add_argument("--from-name", default="通知邮箱")
    email.add_argument("--from-address", default="notify@virtheart.com")
    email.add_argument("--reply-to")
    email.add_argument("--timeout", type=int, default=15)
    email.add_argument("--disabled", dest="enabled", action="store_false")
    email.set_defaults(enabled=True, func=set_email)

    test = sub.add_parser("send-test-email", help="按当前配置发送测试邮件")
    test.add_argument("--to", required=True)
    test.set_defaults(func=send_test)

    backup = sub.add_parser("backup", help="执行一次数据库备份（容器内 pg_dump 或运维脚本）")
    backup.set_defaults(func=run_backup_command)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return asyncio.run(args.func(args))
    except PasswordPolicyError as exc:
        print(f"密码不符合要求: {exc}")
        return 1
    except ValueError as exc:
        print(f"参数错误: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
