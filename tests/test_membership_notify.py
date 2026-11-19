"""会员开通 / 到期的多渠道通知：站内 + 短信 + 邮件。"""

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import generate_csrf_token, generate_session_token, hash_session_token
from app.models.admin import AdminSession, AdminUser
from app.models.app_user import AppUser
from app.models.email import EmailOutbox
from app.models.membership import AppUserMembership
from app.models.notification import Notification
from app.services import membership_notify


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


class TargetUser:
    def __init__(self, user_id: UUID, phone: str | None, email: str | None) -> None:
        self.id = user_id
        self.phone = phone
        self.email = email


@pytest.fixture
async def make_user() -> AsyncIterator[
    Callable[[str | None, str | None], Awaitable[TargetUser]]
]:
    created: list[TargetUser] = []

    async def factory(
        phone: str | None = None, email: str | None = None
    ) -> TargetUser:
        async with SessionLocal() as db:
            user = AppUser(
                phone=phone,
                email=email or f"notify-{uuid4().hex}@example.com",
                display_name="会员测试",
            )
            db.add(user)
            await db.commit()
            target = TargetUser(user.id, phone, user.email)
        created.append(target)
        return target

    try:
        yield factory
    finally:
        async with SessionLocal() as db:
            for user in reversed(created):
                await db.execute(delete(AppUser).where(AppUser.id == user.id))
            await db.commit()


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[dict[str, str]]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        record = AdminUser(
            email=f"notify-admin-{uuid4().hex}@example.com",
            password_hash="x",
            display_name="运营",
            role="superadmin",
        )
        db.add(record)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=record.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = record.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield {"x-csrf-token": csrf_token}
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


@pytest.fixture
def sms_outbox(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    sent: list[dict[str, object]] = []

    async def activated(config, *, phone, plan_name, end_time):
        sent.append(
            {"kind": "activated", "phone": phone, "plan": plan_name, "end": end_time}
        )
        return "biz"

    async def expiring(config, *, phone, plan_name, end_time, days_left):
        sent.append(
            {
                "kind": "expiring",
                "phone": phone,
                "plan": plan_name,
                "end": end_time,
                "days": days_left,
            }
        )
        return "biz"

    monkeypatch.setattr(membership_notify, "send_membership_activated_sms", activated)
    monkeypatch.setattr(membership_notify, "send_membership_expiring_sms", expiring)
    return sent


async def test_grant_sends_sms_and_email(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: Callable[..., Awaitable[TargetUser]],
    sms_outbox: list[dict[str, object]],
) -> None:
    user = await make_user("13800001111")
    response = await client.post(
        "/api/admin/membership/grants",
        headers=admin,
        json={"app_user_id": str(user.id), "duration_days": 30},
    )
    assert response.status_code == 201, response.text

    # 短信：走会员开通模板，变量是 Pro + 到期日。
    assert len(sms_outbox) == 1
    assert sms_outbox[0]["kind"] == "activated"
    assert sms_outbox[0]["phone"] == "13800001111"
    assert sms_outbox[0]["plan"] == "Pro"
    assert len(str(sms_outbox[0]["end"])) == 10

    # 邮件：落 outbox，模板键能区分是开通还是到期。
    async with SessionLocal() as db:
        rows = (
            await db.scalars(
                select(EmailOutbox).where(
                    EmailOutbox.to_addresses == [user.email],
                    EmailOutbox.template_key == "membership.activated",
                )
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].status == "sent"


async def test_grant_skips_unbound_channels(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: Callable[..., Awaitable[TargetUser]],
    sms_outbox: list[dict[str, object]],
) -> None:
    user = await make_user(None)
    response = await client.post(
        "/api/admin/membership/grants",
        headers=admin,
        json={"app_user_id": str(user.id), "duration_days": 7},
    )
    assert response.status_code == 201, response.text
    # 没绑手机号就不该尝试发短信；站内通知仍然要有。
    assert sms_outbox == []
    async with SessionLocal() as db:
        items = (
            await db.scalars(
                select(Notification).where(
                    Notification.app_user_id == user.id,
                    Notification.kind == "membership",
                )
            )
        ).all()
    assert len(items) == 1


async def test_expiring_membership_notifies_once(
    make_user: Callable[..., Awaitable[TargetUser]],
    sms_outbox: list[dict[str, object]],
) -> None:
    user = await make_user(f"139{secrets.randbelow(10**8):08d}")
    expires_at = datetime.now(UTC) + timedelta(days=2)
    async with SessionLocal() as db:
        db.add(
            AppUserMembership(
                app_user_id=user.id,
                plan="pro",
                source="manual",
                expires_at=expires_at,
            )
        )
        await db.commit()

    assert await membership_notify.sweep_expiring_memberships() >= 1
    assert any(item["kind"] == "expiring" for item in sms_outbox)

    # 同一到期日只提醒一次，重复巡检不会刷屏。
    before = len(sms_outbox)
    await membership_notify.sweep_expiring_memberships()
    assert len(sms_outbox) == before
