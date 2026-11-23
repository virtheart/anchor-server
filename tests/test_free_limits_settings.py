import pytest
from sqlalchemy import delete

from app.core.db import SessionLocal, engine
from app.models.settings import AppSetting
from app.services import free_limits_settings
from app.services.free_limits_settings import (
    ACTIVE_REMINDER_LIMIT_KEY,
    FreeLimitsSettingsUpdate,
    get_free_limits_settings,
    save_free_limits_settings,
)


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> None:
    yield
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _clean_setting() -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppSetting).where(AppSetting.key == ACTIVE_REMINDER_LIMIT_KEY))
        await db.commit()
    yield
    async with SessionLocal() as db:
        await db.execute(delete(AppSetting).where(AppSetting.key == ACTIVE_REMINDER_LIMIT_KEY))
        await db.commit()


async def test_default_limit_is_twelve() -> None:
    async with SessionLocal() as db:
        config = await get_free_limits_settings(db)
    assert config.active_reminder_limit == 12


async def test_limit_can_be_changed_in_database() -> None:
    async with SessionLocal() as db:
        before = await get_free_limits_settings(db)
        assert before.active_reminder_limit == 12
        after, previous = await save_free_limits_settings(
            db,
            FreeLimitsSettingsUpdate(active_reminder_limit=24),
            updated_by=None,
        )
        await db.commit()
    assert after.active_reminder_limit == 24
    assert after.source == "database"
    assert previous.active_reminder_limit == 12

    async with SessionLocal() as db:
        assert (await get_free_limits_settings(db)).active_reminder_limit == 24


async def test_invalid_stored_value_falls_back_to_default() -> None:
    async with SessionLocal() as db:
        db.add(
            AppSetting(
                key=ACTIVE_REMINDER_LIMIT_KEY,
                group_name=free_limits_settings.FREE_LIMITS_GROUP,
                value="not-a-number",
            )
        )
        await db.commit()
    async with SessionLocal() as db:
        assert (await get_free_limits_settings(db)).active_reminder_limit == 12
