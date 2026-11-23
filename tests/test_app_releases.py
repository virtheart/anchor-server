import hashlib
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
)
from app.models.admin import AdminSession, AdminUser
from app.models.app_release import AppRelease
from app.services import s3_media

APK_BYTES = b"PK\x03\x04" + secrets.token_bytes(2048)


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@dataclass(slots=True)
class AdminContext:
    id: UUID
    csrf_token: str


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[AdminContext]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"release-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="Release Admin",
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
            await db.execute(delete(AppRelease))
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


def _upload(client: httpx.AsyncClient, admin: AdminContext, **overrides):
    data = {
        "platform": "android",
        "version_name": "1.4.0",
        "build_number": "2026111903",
        "release_notes": "支付宝支付、AI 点数",
        "published": "true",
    }
    data.update(overrides)
    return client.post(
        "/api/admin/app-releases",
        headers={"X-CSRF-Token": admin.csrf_token},
        data=data,
        files={
            "file": (
                "hostbox-1.4.0.apk",
                APK_BYTES,
                "application/vnd.android.package-archive",
            )
        },
    )


async def test_public_latest_without_release(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/public/app/releases/latest?platform=android")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["download_url"] is None

    ios = await client.get("/api/public/app/releases/latest?platform=ios")
    assert ios.status_code == 200
    assert ios.json()["available"] is False
    assert "iOS" in ios.json()["message"]


async def test_upload_requires_csrf(
    client: httpx.AsyncClient, admin: AdminContext
) -> None:
    response = await client.post(
        "/api/admin/app-releases",
        data={"version_name": "1.4.0", "build_number": "1"},
        files={"file": ("hostbox.apk", APK_BYTES, "application/octet-stream")},
    )
    assert response.status_code == 403


async def test_upload_publish_and_download(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    upload = await _upload(client, admin)
    assert upload.status_code == 200, upload.text
    item = upload.json()
    assert item["version_label"] == "1.4.0+2026111903"
    assert item["size_bytes"] == len(APK_BYTES)
    assert item["published"] is True

    latest = await client.get("/api/public/app/releases/latest?platform=android")
    assert latest.status_code == 200
    meta = latest.json()
    assert meta["available"] is True
    assert meta["version_label"] == "1.4.0+2026111903"
    assert meta["download_url"] == (
        "/api/public/app/releases/latest/download?platform=android"
    )

    download = await client.get(meta["download_url"])
    assert download.status_code == 302
    assert download.headers["location"].startswith("https://signed.example/")

    # APK 在私有桶的 releases/android/ 下
    key = next(key for (_bucket, key) in fake_object_storage)
    assert key.startswith("anchor-test/releases/android/")

    listed = await client.get(
        "/api/admin/app-releases", headers={"X-CSRF-Token": admin.csrf_token}
    )
    assert listed.status_code == 200
    assert listed.json()["items"][0]["download_count"] == 1


async def test_rejects_non_apk(client: httpx.AsyncClient, admin: AdminContext) -> None:
    response = await client.post(
        "/api/admin/app-releases",
        headers={"X-CSRF-Token": admin.csrf_token},
        data={"platform": "android", "version_name": "1.4.0", "build_number": "1"},
        files={"file": ("hostbox.zip", b"PK\x03\x04", "application/zip")},
    )
    assert response.status_code == 400
    assert ".apk" in response.json()["detail"]


async def test_unpublish_and_delete(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    upload = await _upload(client, admin)
    release_id = upload.json()["id"]

    patch = await client.patch(
        f"/api/admin/app-releases/{release_id}",
        headers={"X-CSRF-Token": admin.csrf_token},
        json={"published": False},
    )
    assert patch.status_code == 200
    assert patch.json()["published"] is False
    latest = await client.get("/api/public/app/releases/latest?platform=android")
    assert latest.json()["available"] is False

    removed = await client.delete(
        f"/api/admin/app-releases/{release_id}",
        headers={"X-CSRF-Token": admin.csrf_token},
    )
    assert removed.status_code == 204
    assert fake_object_storage == {}

    missing = await client.get("/api/public/app/releases/latest/download?platform=android")
    assert missing.status_code == 404


def _direct_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "platform": "android",
        "version_name": "1.4.5",
        "build_number": 2026112003,
        "file_name": "hostbox-1.4.5.apk",
        "size_bytes": len(APK_BYTES),
        "sha256": hashlib.sha256(APK_BYTES).hexdigest(),
    }
    payload.update(overrides)
    return payload


async def test_direct_upload_presign_and_complete(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    payload = _direct_payload()
    presign = await client.post(
        "/api/admin/app-releases/presign",
        headers={"X-CSRF-Token": admin.csrf_token},
        json=payload,
    )
    assert presign.status_code == 200, presign.text
    ticket = presign.json()
    assert ticket["method"] == "PUT"
    assert ticket["headers"]["x-amz-meta-sha256"] == payload["sha256"]
    key = ticket["storage_key"]
    assert key.startswith("anchor-test/releases/android/")
    assert key.endswith(".apk")

    # 模拟浏览器按预签名地址直传对象存储
    fake_object_storage[("anchor-test", key)] = (
        APK_BYTES,
        ticket["headers"]["Content-Type"],
    )

    complete = await client.post(
        "/api/admin/app-releases/complete",
        headers={"X-CSRF-Token": admin.csrf_token},
        json={**payload, "storage_key": key, "published": True},
    )
    assert complete.status_code == 200, complete.text
    item = complete.json()
    assert item["version_label"] == "1.4.5+2026112003"
    assert item["file_name"] == "hostbox-1.4.5.apk"
    assert item["sha256"] == payload["sha256"]
    assert item["published"] is True

    download = await client.get(
        "/api/public/app/releases/latest/download?platform=android"
    )
    assert download.status_code == 302
    assert key in download.headers["location"]


async def test_download_streams_when_endpoint_is_private(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upload = await client.post(
        "/api/admin/app-releases",
        headers={"X-CSRF-Token": admin.csrf_token},
        data={
            "platform": "android",
            "version_name": "1.4.6",
            "build_number": "2026112004",
            "published": "true",
        },
        files={"file": ("hostbox-1.4.6.apk", APK_BYTES, "application/octet-stream")},
    )
    assert upload.status_code == 200, upload.text

    monkeypatch.setattr(s3_media, "is_public_endpoint", lambda _endpoint: False)
    download = await client.get(
        "/api/public/app/releases/latest/download?platform=android"
    )
    assert download.status_code == 200
    assert download.content == APK_BYTES
    assert "hostbox-1.4.6.apk" in download.headers["content-disposition"]


async def test_direct_upload_rejects_size_mismatch(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    payload = _direct_payload()
    presign = await client.post(
        "/api/admin/app-releases/presign",
        headers={"X-CSRF-Token": admin.csrf_token},
        json=payload,
    )
    key = presign.json()["storage_key"]
    fake_object_storage[("anchor-test", key)] = (
        APK_BYTES[:10],
        "application/vnd.android.package-archive",
    )

    complete = await client.post(
        "/api/admin/app-releases/complete",
        headers={"X-CSRF-Token": admin.csrf_token},
        json={**payload, "storage_key": key},
    )
    assert complete.status_code == 400
    assert "大小" in complete.json()["detail"]


async def test_direct_upload_requires_csrf(
    client: httpx.AsyncClient, admin: AdminContext
) -> None:
    response = await client.post(
        "/api/admin/app-releases/presign", json=_direct_payload()
    )
    assert response.status_code == 403


async def test_direct_upload_parses_version_when_blank(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import app_releases

    async def fake_resolve(config, storage_key, platform, file_name):
        return "9.9.9", 999999

    monkeypatch.setattr(app_releases, "_resolve_version_from_storage", fake_resolve)
    payload = _direct_payload(version_name=None, build_number=None)
    presign = await client.post(
        "/api/admin/app-releases/presign",
        headers={"X-CSRF-Token": admin.csrf_token},
        json=payload,
    )
    assert presign.status_code == 200, presign.text
    key = presign.json()["storage_key"]
    assert "/pending-" in key

    fake_object_storage[("anchor-test", key)] = (
        APK_BYTES,
        "application/vnd.android.package-archive",
    )
    complete = await client.post(
        "/api/admin/app-releases/complete",
        headers={"X-CSRF-Token": admin.csrf_token},
        json={**payload, "storage_key": key, "published": True},
    )
    assert complete.status_code == 200, complete.text
    item = complete.json()
    assert item["version_label"] == "9.9.9+999999"
    assert item["published"] is True


async def test_direct_upload_parse_failure_reports_error(
    client: httpx.AsyncClient,
    admin: AdminContext,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException, status

    from app.services import app_releases

    async def failing(config, storage_key, platform, file_name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无法从安装包解析版本号（损坏），请手动填写",
        )

    monkeypatch.setattr(app_releases, "_resolve_version_from_storage", failing)
    payload = _direct_payload(version_name=None, build_number=None)
    presign = await client.post(
        "/api/admin/app-releases/presign",
        headers={"X-CSRF-Token": admin.csrf_token},
        json=payload,
    )
    key = presign.json()["storage_key"]
    fake_object_storage[("anchor-test", key)] = (
        APK_BYTES,
        "application/vnd.android.package-archive",
    )
    complete = await client.post(
        "/api/admin/app-releases/complete",
        headers={"X-CSRF-Token": admin.csrf_token},
        json={**payload, "storage_key": key},
    )
    assert complete.status_code == 400
    assert "解析版本号" in complete.json()["detail"]
