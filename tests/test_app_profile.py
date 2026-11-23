import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, time, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserProfile, AppUserSession


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


async def _create_user(*, with_profile: bool = True) -> tuple[UUID, dict[str, str]]:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"profile-test-{uuid4().hex}@example.com",
            display_name="Profile Tester",
        )
        db.add(user)
        await db.flush()
        if with_profile:
            db.add(
                AppUserProfile(
                    app_user_id=user.id,
                    age=28,
                    gender="other",
                    focus_areas=["work"],
                    work_start=time(9),
                    work_end=time(18),
                    energy_peak="morning",
                    timezone="Asia/Shanghai",
                    notifications_opt_in=True,
                    task_reminders_enabled=True,
                    onboarding_completed_at=datetime.now(UTC),
                )
            )
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return user.id, {"Authorization": f"Bearer {token}"}


async def _delete_user(user_id: UUID) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user_id))
        await db.commit()


@pytest.fixture
async def account() -> AsyncIterator[tuple[UUID, dict[str, str]]]:
    created = await _create_user()
    try:
        yield created
    finally:
        await _delete_user(created[0])


async def test_patch_profile_requires_auth(client: httpx.AsyncClient) -> None:
    response = await client.patch("/api/app/profile", json={"work_start": "10:00"})
    assert response.status_code == 401


async def test_patch_profile_requires_onboarding(client: httpx.AsyncClient) -> None:
    user_id, headers = await _create_user(with_profile=False)
    try:
        response = await client.patch(
            "/api/app/profile", headers=headers, json={"work_start": "10:00"}
        )
        assert response.status_code == 409
    finally:
        await _delete_user(user_id)


async def test_patch_profile_updates_work_hours(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    _, headers = account
    response = await client.patch(
        "/api/app/profile",
        headers=headers,
        json={"work_start": "10:30", "work_end": "19:30"},
    )
    assert response.status_code == 200, response.text
    profile = response.json()["profile"]
    assert profile["work_start"] == "10:30"
    assert profile["work_end"] == "19:30"

    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["profile"]["work_start"] == "10:30"
    assert me.json()["profile"]["work_end"] == "19:30"


async def test_patch_profile_updates_timezone_and_energy_peak(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    _, headers = account
    response = await client.patch(
        "/api/app/profile",
        headers=headers,
        json={"timezone": "Asia/Tokyo", "energy_peak": "evening"},
    )
    assert response.status_code == 200, response.text
    profile = response.json()["profile"]
    assert profile["timezone"] == "Asia/Tokyo"
    assert profile["energy_peak"] == "evening"

    response = await client.patch(
        "/api/app/profile", headers=headers, json={"timezone": "Not/AZone"}
    )
    assert response.status_code == 422


async def test_patch_profile_rejects_invalid_work_hours(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    _, headers = account
    response = await client.patch(
        "/api/app/profile",
        headers=headers,
        json={"work_start": "18:00", "work_end": "09:00"},
    )
    assert response.status_code == 422
    assert "下班时间" in response.text

    # 只改结束时间也要和已保存的开始时间比较。
    response = await client.patch(
        "/api/app/profile", headers=headers, json={"work_end": "08:00"}
    )
    assert response.status_code == 422


async def test_patch_profile_rejects_empty_and_duplicate_focus_areas(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    _, headers = account
    response = await client.patch("/api/app/profile", headers=headers, json={})
    assert response.status_code == 422

    response = await client.patch(
        "/api/app/profile",
        headers=headers,
        json={"focus_areas": ["work", "work"]},
    )
    assert response.status_code == 422


async def test_patch_profile_updates_display_name(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    moderation_off: None,
) -> None:
    _, headers = account
    response = await client.patch(
        "/api/app/profile", headers=headers, json={"display_name": "  新昵称  "}
    )
    assert response.status_code == 200, response.text
    assert response.json()["user"]["display_name"] == "新昵称"

    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["user"]["display_name"] == "新昵称"

    # 只有空白字符等同于空昵称。
    too_short = await client.patch(
        "/api/app/profile", headers=headers, json={"display_name": "   "}
    )
    assert too_short.status_code == 422

    too_long = await client.patch(
        "/api/app/profile", headers=headers, json={"display_name": "名" * 25}
    )
    assert too_long.status_code == 422


async def test_patch_display_name_allowed_before_onboarding(
    client: httpx.AsyncClient,
    moderation_off: None,
) -> None:
    user_id, headers = await _create_user(with_profile=False)
    try:
        response = await client.patch(
            "/api/app/profile", headers=headers, json={"display_name": "还没引导"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["user"]["display_name"] == "还没引导"

        # 混着档案字段仍然要求先完成引导。
        response = await client.patch(
            "/api/app/profile",
            headers=headers,
            json={"display_name": "还没引导", "work_start": "10:00"},
        )
        assert response.status_code == 409
    finally:
        await _delete_user(user_id)
