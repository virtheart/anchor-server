import pytest
from pydantic import SecretStr, ValidationError

from app.core.db import SessionLocal
from app.services import assistant_settings as settings_service
from app.services.assistant_settings import (
    AssistantSettings,
    AssistantSettingsUpdate,
    get_assistant_settings,
    get_assistant_settings_view,
    list_assistant_models,
    save_assistant_settings,
)


def _update(**overrides) -> AssistantSettingsUpdate:
    values = {
        "enabled": True,
        "base_url": "https://ai.example.com/v1",
        "model": "deepseek-chat",
        "timeout_seconds": 45,
        "free_daily_limit": 20,
        "pro_daily_limit": 50,
        "api_key": "unit-ai-key",
    }
    values.update(overrides)
    return AssistantSettingsUpdate(**values)


async def test_assistant_settings_roundtrip_hides_key() -> None:
    async with SessionLocal() as db:
        try:
            after, _ = await save_assistant_settings(db, _update(), updated_by=None)
            assert after.configured is True
            assert after.api_key_set is True
            assert after.api_key_source == "database"
            assert after.base_url == "https://ai.example.com/v1"
            assert after.free_daily_limit == 20
            assert after.pro_daily_limit == 50
            assert "api_key" not in after.model_dump()

            config = await get_assistant_settings(db)
            assert config.secret_value == "unit-ai-key"
            assert config.model == "deepseek-chat"

            view = await get_assistant_settings_view(db)
            assert view.timeout_seconds == 45
        finally:
            await db.rollback()


async def test_assistant_settings_reject_invalid_base_url() -> None:
    with pytest.raises(ValidationError):
        _update(base_url="ai.example.com")


async def test_assistant_settings_reject_pro_limit_below_free() -> None:
    with pytest.raises(ValidationError):
        _update(free_daily_limit=100, pro_daily_limit=90)


def _config(api_key: str = "unit-ai-key") -> AssistantSettings:
    return AssistantSettings(
        base_url="https://ai.example.com/v1",
        model="deepseek-flash",
        api_key=SecretStr(api_key) if api_key else None,
    )


def _patch_models(monkeypatch: pytest.MonkeyPatch, payload: object) -> list[str]:
    calls: list[str] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return payload

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None) -> FakeResponse:
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr(settings_service.httpx, "AsyncClient", FakeClient)
    return calls


async def test_list_assistant_models_parses_dedupes_and_falls_back_to_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_models(
        monkeypatch,
        {
            "data": [
                {"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash"},
                {"id": "deepseek-flash", "name": "重复项"},
                {"id": "deepseek-v4-pro"},
                {"id": "  "},
                "junk",
            ]
        },
    )

    result = await list_assistant_models(_config())

    assert calls == ["https://ai.example.com/v1/models"]
    assert [option.id for option in result.models] == [
        "deepseek-flash",
        "deepseek-v4-pro",
    ]
    assert result.models[0].name == "DeepSeek-V4.1-Flash"
    assert result.models[1].name == "deepseek-v4-pro"


async def test_list_assistant_models_requires_key() -> None:
    with pytest.raises(ValueError, match="API Key"):
        await list_assistant_models(_config(api_key=""))


async def test_list_assistant_models_rejects_empty_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_models(monkeypatch, {"data": []})
    with pytest.raises(ValueError, match="未返回可用模型"):
        await list_assistant_models(_config())
