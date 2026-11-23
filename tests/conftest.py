from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr

from app.api import app_collaboration, app_profile, health, public_app
from app.api.admin import app_releases as admin_app_releases
from sqlalchemy import delete

from app.core.config import settings
from app.core.db import SessionLocal
from app.main import app
from app.models.settings import AppSetting
from app.services import s3_media
from app.services.storage_settings import StorageSettings

TEST_STORAGE = StorageSettings(
    enabled=True,
    endpoint="https://s3.test",
    bucket="anchor-test",
    region="us-east-1",
    access_key="test-access-key",
    secret_key=SecretStr("test-secret-key"),
    force_path_style=True,
    key_prefix="anchor-test",
    signed_url_ttl_seconds=600,
)


@pytest.fixture(autouse=True)
def fake_object_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[tuple[str, str], tuple[bytes, str]]:
    objects: dict[tuple[str, str], tuple[bytes, str]] = {}
    metadata_map: dict[tuple[str, str], dict[str, str]] = {}

    def presign_put_url(config, key, *, content_type, metadata=None, expires_in=1800):
        if metadata:
            metadata_map[(config.bucket, key)] = dict(metadata)
        return (
            f"https://signed.example/{config.bucket}/{key}"
            f"?put=1&expires={expires_in}"
        )

    async def put_object(config, key, data, *, content_type, cache_control=None):
        objects[(config.bucket, key)] = (data, content_type)

    async def delete_object(config, key):
        objects.pop((config.bucket, key), None)

    async def object_exists(config, key):
        return (config.bucket, key) in objects

    def presign_download_url(config, key, *, file_name, content_type, expires_in):
        return (
            f"https://signed.example/{config.bucket}/{key}"
            f"?get=1&expires={expires_in}&name={file_name}"
        )

    def presigned_get_url(config, key):
        return (
            f"https://signed.example/{config.bucket}/{key}"
            f"?expires={config.signed_url_ttl_seconds}"
        )

    async def iter_object(config, key, chunk_size=256 * 1024):
        entry = objects.get((config.bucket, key))
        if entry is None:
            raise s3_media.ObjectNotFound("对象不存在")
        data = entry[0]
        for offset in range(0, len(data), chunk_size):
            yield data[offset : offset + chunk_size]

    async def upload_fileobj(config, key, fileobj, *, content_type, cache_control=None):
        fileobj.seek(0)
        objects[(config.bucket, key)] = (fileobj.read(), content_type)

    async def head_object(config, key):
        entry = objects.get((config.bucket, key))
        if entry is None:
            raise s3_media.ObjectNotFound("对象不存在")
        return {
            "content_type": entry[1],
            "content_length": len(entry[0]),
            "metadata": metadata_map.get((config.bucket, key), {}),
        }

    async def ping_bucket(config):
        return None

    async def bucket_is_private(config):
        return True

    async def get_storage_settings(_session):
        return TEST_STORAGE

    monkeypatch.setattr(s3_media, "put_object", put_object)
    monkeypatch.setattr(s3_media, "upload_fileobj", upload_fileobj)
    monkeypatch.setattr(s3_media, "head_object", head_object)
    monkeypatch.setattr(s3_media, "delete_object", delete_object)
    monkeypatch.setattr(s3_media, "object_exists", object_exists)
    monkeypatch.setattr(s3_media, "presigned_get_url", presigned_get_url)
    monkeypatch.setattr(s3_media, "presign_put_url", presign_put_url)
    monkeypatch.setattr(s3_media, "presign_download_url", presign_download_url)
    monkeypatch.setattr(s3_media, "iter_object", iter_object)
    monkeypatch.setattr(s3_media, "ping_bucket", ping_bucket)
    monkeypatch.setattr(s3_media, "bucket_is_private", bucket_is_private)
    for module in (app_profile, app_collaboration, health, public_app, admin_app_releases):
        if hasattr(module, "get_storage_settings"):
            monkeypatch.setattr(module, "get_storage_settings", get_storage_settings)
    return objects


@pytest.fixture(autouse=True)
def _disable_outbound_email(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_send_email(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr("app.services.email.send_email", fake_send_email)


@pytest.fixture(autouse=True)
def _disable_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "rate_limit_enabled", False)


@pytest.fixture
async def moderation_off() -> AsyncIterator[None]:
    """关闭内容审核，让「改名 / 换头像立即生效」的老用例继续验证基本能力。

    审核链路本身由 tests/test_moderation.py 覆盖，这里不复测。
    """
    from app.services.moderation.settings import (
        ModerationSettingsUpdate,
        save_moderation_settings,
    )

    async with SessionLocal() as db:
        await save_moderation_settings(
            db, ModerationSettingsUpdate(enabled=False), updated_by=None
        )
        await db.commit()
    try:
        yield
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(AppSetting).where(AppSetting.group_name == "moderation")
            )
            await db.commit()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http_client:
        yield http_client
