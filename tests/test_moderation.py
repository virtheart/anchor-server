"""内容审核链路：本地规则、限额、人工决定、阿里云轮询与签名。

这里不 mock 数据库也不 mock 编排器，只 mock 外部依赖（对象存储、阿里云），
目的是让「提交 → 状态流转 → 写回 app_users」这条真实路径被完整跑一遍。
"""

import base64
import json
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
    # 词库可能已经导入了真实词表，这里用一次性词条，避免撞上已有的唯一约束。
    word = f"测试违禁词{uuid4().hex[:6]}"
    async with SessionLocal() as db:
        db.add(
            ModerationKeyword(
                word=word,
                normalized=normalize(word),
                category="porn",
                level="block",
                gap=2,
                source="custom",
            )
        )
        await db.commit()

    try:
        response = await client.patch(
            "/api/app/profile", json={"display_name": word}, headers=headers
        )
        assert response.status_code == 422
        assert "违规" in response.json()["detail"]

        async with SessionLocal() as db:
            assert (
                await db.execute(select(func.count(ContentReview.id)))
            ).scalar_one() == 0
            # 本地拦截不花钱也不占额度，但要给用户一条通知
            notes = (
                await db.execute(
                    select(Notification).where(Notification.app_user_id == user_id)
                )
            ).scalars().all()
            assert [note.kind for note in notes] == ["content_moderation"]
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(ModerationKeyword).where(
                    ModerationKeyword.normalized == normalize(word)
                )
            )
            await db.commit()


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


