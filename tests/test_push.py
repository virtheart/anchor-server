import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.api.admin import push as admin_push
from app.core.app_tokens import create_access_token
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminAuditLog, AdminSession, AdminUser
from app.models.app_user import AppUser, AppUserSession
from app.models.notification import Notification
from app.models.push import AppDeviceToken, PushCampaign
from app.services import getui
from app.services.getui import GetuiSendResult
from app.services.getui_settings import GetuiSettings


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class AppContext:
    id: UUID
    headers: dict[str, str]


@dataclass(slots=True)
class AdminContext:
    id: UUID
    csrf_token: str


async def _create_app_user() -> AppContext:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"push-{uuid4().hex}@example.com",
            display_name="推送测试",
        )
        db.add(user)
        await db.flush()
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return AppContext(
            id=user.id, headers={"Authorization": f"Bearer {token}"}
        )


@pytest.fixture
async def app_user() -> AsyncIterator[AppContext]:
    user = await _create_app_user()
    try:
        yield user
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id == user.id))
            await db.commit()


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"push-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Push Admin",
            role="superadmin",
        )
        db.add(admin_user)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=admin_user.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = admin_user.id

    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield AdminContext(id=admin_id, csrf_token=csrf_token)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


def test_build_push_payload_uses_payload_and_startapp() -> None:
    push_message, push_channel = getui.build_push_payload(
        title="任务提醒",
        body="写周报",
        data={"type": "notification", "notification_id": "abc"},
        xiaomi_channel_id="xm-channel",
        oppo_channel_id="oppo-channel",
        oppo_category="IM",
        oppo_notify_level=2,
        vivo_category="IM",
    )

    notification = push_message["notification"]
    assert notification["click_type"] == "payload"
    assert json.loads(notification["payload"])["notification_id"] == "abc"
    assert push_channel["android"]["ups"]["notification"]["click_type"] == "startapp"
    options = push_channel["android"]["ups"]["options"]
    assert options["XM"]["/extra.channel_id"] == "xm-channel"
    assert options["OP"] == {
        "/channel_id": "oppo-channel",
        "/category": "IM",
        "/notify_level": 2,
    }
    assert options["VV"] == {"/category": "IM"}
    assert push_channel["ios"]["aps"]["alert"]["title"] == "任务提醒"
    assert json.loads(push_channel["ios"]["payload"])["type"] == "notification"


