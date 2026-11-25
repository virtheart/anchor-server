import pytest
from pydantic import ValidationError

from app.api.admin.push_settings import PushTestIn
from app.core.db import SessionLocal
from app.services.getui_settings import (
    GetuiSettingsUpdate,
    get_getui_settings,
    get_getui_settings_view,
    save_getui_settings,
)


def _update(**overrides: object) -> GetuiSettingsUpdate:
    values: dict[str, object] = {
        "enabled": True,
        "app_id": "app-id",
        "app_key": "app-key",
        "app_secret": "unit-app-secret",
        "master_secret": "unit-master-secret",
        "xiaomi_channel_id": "167666",
        "xiaomi_collaboration_channel_id": "167667",
        "oppo_channel_id": "oppo-channel",
        "oppo_category": "IM",
        "oppo_notify_level": 2,
        "vivo_category": "IM",
    }
    values.update(overrides)
    return GetuiSettingsUpdate.model_validate(values)


async def test_getui_settings_roundtrip_preserves_vendor_fields_and_hides_secrets() -> None:
    async with SessionLocal() as db:
        after, _ = await save_getui_settings(db, _update(), updated_by=None)
        view = await get_getui_settings_view(db)
        config = await get_getui_settings(db)

        assert after.xiaomi_channel_id == "167666"
        assert after.xiaomi_collaboration_channel_id == "167667"
        assert after.oppo_channel_id == "oppo-channel"
        assert after.oppo_category == "IM"
        assert after.oppo_notify_level == 2
        assert after.vivo_category == "IM"
        assert after.configured is True
        assert after.app_secret_set is True
        assert after.master_secret_set is True
        assert "unit-app-secret" not in after.model_dump_json()
        assert "unit-master-secret" not in after.model_dump_json()
        assert config.app_secret == "unit-app-secret"
        assert config.master_secret == "unit-master-secret"
        assert view.xiaomi_collaboration_channel_id == "167667"
        await db.rollback()


def test_getui_settings_normalize_vendor_fields_and_validate_notify_level() -> None:
    update = _update(
        xiaomi_channel_id="  ",
        xiaomi_collaboration_channel_id=" 167667 ",
        oppo_channel_id=" oppo-channel ",
        oppo_category=" im ",
        vivo_category="  ",
        oppo_notify_level=16,
    )

    assert update.xiaomi_channel_id is None
    assert update.xiaomi_collaboration_channel_id == "167667"
    assert update.oppo_channel_id == "oppo-channel"
    assert update.oppo_category == "IM"
    assert update.vivo_category is None
    assert update.oppo_notify_level == 16
    with pytest.raises(ValidationError):
        _update(oppo_notify_level=3)


def test_push_test_kind_defaults_and_accepts_collaboration() -> None:
    assert GetuiSettingsUpdate(enabled=False, app_id="", app_key="").oppo_notify_level == 1
    assert PushTestIn(cid="cid-123456").kind == "task_reminder"
    assert PushTestIn(cid="cid-123456", kind="comment_added").kind == "comment_added"
    with pytest.raises(ValidationError):
        PushTestIn(cid="cid-123456", kind="announcement")