async def test_manual_approve_notifies_user(account: tuple[UUID, dict[str, str]]) -> None:
    """通过也要通知：客户端在审核期间一直显示旧值，不告诉用户就永远不知道生效了。"""
    user_id, _ = account
    await _configure(
        enabled=True, keyword_enabled=True, aliyun_enabled=False, manual_enabled=True
    )

    async with SessionLocal() as db:
        user = await db.get(AppUser, user_id)
        config = await get_moderation_settings(db)
        await orchestrator.submit_display_name(
            db, user=user, new_name="通过昵称", ip="1.1.1.1", config=config
        )
        review = (
            await db.execute(
                select(ContentReview).where(ContentReview.app_user_id == user_id)
            )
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
        notes = (
            await db.execute(
                select(Notification).where(Notification.app_user_id == user_id)
            )
        ).scalars().all()
        note = next(item for item in notes if item.kind == "content_moderation")
        assert note.data["result"] == "approved"
        assert note.data["target"] == "display_name"
        assert "通过昵称" in note.body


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


class _FakeBody:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def to_map(self) -> dict:
        return self._payload


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.body = _FakeBody(payload)
        self.status_code = status_code


class _FakeClient:
    """只实现被调用的两个 async 方法，用来验证「我们怎么用 SDK」。"""

    def __init__(self, submit_payload=None, result_payload=None, raises=None) -> None:
        self._submit_payload = submit_payload
        self._result_payload = result_payload
        self._raises = raises
        self.submit_request = None
        self.result_request = None

    async def multimodal_async_moderation_async(self, request):
        self.submit_request = request
        if self._raises:
            raise self._raises
        return _FakeResponse(self._submit_payload)

    async def describe_multimodal_moderation_result_async(self, request):
        self.result_request = request
        if self._raises:
            raise self._raises
        return _FakeResponse(self._result_payload)


async def test_submit_goes_through_sdk_and_parses_req_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交必须走官方 SDK，且 service / serviceParameters 与文档一致。"""
    fake = _FakeClient(submit_payload={"Code": 200, "Data": {"ReqId": "REQ-9"}})
    monkeypatch.setattr(aliyun, "build_client", lambda _config: fake)

    result, latency = await aliyun.submit(
        aliyun.ModerationSettings(), text="小安", image_urls=["https://cdn/a.png"]
    )

    assert result.req_id == "REQ-9"
    assert latency >= 0
    assert fake.submit_request.service == "profile_text_image_detection"
    params = json.loads(fake.submit_request.service_parameters)
    assert params["mainData"]["mainContent"] == "小安"
    assert params["mainData"]["mainImages"] == [{"imageUrl": "https://cdn/a.png"}]


async def test_result_query_uses_sdk_and_reads_pascal_case_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeClient(
        result_payload={
            "Code": 200,
            "RequestId": "RID-9",
            "Data": {
                "ReqId": "REQ-9",
                "RiskLevel": "high",
                "MainData": {"Results": [{"Label": "sexual_suggestive"}]},
            },
        }
    )
    monkeypatch.setattr(aliyun, "build_client", lambda _config: fake)

    result, _ = await aliyun.fetch_result(aliyun.ModerationSettings(), "REQ-9")

    assert fake.result_request.req_id == "REQ-9"
    assert result.risk_level == "high"
    assert [label.label for label in result.labels] == ["sexual_suggestive"]


async def test_sdk_exception_becomes_retryable_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SDK 抛错绝不能变成「审核通过」，必须向上抛且标记可重试。"""
    fake = _FakeClient(raises=RuntimeError("connect timeout"))
    monkeypatch.setattr(aliyun, "build_client", lambda _config: fake)

    with pytest.raises(aliyun.AliyunModerationError) as excinfo:
        await aliyun.submit(
            aliyun.ModerationSettings(), text="小安", image_urls=[]
        )
    assert excinfo.value.retryable is True


def test_cost_uses_image_count_and_text_units() -> None:
    config = aliyun.ModerationSettings()
    assert aliyun.estimate_cost_micros(image_count=1, text_chars=0, config=config) == 4500
    # 1001 字算 2 个单位
    assert (
        aliyun.estimate_cost_micros(image_count=1, text_chars=1001, config=config)
        == 4500 + 2 * 2000
    )


async def test_result_parses_documented_singular_result_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """官方返回结构是 `MainData.Result`（单数）。

    这条用例盯一个真实踩过的坑：字段名写成 `Results` 时 RiskLevel 仍然正常，
    但命中标签会静默变成空数组，后台队列就只能看到「高风险」却不知道为什么。
    """
    payload = {
        "RequestId": "RID-1",
        "Code": 200,
        "Data": {
            "ReqId": "REQ-1",
            "RiskLevel": "high",
            "MainData": {
                "Result": [
                    {"Label": "sexual_suggestive", "Description": "性暗示"},
                    {"Label": "nonLabel", "Description": "未检测到违规"},
                ]
            },
            "Usage": {"Total_tokens": 1039},
        },
    }

    async def fake_invoke(_config, _action, _params):
        return payload, 88

    monkeypatch.setattr(aliyun, "_invoke", fake_invoke)
    result, latency = await aliyun.fetch_result(aliyun.ModerationSettings(), "REQ-1")

    assert latency == 88
    assert result.risk_level == "high"
    assert [label.label for label in result.labels] == [
        "sexual_suggestive",
        "nonLabel",
    ]
    assert result.labels[0].description == "性暗示"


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

    from fastapi import HTTPException
    from fastapi import status as http_status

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


def test_probe_error_is_not_mistaken_for_auth_failure() -> None:
    """「测试连接」不能把参数错误报成鉴权失败。

    真实踩过的坑：阿里云对非法 reqId 返回 `parameter invalid(reqId)`，
    旧实现只按子串 `invalid` 判断，于是 AK 明明正确也提示「鉴权失败」。
    能走到参数校验说明签名已经通过，这恰恰是鉴权成功的证据。
    """
    from app.api.admin.moderation import _classify_probe_error

    assert _classify_probe_error("parameter invalid(reqId)") == "parameter"
    assert _classify_probe_error("InvalidParameter: reqId is mandatory") == "parameter"
    assert _classify_probe_error("SignatureDoesNotMatch") == "auth"
    assert _classify_probe_error("InvalidAccessKeyId.NotFound") == "auth"
    assert _classify_probe_error("Forbidden.RAM") == "auth"
    # 服务未开通也带 Forbidden，不能混成 AK 问题
    assert _classify_probe_error("Forbidden.ServiceNotOpen") == "service"
    assert _classify_probe_error("Service not activated") == "service"
    assert _classify_probe_error("task not exist") == "other"


# --------------------------------------------------------------------------- #
# 后台队列：阶段快照与按用户过滤
# --------------------------------------------------------------------------- #


async def test_review_keeps_keyword_stage_snapshot(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    """本地规则这一步的结果要落库，否则后台只看得到阿里云和人工两步。"""
    user_id, headers = account
    await _configure(aliyun_enabled=False, manual_enabled=True)
    # 用生僻词，避免和已导入的 6 万条词库撞唯一索引。
    word = "龘靐"
    async with SessionLocal() as db:
        db.add(
            ModerationKeyword(
                word=word,
                normalized=normalize(word),
                category="custom",
                level="review",
                gap=2,
                source="custom",
            )
        )
        await db.commit()

    response = await client.patch(
        "/api/app/profile", json={"display_name": "龘的靐"}, headers=headers
    )
    assert response.status_code == 200

    async with SessionLocal() as db:
        review = (
            await db.execute(select(ContentReview).where(ContentReview.app_user_id == user_id))
        ).scalars().one()
    snapshot = review.keyword_result or {}
    assert snapshot["verdict"] == "review"
    assert snapshot["hits"][0]["word"] == word
    assert snapshot["hits"][0]["mode"] == "gap"


async def test_review_queue_filters_by_user(
    client: httpx.AsyncClient, account: tuple[UUID, dict[str, str]]
) -> None:
    """用户详情要按用户拉审核历史，队列接口必须支持 app_user_id。"""
    from app.api.admin import moderation as moderation_api
    from app.core.config import settings
    from app.core.security import (
        generate_csrf_token,
        generate_session_token,
        hash_password,
        hash_session_token,
    )
    from app.models.admin import AdminSession, AdminUser

    user_id, _headers = account
    other_id, _other_headers = await _create_user()
    await _configure(aliyun_enabled=False, manual_enabled=True)

    async with SessionLocal() as db:
        for target_user, text in ((user_id, "新昵称甲"), (other_id, "新昵称乙")):
            db.add(
                ContentReview(
                    app_user_id=target_user,
                    target="display_name",
                    status="pending",
                    stage="manual",
                    payload={"text": text},
                    baseline={"text": "原昵称"},
                )
            )
        token = generate_session_token()
        csrf = generate_csrf_token()
        admin_user = AdminUser(
            email=f"moderation-admin-{uuid4().hex}@example.com",
            password_hash=hash_password("AdminTestPass!2026"),
            display_name="审核管理员",
            role="moderator",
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
        admin_id = admin_user.id

    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf)
    try:
        response = await client.get(
            "/api/admin/moderation/reviews",
            params={"status": "all", "app_user_id": str(user_id)},
        )
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert [item["app_user_id"] for item in items] == [str(user_id)]
        assert items[0]["keyword_result"] is None  # 这条是直接造的数据，没跑规则
    finally:
        async with SessionLocal() as db:
            from sqlalchemy import delete as sql_delete

            await db.execute(sql_delete(ContentReview).where(ContentReview.app_user_id == other_id))
            await db.execute(sql_delete(AppUser).where(AppUser.id == other_id))
            await db.execute(sql_delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()
    assert moderation_api.REVIEW_ROLES  # 防止未使用导入被 lint 清掉
