"""词库分类、批量导入与官方保留词。

重点验证三件事：重复的词不会入库、无效词被丢弃、官方保留词不会被别的分类
「抢走」变成只转人工。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.security import generate_csrf_token, generate_session_token, hash_session_token
from app.models.admin import AdminSession, AdminUser
from app.models.moderation import ModerationKeyword
from app.services.moderation.importer import import_words, split_lines
from app.services.moderation.normalize import normalize
from app.services.moderation.seed import ensure_builtin_keywords


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[str]:
    """superadmin 会话，返回 CSRF token。"""
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        admin_user = AdminUser(
            email=f"kw-admin-{uuid4().hex}@example.com",
            password_hash="x",
            display_name="Kw Admin",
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
        admin_id: UUID = admin_user.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield csrf_token
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


async def _drop_words(words: list[str]) -> None:
    async with SessionLocal() as db:
        await db.execute(
            delete(ModerationKeyword).where(
                ModerationKeyword.normalized.in_([normalize(word) for word in words])
            )
        )
        await db.commit()


def test_split_lines_ignores_blanks_and_comments() -> None:
    assert split_lines("甲\n\n# 分组标题\n乙 \n") == ["甲", "乙"]


async def test_import_skips_duplicates_and_invalid() -> None:
    tag = uuid4().hex[:6]
    words = [
        f"测试词{tag}甲",
        f"测试词{tag}甲",  # 批内重复
        "单",  # 单字
        "https://bad.example.com/path?q=1",  # 只留主机名
        "x" * 80,  # 超长
    ]
    try:
        async with SessionLocal() as db:
            result = await import_words(db, category="custom", words=words)
            await db.commit()
        assert result.total == 5
        assert result.created == 2
        assert result.duplicated == 1
        assert result.invalid == 2

        # 幂等：同一批再来一次全部算重复
        async with SessionLocal() as db:
            again = await import_words(db, category="custom", words=words)
            await db.commit()
        assert again.created == 0
        assert again.duplicated == 3
    finally:
        await _drop_words([f"测试词{tag}甲", "bad.example.com"])


async def test_import_api_reports_counts(
    client: httpx.AsyncClient, admin: str
) -> None:
    tag = uuid4().hex[:6]
    payload = {
        "category": "porn",
        "text": f"测试词{tag}乙\n测试词{tag}乙\n测试词{tag}丙\n単",
        "level": "block",
        "gap": 0,
    }
    try:
        response = await client.post(
            "/api/admin/moderation/keywords/import",
            json=payload,
            headers={"x-csrf-token": admin},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["label"] == "色情内容检测"
        assert body["created"] == 2
        assert body["duplicated"] == 1
        assert body["invalid"] == 1
    finally:
        await _drop_words([f"测试词{tag}乙", f"测试词{tag}丙"])


async def test_import_rejects_unknown_category(
    client: httpx.AsyncClient, admin: str
) -> None:
    response = await client.post(
        "/api/admin/moderation/keywords/import",
        json={"category": "nope", "text": "测试词"},
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 400
    assert "未知分类" in response.json()["detail"]


async def test_categories_endpoint_covers_all_groups(
    client: httpx.AsyncClient, admin: str
) -> None:
    response = await client.get("/api/admin/moderation/keywords/categories")
    assert response.status_code == 200
    infos = {item["value"]: item for item in response.json()}
    for value in (
        "porn",
        "politics",
        "illegal",
        "violence",
        "unhealthy",
        "ad",
        "religion",
        "official",
    ):
        assert value in infos
    assert infos["official"]["label"] == "官方保留"


async def test_official_words_win_over_other_categories() -> None:
    """通用词库先把「官方」收成 review 时，启动同步要把它拉回 official/block。"""
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(ModerationKeyword).where(
                    ModerationKeyword.normalized == normalize("HostBox")
                )
            )
        ).scalars().all()
        for row in rows:
            await db.delete(row)
        await db.commit()

        db.add(
            ModerationKeyword(
                word="HostBox",
                normalized=normalize("HostBox"),
                category="unhealthy",
                level="review",
                gap=0,
                source="builtin",
            )
        )
        await db.commit()

        # 必须 await 一个真会话操作，种子函数才会读这批数据
        await ensure_builtin_keywords(db)
        await db.commit()

        row = (
            await db.execute(
                select(ModerationKeyword).where(
                    ModerationKeyword.normalized == normalize("HostBox")
                )
            )
        ).scalars().one()
        assert row.category == "official"
        assert row.level == "block"
