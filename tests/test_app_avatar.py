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
    moderation_off: None,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    user_id, headers = account

    response = await client.post(
        "/api/app/profile/avatar",
        headers=headers,
        files={"file": ("avatar.png", PNG_1PX, "image/png")},
    )
    assert response.status_code == 200, response.text
    url = response.json()["user"]["avatar_url"]
    assert url is not None
    assert url.startswith(f"/api/app/avatars/{user_id}?v=")
    version = url.rsplit("v=", 1)[1]
    # 版本号是 32 位 hex，路由按这个格式校验后再拼 key。
    assert len(version) == 32 and all(c in "0123456789abcdef" for c in version)

    image = await client.get(url)
    assert image.status_code == 200
    assert image.content == PNG_1PX
    assert image.headers["content-type"] == "image/png"
    # 版本化 key 的内容永不改变，用强缓存；换头像只会换 URL 上的 v，不会命中旧缓存。
    assert image.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert image.headers["x-content-type-options"] == "nosniff"

    key = f"anchor-test/avatars/{user_id}/{version}"
    assert fake_object_storage[("anchor-test", key)] == (PNG_1PX, "image/png")


async def test_replace_avatar_keeps_both_versions(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    moderation_off: None,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    """换成新头像后旧对象必须还在 —— 审核期间要能继续对外显示旧图。"""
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
    second_version = second_url.rsplit("v=", 1)[1]
    assert second_version != first_version

    # 两个版本各自独立存在，互不覆盖。
    assert len(fake_object_storage) == 2
    assert (
        fake_object_storage[("anchor-test", f"anchor-test/avatars/{user_id}/{first_version}")][0]
        == PNG_1PX
    )
    assert (
        fake_object_storage[("anchor-test", f"anchor-test/avatars/{user_id}/{second_version}")][0]
        == JPEG_STUB
    )

    # 当前指针指向新版本；旧链接按 v 仍可访问（客户端缓存里的老 URL 不会 404）。
    image = await client.get(second_url)
    assert image.status_code == 200
    assert image.content == JPEG_STUB
    assert image.headers["content-type"] == "image/jpeg"

    stale = await client.get(first_url)
    assert stale.status_code == 200
    assert stale.content == PNG_1PX


async def test_legacy_avatar_key_falls_back(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    """版本化之前的老用户 avatar_version 为空，仍要从老的固定 key 取到头像。"""
    user_id, _ = account
    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        assert user is not None
        user.avatar_url = f"/api/app/avatars/{user_id}?v=abcdef123456"
        user.avatar_version = None
        await db.commit()

    fake_object_storage[("anchor-test", f"anchor-test/avatars/{user_id}/avatar")] = (
        PNG_1PX,
        "image/png",
    )

    # 老链接里的 v 是 12 位随机串，不匹配 32 位 hex，应被忽略而不是 404。
    response = await client.get(f"/api/app/avatars/{user_id}?v=abcdef123456")
    assert response.status_code == 200
    assert response.content == PNG_1PX

    # 不带 v 也一样。
    response = await client.get(f"/api/app/avatars/{user_id}")
    assert response.status_code == 200
    assert response.content == PNG_1PX


async def test_legacy_avatar_snapshot_survives_versioning(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    """审核通过后指针切到新版本，?v=legacy 仍要能取到审核前的老头像。"""
    user_id, _ = account
    new_version = "a" * 32
    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        assert user is not None
        user.avatar_version = new_version
        user.avatar_url = f"/api/app/avatars/{user_id}?v={new_version}"
        await db.commit()

    fake_object_storage[("anchor-test", f"anchor-test/avatars/{user_id}/avatar")] = (
        PNG_1PX,
        "image/png",
    )
    fake_object_storage[("anchor-test", f"anchor-test/avatars/{user_id}/{new_version}")] = (
        JPEG_STUB,
        "image/jpeg",
    )

    old = await client.get(f"/api/app/avatars/{user_id}?v=legacy")
    assert old.status_code == 200
    assert old.content == PNG_1PX
    # 老 key 可能被旧客户端替换，不能按 immutable 强缓存。
    assert old.headers["cache-control"] == "private, max-age=3600"

    current = await client.get(f"/api/app/avatars/{user_id}")
    assert current.status_code == 200
    assert current.content == JPEG_STUB


async def test_versioned_avatar_readable_before_activation(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    """首次上传头像时用户还没有生效头像，后台仍要能预览待审版本。"""
    user_id, _ = account
    pending_version = "b" * 32
    fake_object_storage[("anchor-test", f"anchor-test/avatars/{user_id}/{pending_version}")] = (
        PNG_1PX,
        "image/png",
    )

    pending = await client.get(f"/api/app/avatars/{user_id}?v={pending_version}")
    assert pending.status_code == 200
    assert pending.content == PNG_1PX

    current = await client.get(f"/api/app/avatars/{user_id}")
    assert current.status_code == 404


async def test_malformed_version_is_ignored(
    client: httpx.AsyncClient,
    account: tuple[UUID, dict[str, str]],
    moderation_off: None,
    fake_object_storage: dict[tuple[str, str], tuple[bytes, str]],
) -> None:
    """非法 v（含目录穿越载荷）不能被拼进对象 key。"""
    user_id, headers = account
    uploaded = await client.post(
        "/api/app/profile/avatar",
        headers=headers,
        files={"file": ("avatar.png", PNG_1PX, "image/png")},
    )
    assert uploaded.status_code == 200
    version = uploaded.json()["user"]["avatar_url"].rsplit("v=", 1)[1]

    for bad in ("..%2F..%2Fsecret", "a" * 31, "A" * 32, "z" * 32):
        response = await client.get(f"/api/app/avatars/{user_id}?v={bad}")
        assert response.status_code == 200, bad
        assert response.content == PNG_1PX

    # 只有合法版本号才会被用作 key，存储里没有多出别的对象。
    assert list(fake_object_storage) == [
        ("anchor-test", f"anchor-test/avatars/{user_id}/{version}")
    ]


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
