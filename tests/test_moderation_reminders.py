"""人工审核超时提醒：计时边界、收件人回退、幂等与发信。

不 mock 数据库，只 mock RabbitMQ 投递与 SMTP 发送，验证真实的表约束与状态流转。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from app.core.db import SessionLocal, engine
from app.models.admin import AdminUser
from app.models.app_user import AppUser
from app.models.moderation import ContentReview, ModerationReminder
from app.services.moderation import reminders
from app.services.moderation.settings import (
    ModerationSettings,
    ModerationSettingsUpdate,
    ModerationSettingsView,
)


@pytest.fixture(autouse=True)
async def _clean() -> AsyncIterator[None]:
    # 测试库里可能已有真实管理员账号：先全部停用，结束时恢复，
    # 这样「无收件人」用例才能真正验证，也不会污染其它测试。
    original: dict[str, str] = {}
    async with SessionLocal() as db:
        for admin in (await db.execute(select(AdminUser))).scalars():
            original[admin.email] = admin.status
            if admin.status == "active":
                admin.status = "disabled"
        await db.execute(delete(ModerationReminder))
        await db.execute(delete(ContentReview))
        await db.execute(delete(AdminUser).where(AdminUser.email.like("reminder-%")))
        await db.execute(delete(AppUser).where(AppUser.email.like("reminder-%")))
        await db.commit()

    try:
        yield
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(ModerationReminder))
            await db.execute(delete(ContentReview))
            await db.execute(delete(AdminUser).where(AdminUser.email.like("reminder-%")))
            await db.execute(delete(AppUser).where(AppUser.email.like("reminder-%")))
            for admin in (await db.execute(select(AdminUser))).scalars():
                if admin.email in original:
                    admin.status = original[admin.email]
            await db.commit()
        await engine.dispose()


def _config(**overrides: object) -> ModerationSettings:
    payload: dict[str, object] = {
        "manual_reminder_enabled": True,
        "manual_reminder_reviewer_minutes": 15,
        "manual_reminder_escalation_minutes": 30,
    }
    payload.update(overrides)
    # 先过一遍 Update 的校验（含升级阈值必须大于首次阈值）。
    ModerationSettingsUpdate(**payload)
    return ModerationSettings(**payload)


async def _make_review(minutes_waiting: int) -> ContentReview:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"reminder-{uuid4().hex}@example.com", display_name="待审用户"
        )
        db.add(user)
        await db.flush()
        review = ContentReview(
            app_user_id=user.id,
            target="display_name",
            status="pending",
            stage="manual",
            payload={"text": "新昵称"},
            manual_entered_at=datetime.now(UTC) - timedelta(minutes=minutes_waiting),
        )
        db.add(review)
        await db.commit()
        return review


async def _make_admin(role: str, status: str = "active") -> AdminUser:
    async with SessionLocal() as db:
        admin = AdminUser(
            email=f"reminder-{uuid4().hex}@example.com",
            password_hash="x",
            display_name=f"{role}-{status}",
            role=role,
            status=status,
        )
        db.add(admin)
        await db.commit()
        return admin


def _patch_publish(monkeypatch: pytest.MonkeyPatch, jobs: list[dict]) -> None:
    def fake_publish(kind: str, **payload: object) -> bool:
        jobs.append({"kind": kind, **payload})
        return True

    monkeypatch.setattr(reminders, "publish_job", fake_publish)


async def _count_reminders(review_id: object, level: str | None = None) -> int:
    async with SessionLocal() as db:
        statement = select(func.count()).select_from(ModerationReminder).where(
            ModerationReminder.review_id == review_id
        )
        if level:
            statement = statement.where(ModerationReminder.level == level)
        return int((await db.scalar(statement)) or 0)


@pytest.mark.asyncio
async def test_no_reminder_before_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_review(14)
    await _make_admin("moderator")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        assert await reminders.scan_due_reminders(db, _config()) == 0
    assert jobs == []


@pytest.mark.asyncio
async def test_reviewer_reminder_at_15_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    review = await _make_review(16)
    await _make_admin("moderator")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        assert await reminders.scan_due_reminders(db, _config()) == 1

    assert len(jobs) == 1
    assert jobs[0]["kind"] == "moderation.reminder"
    assert jobs[0]["level"] == "reviewer"
    assert await _count_reminders(review.id, "reviewer") == 1
    assert await _count_reminders(review.id, "admin") == 0


@pytest.mark.asyncio
async def test_admin_escalation_at_30_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    review = await _make_review(31)
    await _make_admin("moderator")
    await _make_admin("admin")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        # reviewer 级发给 moderator + admin（都在 REVIEW_ROLES），admin 级发 1 人。
        assert await reminders.scan_due_reminders(db, _config()) == 3

    assert {job["level"] for job in jobs} == {"reviewer", "admin"}
    assert await _count_reminders(review.id, "reviewer") == 2
    assert await _count_reminders(review.id, "admin") == 1


@pytest.mark.asyncio
async def test_admin_falls_back_to_superadmin(monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_review(31)
    await _make_admin("superadmin")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        assert await reminders.scan_due_reminders(db, _config()) == 2

    admin_job = next(job for job in jobs if job["level"] == "admin")
    async with SessionLocal() as db:
        recipient = await db.get(AdminUser, admin_job["admin_id"])
        assert recipient is not None and recipient.role == "superadmin"


@pytest.mark.asyncio
async def test_disabled_admins_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_review(16)
    await _make_admin("moderator", status="disabled")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        assert await reminders.scan_due_reminders(db, _config()) == 0
    assert jobs == []


@pytest.mark.asyncio
async def test_scan_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    review = await _make_review(31)
    await _make_admin("moderator")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        await reminders.scan_due_reminders(db, _config())
    async with SessionLocal() as db:
        await reminders.scan_due_reminders(db, _config())

    # 只有 moderator：reviewer 级投 1 条；无 admin/superadmin，admin 级记 skipped。
    assert {job["level"] for job in jobs} == {"reviewer"}
    assert await _count_reminders(review.id) == 2


@pytest.mark.asyncio
async def test_no_recipient_records_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    review = await _make_review(31)
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        await reminders.scan_due_reminders(db, _config())

    assert jobs == []
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(ModerationReminder).where(ModerationReminder.review_id == review.id)
            )
        ).scalars()
        assert [row.status for row in rows] == ["skipped", "skipped"]


@pytest.mark.asyncio
async def test_publish_failure_does_not_leave_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review = await _make_review(16)
    await _make_admin("moderator")
    monkeypatch.setattr(reminders, "publish_job", lambda *_args, **_kwargs: False)

    async with SessionLocal() as db:
        assert await reminders.scan_due_reminders(db, _config()) == 0
    assert await _count_reminders(review.id) == 0


@pytest.mark.asyncio
async def test_reminder_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_review(60)
    await _make_admin("moderator")
    jobs: list[dict] = []
    _patch_publish(monkeypatch, jobs)

    async with SessionLocal() as db:
        assert await reminders.scan_due_reminders(
            db, _config(manual_reminder_enabled=False)
        ) == 0
    assert jobs == []


@pytest.mark.asyncio
async def test_deliver_marks_sent_and_skips_decided(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def fake_send_email(_config, *, to, subject, text_body):  # noqa: ANN001
        sent.extend(to)

    monkeypatch.setattr(reminders, "send_email", fake_send_email)

    review = await _make_review(16)
    admin = await _make_admin("moderator")
    async with SessionLocal() as db:
        db.add(
            ModerationReminder(
                review_id=review.id,
                level="reviewer",
                recipient_admin_id=admin.id,
                recipient_email=admin.email,
                status="failed",
                error="待投递",
                waited_minutes=16,
            )
        )
        await db.commit()

    payload = {
        "review_id": str(review.id),
        "level": "reviewer",
        "admin_id": str(admin.id),
        "waited_minutes": 16,
    }
    async with SessionLocal() as db:
        await reminders.deliver_reminder(db, payload)

    assert sent == [admin.email]
    async with SessionLocal() as db:
        record = (
            await db.execute(
                select(ModerationReminder).where(
                    ModerationReminder.review_id == review.id
                )
            )
        ).scalar_one()
        assert record.status == "sent" and record.sent_at is not None

    # 判定后再消费同一条消息：不再发信，占位被清掉。
    async with SessionLocal() as db:
        current = await db.get(ContentReview, review.id)
        current.status = "approved"
        current.stage = "done"
        await db.commit()
    async with SessionLocal() as db:
        db.add(
            ModerationReminder(
                review_id=review.id,
                level="admin",
                recipient_admin_id=admin.id,
                recipient_email=admin.email,
                status="failed",
                error="待投递",
                waited_minutes=31,
            )
        )
        await db.commit()

    async with SessionLocal() as db:
        await reminders.deliver_reminder(
            db, {**payload, "level": "admin", "waited_minutes": 31}
        )

    assert sent == [admin.email]
    assert await _count_reminders(review.id, "admin") == 0


def test_settings_validate_escalation_after_reviewer() -> None:
    with pytest.raises(ValueError):
        ModerationSettingsUpdate(
            manual_reminder_reviewer_minutes=30,
            manual_reminder_escalation_minutes=15,
        )


def test_settings_view_keeps_reminder_fields() -> None:
    """后台读接口必须回传提醒配置，否则设置页拿不到当前值，保存时会被重置成默认。"""
    config = ModerationSettings(
        manual_reminder_enabled=False,
        manual_reminder_reviewer_minutes=20,
        manual_reminder_escalation_minutes=45,
    )
    view = ModerationSettingsView.from_config(config, updated_at=None)
    assert view.manual_reminder_enabled is False
    assert view.manual_reminder_reviewer_minutes == 20
    assert view.manual_reminder_escalation_minutes == 45
