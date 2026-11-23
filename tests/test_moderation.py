"""内容审核链路：本地规则、限额、人工决定、阿里云轮询与签名。

这里不 mock 数据库也不 mock 编排器，只 mock 外部依赖（对象存储、阿里云），
目的是让「提交 → 状态流转 → 写回 app_users」这条真实路径被完整跑一遍。
"""

import base64
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, func, select

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession
from app.models.moderation import (
    ContentReview,
    ModerationAllowlist,
    ModerationCall,
    ModerationKeyword,
)
from app.models.notification import Notification
from app.models.settings import AppSetting
from app.services.moderation import aliyun, orchestrator
from app.services.moderation.keywords import KeywordSpec, evaluate_text, match_keywords
from app.services.moderation.normalize import normalize
from app.services.moderation.settings import (
    ModerationSettingsUpdate,
    get_moderation_settings,
    save_moderation_settings,
)

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture(autouse=True)
async def _clean_moderation() -> AsyncIterator[None]:
    async def wipe() -> None:
        async with SessionLocal() as db:
            await db.execute(delete(AppSetting).where(AppSetting.group_name == "moderation"))
            await db.execute(
                delete(ModerationKeyword).where(ModerationKeyword.source == "custom")
            )
            await db.execute(delete(ModerationAllowlist))
            await db.commit()

    await wipe()
    yield
    await wipe()
    await engine.dispose()


async def _configure(**overrides: object) -> None:
    payload = ModerationSettingsUpdate(**overrides)
    async with SessionLocal() as db:
        await save_moderation_settings(db, payload, updated_by=None)
        await db.commit()


async def _create_user() -> tuple[UUID, dict[str, str]]:
    async with SessionLocal() as db:
        user = AppUser(email=f"moderation-{uuid4().hex}@example.com", display_name="原昵称")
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