async def test_send_notification_refreshes_token_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_obj = GetuiSettings(
        enabled=True,
        app_id="app",
        app_key="key",
        app_secret="secret",
        master_secret="master",
    )
    tokens = ["stale", "fresh"]
    calls: list[tuple[str, str | None]] = []

    async def fake_get_token(_settings: GetuiSettings, *, refresh: bool = False) -> str:
        return tokens.pop(0)

    async def fake_request(
        _settings: GetuiSettings,
        _method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append((path, token))
        if token == "stale":
            return {"code": 10001, "msg": "token expired"}
        if path == "/push/list/message":
            return {"code": 0, "msg": "ok", "data": {"taskid": "task-1"}}
        assert body is not None
        cids = body["audience"]["cid"]
        return {
            "code": 0,
            "msg": "ok",
            "data": {
                "task-1": {
                    cid: "successed_online" if cid == "cid-1" else "successed_offline"
                    for cid in cids
                }
            },
        }

    monkeypatch.setattr(getui, "get_token", fake_get_token)
    monkeypatch.setattr(getui, "_request", fake_request)

    result = await getui.send_notification(
        settings_obj,
        cids=["cid-1", "cid-2", "cid-1"],
        title="标题",
        body="正文",
        data={"type": "notification"},
    )

    assert calls == [
        ("/push/list/message", "stale"),
        ("/push/list/message", "fresh"),
        ("/push/list/cid", "fresh"),
    ]
    assert result.accepted == 2
    assert result.failed == 0
    assert result.detail["task_id"] == "task-1"


async def test_send_notification_chunks_cids_and_counts_partial_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_obj = GetuiSettings(
        enabled=True,
        app_id="app",
        app_key="key",
        app_secret="secret",
        master_secret="master",
    )
    cids = [f"cid-{index}" for index in range(205)]
    chunk_sizes: list[int] = []

    async def fake_get_token(_settings: GetuiSettings, *, refresh: bool = False) -> str:
        return "token"

    async def fake_request(
        _settings: GetuiSettings,
        _method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if path == "/push/list/message":
            return {"code": 0, "msg": "ok", "data": {"taskid": "task-batch"}}
        assert path == "/push/list/cid"
        assert body is not None
        assert body["taskid"] == "task-batch"
        assert body["is_async"] is False
        chunk = body["audience"]["cid"]
        chunk_sizes.append(len(chunk))
        if len(chunk_sizes) == 1:
            return {
                "code": 0,
                "msg": "ok",
                "data": {
                    "task-batch": {
                        cid: "successed_ignore" if cid == "cid-0" else "successed_offline"
                        for cid in chunk
                    }
                },
            }
        return {"code": 10003, "msg": "vendor rejected", "data": {}}

    monkeypatch.setattr(getui, "get_token", fake_get_token)
    monkeypatch.setattr(getui, "_request", fake_request)

    result = await getui.send_notification(
        settings_obj,
        cids=cids,
        title="标题",
        body="正文",
        data={"type": "announcement"},
    )

    assert chunk_sizes == [200, 5]
    assert result.accepted == 199
    assert result.failed == 6
    assert result.code == -1
    assert "successed_ignore: 1" in result.message
    assert "vendor rejected" in result.message


async def test_send_notification_uses_collaboration_xiaomi_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_obj = GetuiSettings(
        enabled=True,
        app_id="app",
        app_key="key",
        app_secret="secret",
        master_secret="master",
        xiaomi_channel_id="167666",
        xiaomi_collaboration_channel_id="167667",
    )
    created_bodies: list[dict[str, Any]] = []

    async def fake_get_token(_settings: GetuiSettings, *, refresh: bool = False) -> str:
        return "token"

    async def fake_request(
        _settings: GetuiSettings,
        _method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if path == "/push/list/message":
            assert body is not None
            created_bodies.append(body)
            return {"code": 0, "msg": "ok", "data": {"taskid": "task-channel"}}
        return {
            "code": 0,
            "msg": "ok",
            "data": {"task-channel": {"cid-1": "successed_offline"}},
        }

    monkeypatch.setattr(getui, "get_token", fake_get_token)
    monkeypatch.setattr(getui, "_request", fake_request)

    result = await getui.send_notification(
        settings_obj,
        cids=["cid-1"],
        title="新评论",
        body="有一条新评论",
        data={"type": "notification", "kind": "comment_added"},
    )

    assert result.accepted == 1
    options = created_bodies[0]["push_channel"]["android"]["ups"]["options"]
    assert options["XM"]["/extra.channel_id"] == "167667"


async def test_send_notification_refreshes_expired_chunk_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_obj = GetuiSettings(
        enabled=True,
        app_id="app",
        app_key="key",
        app_secret="secret",
        master_secret="master",
    )
    tokens = ["fresh", "refreshed"]
    chunk_tokens: list[str | None] = []

    async def fake_get_token(_settings: GetuiSettings, *, refresh: bool = False) -> str:
        return tokens.pop(0)

    async def fake_request(
        _settings: GetuiSettings,
        _method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if path == "/push/list/message":
            return {"code": 0, "msg": "ok", "data": {"taskid": "task-refresh"}}
        chunk_tokens.append(token)
        if token == "fresh":
            return {"code": 10001, "msg": "token expired"}
        return {
            "code": 0,
            "msg": "ok",
            "data": {"task-refresh": {"cid-1": "successed_online"}},
        }

    monkeypatch.setattr(getui, "get_token", fake_get_token)
    monkeypatch.setattr(getui, "_request", fake_request)

    result = await getui.send_notification(
        settings_obj,
        cids=["cid-1"],
        title="标题",
        body="正文",
        data={"type": "notification"},
    )

    assert chunk_tokens == ["fresh", "refreshed"]
    assert result.accepted == 1
    assert result.failed == 0


async def test_send_notification_without_cids() -> None:
    settings_obj = GetuiSettings(
        enabled=True,
        app_id="app",
        app_key="key",
        app_secret="secret",
        master_secret="master",
    )
    result = await getui.send_notification(
        settings_obj, cids=[], title="标题", body="正文", data={}
    )
    assert result.accepted == 0
    assert result.message == "没有可推送的 CID"


async def test_register_and_remove_device(
    client: httpx.AsyncClient, app_user: AppContext
) -> None:
    first = await client.post(
        "/api/app/push/devices",
        headers=app_user.headers,
        json={
            "client_id": "cid-test-00000001",
            "platform": "android",
            "device_name": "Xiaomi 14",
        },
    )
    assert first.status_code == 200, first.text
    assert first.json()["client_id"] == "cid-test-00000001"

    second = await client.post(
        "/api/app/push/devices",
        headers=app_user.headers,
        json={
            "client_id": "cid-test-00000001",
            "platform": "android",
            "device_name": "Xiaomi 15",
            "push_enabled": False,
        },
    )
    assert second.status_code == 200, second.text

    async with SessionLocal() as db:
        rows = (
            await db.scalars(
                select(AppDeviceToken).where(
                    AppDeviceToken.client_id == "cid-test-00000001"
                )
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].device_name == "Xiaomi 15"
        assert rows[0].push_enabled is False
        assert rows[0].app_user_id == app_user.id

    removed = await client.delete(
        "/api/app/push/devices/cid-test-00000001", headers=app_user.headers
    )
    assert removed.status_code == 204

    config = await client.get("/api/app/push/config", headers=app_user.headers)
    assert config.status_code == 200
    assert "enabled" in config.json()


async def _seed_device(user_id: UUID) -> None:
    async with SessionLocal() as db:
        db.add(
            AppDeviceToken(
                app_user_id=user_id,
                client_id=f"cid-{uuid4().hex}",
                platform="android",
                device_name="Pixel",
            )
        )
        await db.commit()


async def _cleanup_campaign(campaign_id: UUID, user_id: UUID) -> None:
    async with SessionLocal() as db:
        await db.execute(
            delete(Notification).where(
                Notification.app_user_id == user_id,
                Notification.kind == "announcement",
            )
        )
        await db.execute(delete(PushCampaign).where(PushCampaign.id == campaign_id))
        await db.execute(
            delete(AdminAuditLog).where(AdminAuditLog.target_id == str(campaign_id))
        )
        await db.commit()


async def test_campaign_without_getui_marks_failed(
    client: httpx.AsyncClient,
    admin: AdminContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_app_user()
    await _seed_device(user.id)

    unconfigured = GetuiSettings(enabled=False)
    monkeypatch.setattr(admin_push, "get_getui_settings", lambda *_: _async(unconfigured))

    try:
        response = await client.post(
            "/api/admin/push/campaigns",
            headers={"x-csrf-token": admin.csrf_token},
            json={
                "title": "周四更新",
                "body": "新增日历同步与离线队列。",
                "target": "users",
                "user_ids": [str(user.id)],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "failed"
        assert "个推未启用" in body["error"]
        assert body["user_count"] == 1
        assert body["cid_count"] == 1

        async with SessionLocal() as db:
            notifications = (
                await db.scalars(
                    select(Notification).where(
                        Notification.app_user_id == user.id,
                        Notification.kind == "announcement",
                    )
                )
            ).all()
            assert len(notifications) == 1
            assert notifications[0].title == "周四更新"
    finally:
        async with SessionLocal() as db:
            campaign = await db.scalar(
                select(PushCampaign).where(PushCampaign.admin_user_id == admin.id)
            )
            campaign_id = campaign.id if campaign else uuid4()
        await _cleanup_campaign(campaign_id, user.id)
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id == user.id))
            await db.commit()


async def _async(value: Any) -> Any:
    return value


async def test_campaign_with_configured_getui_succeeds(
    client: httpx.AsyncClient,
    admin: AdminContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_app_user()
    await _seed_device(user.id)

    configured = GetuiSettings(
        enabled=True,
        app_id="app",
        app_key="key",
        app_secret="secret",
        master_secret="master",
    )
    monkeypatch.setattr(admin_push, "get_getui_settings", lambda *_: _async(configured))

    async def fake_send(*_args: Any, **_kwargs: Any) -> GetuiSendResult:
        return GetuiSendResult(code=0, message="ok", accepted=1, failed=0)

    monkeypatch.setattr(admin_push.getui, "send_notification", fake_send)

    try:
        response = await client.post(
            "/api/admin/push/campaigns",
            headers={"x-csrf-token": admin.csrf_token},
            json={
                "title": "公告",
                "body": "内容",
                "target": "users",
                "user_ids": [str(user.id)],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "sent"
        assert body["user_count"] == 1
        assert body["sent_count"] == 1
        assert body["failed_count"] == 0
    finally:
        async with SessionLocal() as db:
            campaign = await db.scalar(
                select(PushCampaign).where(PushCampaign.admin_user_id == admin.id)
            )
            campaign_id = campaign.id if campaign else uuid4()
        await _cleanup_campaign(campaign_id, user.id)
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id == user.id))
            await db.commit()
