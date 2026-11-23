"""昵称 / 头像三阶段审核编排。

阶段顺序：本地规则（keyword）→ 阿里云多模态（aliyun）→ 人工（manual）。
每个阶段都能在后台单独关闭，关闭后直接把活交给下一阶段。

三条贯穿全局的规则：

1. **先审后生效**：审核单 pending 期间 `app_users` 一个字段都不动，
   因此对外始终是旧昵称、旧头像。只有 approved 才写回。
2. **失败一律 fail-closed**：阿里云报错、超时、配置缺失都转人工或拒绝，
   绝不因为「查不出问题」就放行。
3. **本地拦截不建单**：阶段 1 命中直接拒绝，不占月度额度、不花阿里云的钱。
   建单即计次，即使后续被拒也算 —— 钱已经花了。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUser
from app.models.moderation import (
    ContentReview,
    ModerationAllowlist,
    ModerationCall,
    ModerationKeyword,
)
from app.models.notification import Notification
from app.services import notifications, s3_media
from app.services.avatars import (
    avatar_object_key,
    avatar_url_for,
    legacy_avatar_object_key,
    save_avatar,
)
from app.services.moderation import aliyun, quota
from app.services.moderation.keywords import KeywordSpec, TextEvaluation, evaluate_text
from app.services.moderation.placeholder import placeholder_url
from app.services.moderation.settings import ModerationSettings
from app.services.storage_settings import StorageSettings

logger = logging.getLogger(__name__)

TARGET_DISPLAY_NAME = "display_name"
TARGET_AVATAR = "avatar"

_TARGET_LABEL = {TARGET_DISPLAY_NAME: "昵称", TARGET_AVATAR: "头像"}


class ModerationRejected(Exception):
    """阶段 1 本地规则直接拦下，或后续阶段判定违规。"""

    def __init__(self, detail: str, *, reason: str = "content") -> None:
        super().__init__(detail)
        self.detail = detail
        self.reason = reason


class QuotaExceeded(Exception):
    def __init__(self, *, target: str, limit: int, resets_at: datetime) -> None:
        super().__init__("本月修改次数已用完")
        self.target = target
        self.limit = limit
        self.resets_at = resets_at


@dataclass(slots=True)
class SubmitOutcome:
    """提交结果。`applied` 已生效，`pending` 审核中（对外仍是旧值）。"""

    status: str
    target: str
    review_id: UUID | None = None
    stage: str | None = None
    message: str = ""
    quota_limit: int = 0
    quota_used: int = 0
    quota_resets_at: datetime | None = None
    notes: list[Notification] = field(default_factory=list)


# 词库进到六万条以后，每次提交都全量 SELECT + 建对象会明显拖慢响应。
# 用「行数 + 最近更新时间」做指纹：后台增删改都会让指纹变化，命中就复用。
_keyword_cache: tuple[tuple[int, Any], list[KeywordSpec]] | None = None


async def load_keyword_specs(db: AsyncSession) -> list[KeywordSpec]:
    global _keyword_cache
    fingerprint = (
        await db.execute(
            select(
                func.count(ModerationKeyword.id),
                func.max(ModerationKeyword.updated_at),
            )
        )
    ).one()
    key = (int(fingerprint[0]), fingerprint[1])
    if _keyword_cache is not None and _keyword_cache[0] == key:
        return _keyword_cache[1]

    rows = (
        await db.execute(select(ModerationKeyword).where(ModerationKeyword.enabled))
    ).scalars()
    specs = [
        KeywordSpec(
            word=row.word,
            normalized=row.normalized,
            category=row.category,
            level=row.level,
            gap=row.gap,
        )
        for row in rows
    ]
    _keyword_cache = (key, specs)
    return specs


async def load_allowlist(db: AsyncSession) -> list[str]:
    rows = (await db.execute(select(ModerationAllowlist.normalized))).scalars()
    return [row for row in rows if row]


async def current_pending(
    db: AsyncSession, user_id: UUID, target: str | None = None
) -> ContentReview | None:
    statement = select(ContentReview).where(
        ContentReview.app_user_id == user_id, ContentReview.status == "pending"
    )
    if target is not None:
        statement = statement.where(ContentReview.target == target)
    return (await db.execute(statement.limit(1))).scalars().first()


async def pending_reviews(
    db: AsyncSession, user_id: UUID
) -> list[ContentReview]:
    rows = (
        await db.execute(
            select(ContentReview)
            .where(ContentReview.app_user_id == user_id, ContentReview.status == "pending")
            .order_by(ContentReview.created_at)
        )
    ).scalars()
    return list(rows)


# --------------------------------------------------------------------------- #
# 提交入口
# --------------------------------------------------------------------------- #


def _reject_note(user: AppUser, target: str, reason: str) -> tuple[str, str]:
    label = _TARGET_LABEL.get(target, "内容")
    title = f"{label}未通过审核"
    body = f"{reason}，请重新设置{label}。"
    return title, body


def _approve_note(user: AppUser, target: str, payload: dict[str, Any]) -> tuple[str, str]:
    """审核通过也要告诉用户一声：提交后客户端一直显示旧值，没有通知
    用户根本不知道什么时候生效。"""
    label = _TARGET_LABEL.get(target, "内容")
    if target == TARGET_DISPLAY_NAME:
        name = str(payload.get("text") or user.display_name)
        return "昵称已通过审核", f"新昵称「{name}」已生效。"
    return f"{label}已通过审核", f"新{label}已生效。"


async def _notify_approved(
    db: AsyncSession, *, user: AppUser, review: ContentReview
) -> list[Notification]:
    title, body = _approve_note(user, review.target, review.payload or {})
    note = await notifications.emit_notification(
        db,
        app_user_id=user.id,
        kind="content_moderation",
        title=title,
        body=body,
        dedupe_key=f"moderation:{review.target}:{review.id}:approved",
        data={
            "target": review.target,
            "review_id": str(review.id),
            "result": "approved",
        },
    )
    return [note] if note is not None else []


async def _notify_rejected(
    db: AsyncSession,
    *,
    user: AppUser,
    target: str,
    review_id: UUID | None,
    reason: str,
) -> list[Notification]:
    title, body = _reject_note(user, target, reason)
    note = await notifications.emit_notification(
        db,
        app_user_id=user.id,
        kind="content_moderation",
        title=title,
        body=body,
        dedupe_key=f"moderation:{target}:{review_id or datetime.now(UTC).isoformat()}",
        data={
            "target": target,
            "review_id": str(review_id) if review_id else None,
            "result": "rejected",
        },
    )
    return [note] if note is not None else []


async def _enforce_quota(
    db: AsyncSession, *, user: AppUser, target: str, config: ModerationSettings
) -> quota.QuotaState:
    state = await quota.quota_state(
        db, app_user_id=user.id, target=target, config=config
    )
    if state.exhausted:
        raise QuotaExceeded(target=target, limit=state.limit, resets_at=state.resets_at)
    return state


async def submit_display_name(
    db: AsyncSession,
    *,
    user: AppUser,
    new_name: str,
    ip: str | None,
    config: ModerationSettings,
) -> SubmitOutcome:
    keyword_on, aliyun_on, manual_on = config.effective_stages

    if not config.enabled:
        user.display_name = new_name
        user.display_name_updated_at = datetime.now(UTC)
        await db.commit()
        return SubmitOutcome(status="applied", target=TARGET_DISPLAY_NAME, message="昵称已更新")

    # 阶段 1 放在限额之前：本地拦下的提交既不花钱也不该占额度。
    keyword_result: dict[str, Any] | None = None
    if keyword_on:
        evaluation = evaluate_text(
            new_name,
            await load_keyword_specs(db),
            await load_allowlist(db),
        )
        keyword_result = _keyword_snapshot(evaluation)
        if evaluation.blocked and config.keyword_block_action == "reject":
            reason = "昵称包含违规内容"
            notes = await _notify_rejected(
                db, user=user, target=TARGET_DISPLAY_NAME, review_id=None, reason=reason
            )
            await db.commit()
            await notifications.publish_notifications(db, notes)
            raise ModerationRejected(reason)
    else:
        keyword_result = {"skipped": "disabled"}

    state = await _enforce_quota(db, user=user, target=TARGET_DISPLAY_NAME, config=config)
    review = await _create_review(
        db,
        user=user,
        target=TARGET_DISPLAY_NAME,
        payload={"text": new_name},
        baseline={"text": user.display_name},
        ip=ip,
        keyword_result=keyword_result,
    )
    outcome = await _advance(
        db,
        review=review,
        user=user,
        config=config,
        text=new_name,
    )
    outcome.quota_limit = state.limit
    outcome.quota_used = state.used + 1
    outcome.quota_resets_at = state.resets_at
    return outcome


async def submit_avatar(
    db: AsyncSession,
    *,
    user: AppUser,
    upload: UploadFile,
    storage: StorageSettings,
    ip: str | None,
    config: ModerationSettings,
) -> SubmitOutcome:
    if not config.enabled:
        version, _, _ = await save_avatar(storage, user.id, upload)
        _activate_avatar(user, version)
        await db.commit()
        return SubmitOutcome(status="applied", target=TARGET_AVATAR, message="头像已更新")

    state = await _enforce_quota(db, user=user, target=TARGET_AVATAR, config=config)
    version, sha256, size = await save_avatar(storage, user.id, upload)
    review = await _create_review(
        db,
        user=user,
        target=TARGET_AVATAR,
        payload={"version": version, "sha256": sha256, "size": size},
        baseline={
            "version": user.avatar_version,
            "url": user.avatar_url,
        },
        ip=ip,
        # 头像不经过本地文本词库，明确记一笔，后台一眼能看出这一步「没执行」而不是「没通过」。
        keyword_result={"skipped": "avatar"},
    )
    outcome = await _advance(
        db,
        review=review,
        user=user,
        config=config,
        text=user.display_name,
        storage=storage,
        pending_version=version,
    )
    outcome.quota_limit = state.limit
    outcome.quota_used = state.used + 1
    outcome.quota_resets_at = state.resets_at
    return outcome


def _activate_avatar(user: AppUser, version: str) -> None:
    user.avatar_version = version
    user.avatar_url = avatar_url_for(user.id, version)


def _enter_manual(review: ContentReview) -> None:
    """标记进入人工队列，并记录唯一一次计时起点。

    有可能同一张单被重复走一遍流转（worker 重投），已经进过人工就不重置时钟，
    否则每次重投都把 15 分钟重新数一遍，提醒永远不会触发。
    """
    review.stage = "manual"
    if review.manual_entered_at is None:
        review.manual_entered_at = datetime.now(UTC)


def _keyword_snapshot(evaluation: TextEvaluation) -> dict[str, Any]:
    """把本地规则这一步的结果压成可展示的快照。

    后台要能看出「第一步是过了、还是命中了 review 级词但继续送审」，
    否则待处理单子上只有阿里云和人工，第一步永远是空白。
    """
    return {
        "verdict": evaluation.verdict,
        "hits": [
            {
                "word": hit.word,
                "category": hit.category,
                "level": hit.level,
                "mode": hit.mode,
                "matched": hit.matched,
            }
            for hit in evaluation.hits[:10]
        ],
        "rules": [
            {
                "rule": rule.rule,
                "category": rule.category,
                "level": rule.level,
                "matched": rule.matched,
            }
            for rule in evaluation.rule_hits[:5]
        ],
        "allowlisted": list(evaluation.allowlisted[:5]),
    }


async def _create_review(
    db: AsyncSession,
    *,
    user: AppUser,
    target: str,
    payload: dict[str, Any],
    baseline: dict[str, Any],
    ip: str | None,
    keyword_result: dict[str, Any] | None = None,
) -> ContentReview:
    """建单。同一用户同一目标只允许一条 pending，旧单先作废。"""
    existing = await current_pending(db, user.id, target)
    if existing is not None:
        existing.status = "cancelled"
        existing.decided_at = datetime.now(UTC)
        existing.manual_result = {"reason": "superseded"}
        await db.flush()

    review = ContentReview(
        app_user_id=user.id,
        target=target,
        status="pending",
        stage="keyword",
        payload=payload,
        baseline=baseline,
        keyword_result=keyword_result,
        submit_ip=ip,
    )
    db.add(review)
    try:
        await db.flush()
    except IntegrityError:
        # 并发提交撞上唯一索引：回滚这一次，让上层提示重试。
        await db.rollback()
        raise ModerationRejected("提交过于频繁，请稍后再试", reason="conflict") from None
    return review


# --------------------------------------------------------------------------- #
# 阶段推进
# --------------------------------------------------------------------------- #


async def _images_for_review(
    db: AsyncSession,
    *,
    user: AppUser,
    storage: StorageSettings | None = None,
    pending_version: str | None = None,
) -> list[str]:
    """给阿里云一张可公网访问的图。

    换头像用待审新图；改昵称用当前生效头像；都没有则用系统占位图。
    """
    if storage is None:
        from app.services.storage_settings import get_storage_settings

        storage = await get_storage_settings(db)

    if pending_version is not None:
        key = avatar_object_key(storage, user.id, pending_version)
    elif user.avatar_version:
        key = avatar_object_key(storage, user.id, user.avatar_version)
    elif user.avatar_url:
        key = legacy_avatar_object_key(storage, user.id)
    else:
        return [await placeholder_url(storage, user.id)]

    if not s3_media.is_public_endpoint(storage.endpoint):
        raise ModerationRejected("对象存储地址不可公网访问，无法送审", reason="storage")
    return [s3_media.presigned_get_url(storage, key)]


async def _advance(
    db: AsyncSession,
    *,
    review: ContentReview,
    user: AppUser,
    config: ModerationSettings,
    text: str,
    storage: StorageSettings | None = None,
    pending_version: str | None = None,
) -> SubmitOutcome:
    _, aliyun_on, manual_on = config.effective_stages

    if aliyun_on:
        skipped = await _aliyun_skip_reason(db, config, storage)
        image_urls: list[str] = []
        if skipped is None:
            # 配图拿不到（存储没配、内网地址、占位图上传失败）绝不能 500，
            # 改名本身不该依赖对象存储可用；降级转人工即可。
            try:
                image_urls = await _images_for_review(
                    db, user=user, storage=storage, pending_version=pending_version
                )
            except Exception as exc:  # noqa: BLE001 - 降级路径要兜住所有异常
                logger.warning("审核配图获取失败 review=%s: %s", review.id, exc)
                skipped = "image_unavailable"
        if skipped is None:
            submitted = await _submit_to_aliyun(
                db, review=review, user=user, config=config, text=text, image_urls=image_urls
            )
            if submitted:
                review.stage = "aliyun"
                await db.commit()
                await notifications.publish_notifications(db, [])
                return SubmitOutcome(
                    status="pending",
                    target=review.target,
                    review_id=review.id,
                    stage="aliyun",
                    message="已提交审核，通常 1 分钟内出结果",
                )
        else:
            review.aliyun_result = {"skipped": skipped}
        # 阿里云不可用：降级到人工，绝不静默放行。
        if not manual_on:
            return await _finalize(
                db,
                review=review,
                user=user,
                approved=False,
                reason="审核服务暂不可用，请稍后重试",
                source="system",
            )
        _enter_manual(review)
        await db.commit()
        return SubmitOutcome(
            status="pending",
            target=review.target,
            review_id=review.id,
            stage="manual",
            message="已进入人工审核，请耐心等待",
        )

    if manual_on:
        _enter_manual(review)
        await db.commit()
        return SubmitOutcome(
            status="pending",
            target=review.target,
            review_id=review.id,
            stage="manual",
            message="已提交人工审核，请耐心等待",
        )

    return await _finalize(
        db, review=review, user=user, approved=True, reason="规则通过", source="keyword"
    )


async def _aliyun_skip_reason(
    db: AsyncSession,
    config: ModerationSettings,
    storage: StorageSettings | None,
) -> str | None:
    """返回跳过阿里云的原因；返回 None 表示可以调用。"""
    if not config.aliyun_access_key_id or not config.secret_value:
        return "not_configured"
    if config.monthly_budget_micros > 0 and await quota.budget_exceeded(db, config):
        # 超预算按后台策略降级，默认直接转人工，不再产生费用。
        return "budget_exceeded" if config.budget_exceed_action != "reject" else "budget_rejected"
    if storage is not None and not s3_media.is_public_endpoint(storage.endpoint):
        return "storage_not_public"
    return None


async def _submit_to_aliyun(
    db: AsyncSession,
    *,
    review: ContentReview,
    user: AppUser,
    config: ModerationSettings,
    text: str,
    image_urls: list[str],
) -> bool:
    """提交任务并记成本。返回 True 表示已提交、等待结果。"""
    image_count = len(image_urls)
    text_chars = len(text or "")
    try:
        result, latency = await aliyun.submit(
            config, text=text, image_urls=image_urls, data_id=str(review.id)
        )
    except aliyun.AliyunModerationError as exc:
        db.add(
            ModerationCall(
                review_id=review.id,
                app_user_id=user.id,
                target=review.target,
                api=aliyun.SUBMIT_ACTION,
                service_name=config.aliyun_service,
                request_id=exc.request_id,
                code=1,
                billed=False,
                image_count=image_count,
                text_chars=text_chars,
                price_image_micros=config.price_image_micros,
                price_text_per_1k_micros=config.price_text_per_1k_micros,
                cost_micros=0,
                latency_ms=0,
            )
        )
        await db.flush()
        logger.warning("阿里云审核提交失败 review=%s: %s", review.id, exc)
        return False

    cost = aliyun.estimate_cost_micros(
        image_count=image_count, text_chars=text_chars, config=config
    )
    db.add(
        ModerationCall(
            review_id=review.id,
            app_user_id=user.id,
            target=review.target,
            api=aliyun.SUBMIT_ACTION,
            service_name=config.aliyun_service,
            request_id=result.request_id,
            code=0,
            billed=True,
            image_count=image_count,
            text_chars=text_chars,
            price_image_micros=config.price_image_micros,
            price_text_per_1k_micros=config.price_text_per_1k_micros,
            cost_micros=cost,
            latency_ms=latency,
        )
    )
    review.aliyun_result = {"req_id": result.req_id, "polls": 0, "status": "submitted"}
    await db.flush()
    return True


async def _finalize(
    db: AsyncSession,
    *,
    review: ContentReview,
    user: AppUser,
    approved: bool,
    reason: str,
    source: str,
    reviewer_id: UUID | None = None,
) -> SubmitOutcome:
    """落定审核结论。approved 才把新值写回 app_users。"""
    review.status = "approved" if approved else "rejected"
    review.stage = "done"
    review.decided_at = datetime.now(UTC)
    if source == "manual":
        review.manual_result = {
            "approved": approved,
            "reason": reason,
            "reviewer_id": str(reviewer_id) if reviewer_id else None,
        }

    notes: list[Notification] = []
    if approved:
        if review.target == TARGET_DISPLAY_NAME:
            user.display_name = str(review.payload.get("text", user.display_name))
            user.display_name_updated_at = datetime.now(UTC)
        elif review.target == TARGET_AVATAR:
            version = review.payload.get("version")
            if isinstance(version, str):
                _activate_avatar(user, version)
        notes = await _notify_approved(db, user=user, review=review)
    else:
        notes = await _notify_rejected(
            db, user=user, target=review.target, review_id=review.id, reason=reason
        )

    await db.commit()
    await notifications.publish_notifications(db, notes)
    # 客户端还挂着旧昵称 / 旧头像，或还标着「审核中」：推一次账号快照，
    # 让在线端立刻重拉 /me，别等用户杀进程重开。驳回也要推，好让审核中的
    # 标记消失。
    from app.services.account_push import push_account

    await push_account(db, user.id, reason="content_moderation")
    return SubmitOutcome(
        status="applied" if approved else "rejected",
        target=review.target,
        review_id=review.id,
        stage="done",
        message="审核通过，已生效" if approved else reason,
        notes=notes,
    )


# --------------------------------------------------------------------------- #
# 阿里云结果轮询（worker 周期调用）
# --------------------------------------------------------------------------- #


async def poll_pending(db: AsyncSession, config: ModerationSettings, *, limit: int = 20) -> int:
    """扫描等待阿里云结果的单子，到时间就查一次。返回本轮处理数量。

    不用延时队列：worker 重启后延时队列会丢任务，而数据库扫描天然可恢复。
    """
    if not config.enabled or not config.aliyun_enabled or not config.aliyun_configured:
        return 0

    now = datetime.now(UTC)
    deadline = now - timedelta(seconds=config.aliyun_result_delay_seconds)
    rows = (
        await db.execute(
            select(ContentReview)
            .where(
                ContentReview.status == "pending",
                ContentReview.stage == "aliyun",
                ContentReview.created_at <= deadline,
            )
            .order_by(ContentReview.created_at)
            .limit(limit)
        )
    ).scalars()

    handled = 0
    for review in rows:
        handled += await _poll_one(db, review, config)
    return handled


async def _poll_one(
    db: AsyncSession, review: ContentReview, config: ModerationSettings
) -> int:
    state = dict(review.aliyun_result or {})
    req_id = state.get("req_id")
    polls = int(state.get("polls") or 0)
    if not req_id:
        await _hand_over_to_manual(db, review, config, "缺少审核任务号")
        return 1

    if polls >= config.aliyun_max_polls:
        await _hand_over_to_manual(db, review, config, "审核结果获取超时")
        return 1

    try:
        result, latency = await aliyun.fetch_result(config, str(req_id))
    except aliyun.AliyunModerationError as exc:
        state["polls"] = polls + 1
        state["last_error"] = str(exc)
        review.aliyun_result = state
        db.add(
            ModerationCall(
                review_id=review.id,
                app_user_id=review.app_user_id,
                target=review.target,
                api=aliyun.RESULT_ACTION,
                service_name=config.aliyun_service,
                request_id=exc.request_id,
                code=1,
                billed=False,
                latency_ms=0,
                attempt=polls + 1,
            )
        )
        await db.commit()
        return 1

    state.update(result.as_dict())
    state["polls"] = polls + 1
    review.aliyun_result = state
    db.add(
        ModerationCall(
            review_id=review.id,
            app_user_id=review.app_user_id,
            target=review.target,
            api=aliyun.RESULT_ACTION,
            service_name=config.aliyun_service,
            billed=False,
            latency_ms=latency,
            attempt=polls + 1,
        )
    )

    verdict = aliyun.decide(result.risk_level, config)
    user = await db.get(AppUser, review.app_user_id)
    if user is None:
        review.status = "cancelled"
        review.stage = "done"
        review.decided_at = datetime.now(UTC)
        await db.commit()
        return 1

    _, _, manual_on = config.effective_stages
    if verdict == "block":
        labels = "、".join(label.label for label in result.labels) or result.risk_level
        await _finalize(
            db,
            review=review,
            user=user,
            approved=False,
            reason=f"内容不符合规范（{labels}）",
            source="aliyun",
        )
        return 1

    if manual_on:
        _enter_manual(review)
        await db.commit()
        return 1

    if verdict == "review":
        # 阿里云拿不准、人工又关着：只能按不通过处理，不能静默放行。
        await _finalize(
            db,
            review=review,
            user=user,
            approved=False,
            reason="内容存在风险，请修改后重试",
            source="aliyun",
        )
        return 1

    await _finalize(
        db, review=review, user=user, approved=True, reason="审核通过", source="aliyun"
    )
    return 1


async def _hand_over_to_manual(
    db: AsyncSession, review: ContentReview, config: ModerationSettings, reason: str
) -> None:
    _, _, manual_on = config.effective_stages
    state = dict(review.aliyun_result or {})
    state["fallback"] = reason
    review.aliyun_result = state
    if manual_on:
        _enter_manual(review)
        await db.commit()
        return
    user = await db.get(AppUser, review.app_user_id)
    if user is None:
        review.status = "cancelled"
        review.stage = "done"
        review.decided_at = datetime.now(UTC)
        await db.commit()
        return
    await _finalize(
        db, review=review, user=user, approved=False, reason=reason, source="system"
    )


# --------------------------------------------------------------------------- #
# 人工审核
# --------------------------------------------------------------------------- #


async def decide_manual(
    db: AsyncSession,
    *,
    review: ContentReview,
    approved: bool,
    reason: str,
    reviewer_id: UUID,
    config: ModerationSettings,
) -> SubmitOutcome:
    user = await db.get(AppUser, review.app_user_id)
    if user is None:
        review.status = "cancelled"
        review.stage = "done"
        review.decided_at = datetime.now(UTC)
        await db.commit()
        raise ModerationRejected("用户不存在", reason="missing_user")
    return await _finalize(
        db,
        review=review,
        user=user,
        approved=approved,
        reason=reason or ("人工审核通过" if approved else "人工审核未通过"),
        source="manual",
        reviewer_id=reviewer_id,
    )


def review_preview(review: ContentReview) -> dict[str, Any]:
    """给后台队列用的紧凑视图。"""
    return {
        "id": review.id,
        "target": review.target,
        "status": review.status,
        "stage": review.stage,
        "payload": review.payload,
        "baseline": review.baseline,
        "keyword_result": review.keyword_result,
        "aliyun_result": review.aliyun_result,
        "manual_result": review.manual_result,
        "created_at": review.created_at,
        "decided_at": review.decided_at,
    }
