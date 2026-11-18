import base64
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
JPEG_STUB = b"\xff\xd8\xff\xe0" + b"\x00" * 32


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


async def _create_user() -> tuple[UUID, dict[str, str]]:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"avatar-test-{uuid4().hex}@example.com",
            display_name="Avatar Tester",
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


async def test_upload_avatar_requires_auth(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/app/profile/avatar",
        files={"file": ("avatar.png", PNG_1PX, "image/png")},
    )
    assert response.status_code == 401


async def test_upload_and_fetch_avatar(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    user_id, headers = account

    response = await client.post(
        "/api/app/profile/avatar",
        headers=headers,
        files={"file": ("avatar.png", PNG_1PX, "image/png")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    url = body["user"]["avatar_url"]
    assert url is not None
    assert url.startswith(f"/api/app/avatars/{user_id}?v=")

    image = await client.get(url)
    assert image.status_code == 307
    location = image.headers["location"]
    assert location.startswith("https://signed.example/")
    assert f"anchor-test/avatars/{user_id}/avatar" in location
    assert image.headers["cache-control"] == "private, max-age=60"
    assert image.headers["x-content-type-options"] == "nosniff"

    key = f"anchor-test/avatars/{user_id}/avatar"
    assert fake_object_storage[("anchor-test", key)] == (PNG_1PX, "image/png")


async def test_replace_avatar_keeps_single_object(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    user_id, headers = account

    first = await client.post(
        "/api/app/profile/avatar",
        headers=headers,
        files={"file": ("avatar.png", PNG_1PX, "image/png")},
    )
    assert first.status_code == 200
    first_url = first.json()["user"]["avatar_url"]
    first_version = first_url.rsplit("v=", 1)[1]

    second = await client.post(
        "/api/app/profile/avatar",
        headers=headers,
        files={"file": ("avatar.jpg", JPEG_STUB, "image/jpeg")},
    )
    assert second.status_code == 200, second.text
    second_url = second.json()["user"]["avatar_url"]
    assert second_url.rsplit("v=", 1)[1] != first_version

    key = f"anchor-test/avatars/{user_id}/avatar"
    assert fake_object_storage[("anchor-test", key)] == (JPEG_STUB, "image/jpeg")
    assert len(fake_object_storage) == 1

    image = await client.get(second_url)
    assert image.status_code == 307
    assert f"anchor-test/avatars/{user_id}/avatar" in image.headers["location"]


async def test_upload_rejects_non_image(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
) -> None:
    _, headers = account
    response = await client.post(
        "/api/app/profile/avatar",
        headers=headers,
        files={"file": ("avatar.txt", b"not an image", "text/plain")},
    )
    assert response.status_code == 415
    assert "JPG" in response.json()["detail"]


async def test_avatar_missing_returns_404(client: httpx.AsyncClient) -> None:
    user_id, _ = await _create_user()
    try:
        response = await client.get(f"/api/app/avatars/{user_id}")
        assert response.status_code == 404

        response = await client.get(f"/api/app/avatars/{uuid4()}")
        assert response.status_code == 404
    finally:
        await _delete_user(user_id)
