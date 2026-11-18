import pytest
from pydantic import ValidationError

from app.core.db import SessionLocal
from app.services.storage_settings import (
    StorageSettingsUpdate,
    get_storage_settings,
    get_storage_settings_view,
    save_storage_settings,
)


def _update(**overrides) -> StorageSettingsUpdate:
    values = {
        "enabled": True,
        "endpoint": "https://storage.example.com",
        "bucket": "anchor-unit-test",
        "region": "us-east-1",
        "access_key": "unit-access",
        "secret_key": "unit-secret",
        "force_path_style": True,
        "key_prefix": "anchor-unit",
        "signed_url_ttl_seconds": 900,
        "upload_max_mb": 20,
        "avatar_max_mb": 5,
    }
    values.update(overrides)
    return StorageSettingsUpdate(**values)


async def test_storage_settings_roundtrip_hides_secret() -> None:
    async with SessionLocal() as db:
        try:
            after, _ = await save_storage_settings(db, _update(), updated_by=None)
            assert after.configured is True
            assert after.secret_set is True
            assert after.secret_source == "database"
            assert after.signed_url_ttl_seconds == 900
            assert "secret_key" not in after.model_dump()

            config = await get_storage_settings(db)
            assert config.secret_value == "unit-secret"
            assert config.key("avatars/x/avatar") == "anchor-unit/avatars/x/avatar"

            view = await get_storage_settings_view(db)
            assert view.bucket == "anchor-unit-test"
        finally:
            await db.rollback()


async def test_storage_settings_reject_avatar_larger_than_upload() -> None:
    with pytest.raises(ValidationError):
        _update(upload_max_mb=5, avatar_max_mb=10)


async def test_storage_settings_reject_non_http_endpoint() -> None:
    with pytest.raises(ValidationError):
        _update(endpoint="storage.example.com")