@pytest.fixture
async def account() -> AsyncIterator[tuple[UUID, dict[str, str]]]:
    user_id, headers = await _create_user()
    try:
        yield user_id, headers
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AppUser).where(AppUser.id == user_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# 归一化与匹配
# --------------------------------------------------------------------------- #


def test_normalize_folds_fullwidth_and_invisible() -> None:
    # 全角、零宽、间隔号都应该被抹平，否则「巨　·乳」这类写法能绕过。
    assert normalize("巨　·乳") == normalize("巨乳")
    assert normalize("Ｖ\u200bX") == normalize("vx")


def test_gap_match_hits_split_word_but_not_normal_words() -> None:
    specs = [KeywordSpec.build("巨乳", gap=2), KeywordSpec.build("色情", gap=0)]

    hits, _ = match_keywords(normalize("巨大的乳"), specs)
    assert [hit.word for hit in hits] == ["巨乳"]
    assert hits[0].mode == "gap"

    # gap=0 的词必须不误伤「色彩情况」
    hits, _ = match_keywords(normalize("色彩情况"), specs)
    assert hits == []


def test_allowlist_exempts_covered_hits() -> None:
    specs = [KeywordSpec.build("乳", gap=0)]
    hits, skipped = match_keywords(normalize("乳胶枕"), specs, allowlist=["乳胶"])
    assert hits == []
    assert skipped == ["乳"]


def test_rules_catch_phone_and_url() -> None:
    specs: list[KeywordSpec] = []
    assert evaluate_text("加我13800138000", specs).verdict == "block"
    assert evaluate_text("www.example.com", specs).verdict == "block"
    assert evaluate_text("认真工作", specs).verdict == "pass"


# --------------------------------------------------------------------------- #
# 提交链路
# --------------------------------------------------------------------------- #


async def test_keyword_hit_rejects_without_creating_review(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    user_id, headers = account
    await _configure()
    async with SessionLocal() as db:
        db.add(
            ModerationKeyword(
                word="巨乳",
                normalized=normalize("巨乳"),
                category="porn",
                level="block",
                gap=2,
                source="custom",
            )
        )
        await db.commit()

    response = await client.patch(
        "/api/app/profile", json={"display_name": "巨大的乳"}, headers=headers
    )
    assert response.status_code == 422
    assert "违规" in response.json()["detail"]

    async with SessionLocal() as db:
        assert (
            await db.execute(select(func.count(ContentReview.id)))
        ).scalar_one() == 0
        # 本地拦截不花钱也不占额度，但要给用户一条通知
        notes = (
            await db.execute(select(Notification).where(Notification.app_user_id == user_id))
        ).scalars().all()
        assert [note.kind for note in notes] == ["content_moderation"]


async def test_name_pending_keeps_old_value(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    user_id, headers = account
    await _configure()  # 三步全开，但阿里云还没配 AK → 直接进人工

    response = await client.patch(
        "/api/app/profile", json={"display_name": "新昵称"}, headers=headers
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["user"]["display_name"] == "原昵称"
    assert payload["pending_reviews"][0]["stage"] == "manual"

    async with SessionLocal() as db:
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        assert review.status == "pending"
        assert review.payload == {"text": "新昵称"}
        user = await db.get(AppUser, user_id)
        assert user.display_name == "原昵称"


async def test_manual_approve_applies_new_name(account: tuple[UUID, dict[str, str]]) -> None:
    user_id, _ = account
    await _configure(enabled=True, keyword_enabled=True, aliyun_enabled=False,
                     manual_enabled=True)

    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        config = await get_moderation_settings(db)
        await orchestrator.submit_display_name(
            db, user=user, new_name="人工通过", ip="1.1.1.1", config=config
        )
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        await orchestrator.decide_manual(
            db,
            review=review,
            approved=True,
            reason="没问题",
            reviewer_id=uuid4(),
            config=config,
        )

    async with SessionLocal() as db:
        refreshed = await db.get(AppUser, user_id)
        assert refreshed.display_name == "人工通过"
        assert refreshed.display_name_updated_at is not None


async def test_avatar_monthly_limit_blocks_fourth_upload(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    await _configure(avatar_monthly_limit=3, aliyun_enabled=False, manual_enabled=False)
    headers = account[1]
    files = {"file": ("a.png", PNG_1PX, "image/png")}

    for _ in range(3):
        response = await client.post("/api/app/profile/avatar", files=files, headers=headers)
        assert response.status_code == 200

    response = await client.post("/api/app/profile/avatar", files=files, headers=headers)
    assert response.status_code == 429
    assert "本月头像" in response.json()["detail"]


async def test_avatar_applies_immediately_when_stages_off(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    await _configure(avatar_monthly_limit=3, aliyun_enabled=False, manual_enabled=False)
    user_id, headers = account
    response = await client.post(
        "/api/app/profile/avatar",
        files={"file": ("a.png", PNG_1PX, "image/png")},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["user"]["avatar_url"]

    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        assert user.avatar_version and len(user.avatar_version) == 32
        # 阶段全关也要建单：月度计次以「建单」为准，否则限额统计不到
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        assert review.status == "approved"


async def test_disabled_moderation_writes_through(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    await _configure(enabled=False)
    user_id, headers = account
    response = await client.patch(
        "/api/app/profile", json={"display_name": "直接生效"}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["user"]["display_name"] == "直接生效"
    async with SessionLocal() as db:
        assert (
            await db.execute(select(func.count(ContentReview.id)))
        ).scalar_one() == 0


# --------------------------------------------------------------------------- #
# 阿里云
# --------------------------------------------------------------------------- #


def test_signature_is_deterministic_and_well_formed() -> None:
    kwargs = {
        "access_key_id": "AKID",
        "access_key_secret": "SECRET",
        "action": aliyun.SUBMIT_ACTION,
        "endpoint": "green-cip.cn-shanghai.aliyuncs.com",
        "body": {"Service": "profile_text_image_detection", "ServiceParameters": "{}"},
        "nonce": "abc123",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    url, headers, payload = aliyun.sign_request(**kwargs)
    _, headers_again, _ = aliyun.sign_request(**kwargs)

    assert url == "https://green-cip.cn-shanghai.aliyuncs.com/"
    assert payload == b"Service=profile_text_image_detection&ServiceParameters=%7B%7D"
    assert headers["authorization"].startswith("ACS3-HMAC-SHA256 Credential=AKID,")
    assert "SignedHeaders=content-type;host;x-acs-action" in headers["authorization"]
    # 同样输入必须得到同样签名，否则线上排障没法复现
    assert headers["authorization"] == headers_again["authorization"]


def test_cost_uses_image_count_and_text_units() -> None:
    config = aliyun.ModerationSettings()
    assert aliyun.estimate_cost_micros(image_count=1, text_chars=0, config=config) == 4500
    # 1001 字算 2 个单位
    assert (
        aliyun.estimate_cost_micros(image_count=1, text_chars=1001, config=config)
        == 4500 + 2 * 2000
    )


async def test_poll_approves_and_records_zero_cost_call(
    account: tuple[UUID, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = account
    await _configure(
        aliyun_enabled=True,
        manual_enabled=False,
        aliyun_access_key_id="AKID",
        aliyun_access_key_secret="SECRET",
        aliyun_result_delay_seconds=5,
    )

    async def fake_submit(config, *, text, image_urls, data_id=None):
        return aliyun.SubmitResult(req_id="REQ-1", request_id="RID-1", raw={}), 120

    async def fake_fetch(config, req_id):
        return (
            aliyun.ModerationResult(req_id=req_id, risk_level="none", raw={}),
            60,
        )

    monkeypatch.setattr(aliyun, "submit", fake_submit)
    monkeypatch.setattr(aliyun, "fetch_result", fake_fetch)

    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        config = await get_moderation_settings(db)
        outcome = await orchestrator.submit_display_name(
            db, user=user, new_name="阿里云通过", ip=None, config=config
        )
        assert outcome.status == "pending"
        assert outcome.stage == "aliyun"

        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        review.created_at = datetime.now(UTC) - timedelta(seconds=60)
        await db.commit()

        handled = await orchestrator.poll_pending(db, config)
        assert handled == 1

    async with SessionLocal() as db:
        refreshed = await db.get(AppUser, user_id)
        assert refreshed.display_name == "阿里云通过"
        calls = (
            await db.execute(
                select(ModerationCall)
                .where(ModerationCall.app_user_id == user_id)
                .order_by(ModerationCall.created_at)
            )
        ).scalars().all()
        # 提交计费、查询不计费：查询免费是官方明确说明的
        assert [(call.api, call.billed) for call in calls] == [
            (aliyun.SUBMIT_ACTION, True),
            (aliyun.RESULT_ACTION, False),
        ]
        assert calls[0].cost_micros > 0
        assert calls[1].cost_micros == 0


async def test_poll_blocks_on_high_risk(
    account: tuple[UUID, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = account
    await _configure(
        manual_enabled=True,
        aliyun_access_key_id="AKID",
        aliyun_access_key_secret="SECRET",
        aliyun_result_delay_seconds=5,
    )

    async def fake_submit(config, *, text, image_urls, data_id=None):
        return aliyun.SubmitResult(req_id="REQ-2", request_id="RID-2", raw={}), 100

    async def fake_fetch(config, req_id):
        return (
            aliyun.ModerationResult(
                req_id=req_id,
                risk_level="high",
                labels=(aliyun.RiskLabel(label="sexual_content"),),
                raw={},
            ),
            50,
        )

    monkeypatch.setattr(aliyun, "submit", fake_submit)
    monkeypatch.setattr(aliyun, "fetch_result", fake_fetch)

    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        config = await get_moderation_settings(db)
        await orchestrator.submit_display_name(
            db, user=user, new_name="违规昵称", ip=None, config=config
        )
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        review.created_at = datetime.now(UTC) - timedelta(seconds=60)
        await db.commit()
        await orchestrator.poll_pending(db, config)

    async with SessionLocal() as db:
        refreshed = await db.get(AppUser, user_id)
        assert refreshed.display_name == "原昵称"
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        assert review.status == "rejected"


async def test_name_change_degrades_when_storage_unavailable(
    account: tuple[UUID, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """对象存储不可用时改名不能 500：降级转人工，昵称保持旧值。"""
    user_id, _ = account
    await _configure(
        manual_enabled=True,
        aliyun_access_key_id="AKID",
        aliyun_access_key_secret="SECRET",
    )

    from fastapi import HTTPException, status as http_status

    def broken(_session):
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail="对象存储未配置"
        )

    monkeypatch.setattr(
        "app.services.storage_settings.get_storage_settings", broken
    )

    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        config = await get_moderation_settings(db)
        outcome = await orchestrator.submit_display_name(
            db, user=user, new_name="没图也能改名", ip=None, config=config
        )
        assert outcome.status == "pending"
        assert outcome.stage == "manual"
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
        assert review.aliyun_result == {"skipped": "image_unavailable"}
