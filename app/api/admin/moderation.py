"""后台内容审核：配置、人工队列、成本看板、词库与白名单。

权限分两层：
- 配置与词库只给 `superadmin` / `admin`
- 人工队列与成本看板再开放给 `moderator`（审核员要看单据花了多少钱）
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.models.admin import AdminUser
from app.models.app_user import AppUser
from app.models.moderation import (
    ContentReview,
    ModerationAllowlist,
    ModerationCall,
    ModerationKeyword,
)
from app.services.audit import record_audit
from app.services.moderation import aliyun, orchestrator
from app.services.moderation.categories import CATEGORIES, is_valid_category
from app.services.moderation.importer import (
    InvalidCategory,
    import_words,
    split_lines,
)
from app.services.moderation.keywords import KeywordSpec, normalize  # noqa: F401
from app.services.moderation.normalize import normalize as normalize_text
from app.services.moderation.quota import CN_TZ, month_cost_micros, month_window
from app.services.moderation.settings import (
    ModerationSettingsUpdate,
    ModerationSettingsView,
    get_moderation_settings,
    get_moderation_settings_view,
    save_moderation_settings,
)

router = APIRouter(prefix="/moderation", tags=["admin-moderation"])

CONFIG_ROLES = ("superadmin", "admin")
REVIEW_ROLES = ("superadmin", "admin", "moderator")


def _ensure_role(auth: AdminAuth, roles: tuple[str, ...]) -> None:
    if auth.admin.role not in roles:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")


def _micros_to_yuan(value: int) -> float:
    return round(value / 1_000_000, 4)


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #


@router.get("/settings", response_model=ModerationSettingsView)
async def read_settings(
    auth: Annotated[AdminAuth, Depends(require_roles(*CONFIG_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ModerationSettingsView:
    return await get_moderation_settings_view(db)


@router.put("/settings", response_model=ModerationSettingsView)
async def update_settings(
    payload: ModerationSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ModerationSettingsView:
    _ensure_role(auth, CONFIG_ROLES)
    before = await get_moderation_settings_view(db)
    after = await save_moderation_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.moderation.updated",
        target_type="app_settings",
        target_id="moderation",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after


# 鉴权类错误：这些才是「AK 或签名有问题」，必须报错。
_AUTH_ERROR_KEYS = (
    "signaturedoesnotmatch",
    "signature",
    "invalidaccesskeyid",
    "accesskey",
    "invalidsecuritytoken",
    "forbidden",
    "nopermission",
    "not authorized",
    "denied",
)

# 服务未开通/欠费：这类也会带 `Forbidden`，不单独识别就会被误报成 AK 问题。
_SERVICE_ERROR_KEYS = (
    "servicenotopen",
    "service not open",
    "notopened",
    "service not activated",
    "not activated",
    "未开通",
    "arrearage",
    "欠费",
)

# 参数类错误：能走到这一步说明签名已经通过，只是请求参数不被接受。
_PARAM_ERROR_KEYS = (
    "parameter invalid",
    "parameterinvalid",
    "invalidparameter",
    "invalid parameter",
    "parameter is mandatory",
    "parametererror",
    "missingparameter",
)


def _classify_probe_error(text: str) -> Literal["auth", "service", "parameter", "other"]:
    """给探测失败分类。

    注意顺序：参数类要**先**判断。阿里云对非法 reqId 返回的是
    `parameter invalid(reqId)`，里面也含 "invalid"，先判鉴权会把它误判成 AK 错误 ——
    这正是「AK 明明没错却提示鉴权失败」的来源。
    """
    lowered = text.lower()
    if any(key in lowered for key in _SERVICE_ERROR_KEYS):
        return "service"
    if any(key in lowered for key in _PARAM_ERROR_KEYS):
        return "parameter"
    if any(key in lowered for key in _AUTH_ERROR_KEYS):
        return "auth"
    return "other"


class ConnectionTestResponse(BaseModel):
    status: Literal["ok", "error"]
    message: str
    latency_ms: float
    detail: str | None = None


@router.post("/settings/test", response_model=ConnectionTestResponse)
async def test_connection(
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ConnectionTestResponse:
    """用查询接口探活。

    查询接口免费、也不产生审核任务，拿一个必然不存在的 ReqId 去调，
    能区分「签名/AK 有问题」和「任务不存在」两种结果：
    前者报签名类错误码，后者说明鉴权已通。
    """
    _ensure_role(auth, CONFIG_ROLES)
    config = await get_moderation_settings(db)
    if not config.aliyun_access_key_id or not config.secret_value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="请先填写 AccessKey ID 与 Secret"
        )

    started = datetime.now(UTC)
    # 用随机 UUID 而不是全零：全零会被服务端当成非法 number 直接拒绝
    # （`parameter invalid(reqId)`），而随机值能走到「任务不存在」这一步。
    probe_req_id = str(uuid4())
    try:
        await aliyun.fetch_result(config, probe_req_id)
    except aliyun.AliyunModerationError as exc:
        latency = (datetime.now(UTC) - started).total_seconds() * 1000
        text = str(exc)
        kind = _classify_probe_error(text)
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="settings.moderation.tested",
            target_type="moderation",
            target_id=config.aliyun_endpoint,
            after={"ok": kind != "auth", "message": text[:300], "kind": kind},
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()
        if kind == "auth":
            return ConnectionTestResponse(
                status="error",
                message="鉴权失败，请检查 AccessKey 与权限",
                latency_ms=latency,
                detail=text[:300],
            )
        if kind == "service":
            return ConnectionTestResponse(
                status="error",
                message="鉴权通过，但内容审核服务未开通或已欠费",
                latency_ms=latency,
                detail=text[:300],
            )
        if kind == "parameter":
            # 能拿到参数校验错误，说明签名与非对称校验已经通过，
            # 只是探测请求本身不被接受 —— 这不影响真实审核调用。
            return ConnectionTestResponse(
                status="ok",
                message="鉴权正常（服务端已校验签名，仅探测请求被参数校验拒绝）",
                latency_ms=latency,
                detail=text[:300],
            )
        # 任务不存在说明鉴权通过，这正是预期结果。
        return ConnectionTestResponse(
            status="ok", message="鉴权正常（查询接口可达）", latency_ms=latency
        )

    latency = (datetime.now(UTC) - started).total_seconds() * 1000
    return ConnectionTestResponse(status="ok", message="鉴权正常", latency_ms=latency)


# --------------------------------------------------------------------------- #
# 人工队列
# --------------------------------------------------------------------------- #


class ReviewItem(BaseModel):
    id: UUID
    app_user_id: UUID
    display_name: str
    avatar_url: str | None
    target: str
    status: str
    stage: str
    payload: dict[str, Any]
    baseline: dict[str, Any] | None
    aliyun_result: dict[str, Any] | None
    keyword_result: dict[str, Any] | None
    submit_ip: str | None
    created_at: datetime
    decided_at: datetime | None
    manual_result: dict[str, Any] | None
    reviewer_email: str | None = None


class ReviewPage(BaseModel):
    total: int
    items: list[ReviewItem]


@router.get("/reviews", response_model=ReviewPage)
async def list_reviews(
    auth: Annotated[AdminAuth, Depends(require_roles(*REVIEW_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
    status_filter: str = Query("pending", alias="status"),
    target: str | None = None,
    stage: str | None = None,
    app_user_id: UUID | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> ReviewPage:
    statement = select(ContentReview, AppUser).join(
        AppUser, AppUser.id == ContentReview.app_user_id
    )
    counter = select(func.count(ContentReview.id))
    if status_filter and status_filter != "all":
        statement = statement.where(ContentReview.status == status_filter)
        counter = counter.where(ContentReview.status == status_filter)
    if target:
        statement = statement.where(ContentReview.target == target)
        counter = counter.where(ContentReview.target == target)
    if stage:
        statement = statement.where(ContentReview.stage == stage)
        counter = counter.where(ContentReview.stage == stage)
    if app_user_id:
        statement = statement.where(ContentReview.app_user_id == app_user_id)
        counter = counter.where(ContentReview.app_user_id == app_user_id)

    total = int((await db.execute(counter)).scalar_one())
    rows = (
        await db.execute(
            statement.order_by(ContentReview.created_at.desc()).limit(limit).offset(offset)
        )
    ).all()

    # 人工结论里只存了 reviewer_id，列表要显示是谁审的，这里一次性补邮箱。
    reviewer_ids: set[UUID] = set()
    for review, _user in rows:
        raw = (review.manual_result or {}).get("reviewer_id")
        if isinstance(raw, str):
            try:
                reviewer_ids.add(UUID(raw))
            except ValueError:
                continue
    reviewer_emails: dict[UUID, str] = {}
    if reviewer_ids:
        reviewer_emails = {
            admin.id: admin.email
            for admin in (
                await db.execute(
                    select(AdminUser).where(AdminUser.id.in_(reviewer_ids))
                )
            ).scalars()
        }

    items = []
    for review, user in rows:
        raw_reviewer = (review.manual_result or {}).get("reviewer_id")
        reviewer_email: str | None = None
        if isinstance(raw_reviewer, str):
            try:
                reviewer_email = reviewer_emails.get(UUID(raw_reviewer))
            except ValueError:
                reviewer_email = None
        items.append(
            ReviewItem(
                id=review.id,
                app_user_id=review.app_user_id,
                display_name=user.display_name,
                avatar_url=user.avatar_url,
                target=review.target,
                status=review.status,
                stage=review.stage,
                payload=review.payload,
                baseline=review.baseline,
                aliyun_result=review.aliyun_result,
                keyword_result=review.keyword_result,
                submit_ip=str(review.submit_ip) if review.submit_ip else None,
                created_at=review.created_at,
                decided_at=review.decided_at,
                manual_result=review.manual_result,
                reviewer_email=reviewer_email,
            )
        )
    return ReviewPage(total=total, items=items)


class DecideRequest(BaseModel):
    approved: bool
    reason: str = Field(default="", max_length=200)


@router.post("/reviews/{review_id}/decide", response_model=ReviewItem)
async def decide_review(
    review_id: UUID,
    payload: DecideRequest,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ReviewItem:
    _ensure_role(auth, REVIEW_ROLES)
    review = await db.get(ContentReview, review_id)
    if review is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="审核单不存在")
    if review.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该审核单已处理")
    # 拒绝必须写理由：事后复核时「为什么拒」比「拒了」重要得多。
    if not payload.approved and not payload.reason.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="拒绝时必须填写理由"
        )

    config = await get_moderation_settings(db)
    await orchestrator.decide_manual(
        db,
        review=review,
        approved=payload.approved,
        reason=payload.reason.strip(),
        reviewer_id=auth.admin.id,
        config=config,
    )
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="moderation.review.decided",
        target_type="content_reviews",
        target_id=str(review.id),
        before={"status": "pending", "stage": review.stage},
        after={
            "approved": payload.approved,
            "reason": payload.reason.strip(),
            "target": review.target,
            "app_user_id": str(review.app_user_id),
        },
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()

    user = await db.get(AppUser, review.app_user_id)
    return ReviewItem(
        id=review.id,
        app_user_id=review.app_user_id,
        display_name=user.display_name if user else "",
        avatar_url=user.avatar_url if user else None,
        target=review.target,
        status=review.status,
        stage=review.stage,
        payload=review.payload,
        baseline=review.baseline,
        aliyun_result=review.aliyun_result,
        keyword_result=review.keyword_result,
        submit_ip=str(review.submit_ip) if review.submit_ip else None,
        created_at=review.created_at,
        decided_at=review.decided_at,
        manual_result=review.manual_result,
        reviewer_email=auth.admin.email,
    )


# --------------------------------------------------------------------------- #
# 成本看板
# --------------------------------------------------------------------------- #


class UsageTotals(BaseModel):
    calls: int
    cost_micros: int
    cost_yuan: float


class DailyPoint(BaseModel):
    day: str
    calls: int
    cost_yuan: float


class TargetSlice(BaseModel):
    target: str
    calls: int
    cost_yuan: float


class UserSlice(BaseModel):
    app_user_id: UUID
    display_name: str
    calls: int
    cost_yuan: float


class FailureItem(BaseModel):
    id: UUID
    app_user_id: UUID
    target: str
    api: str
    code: int
    request_id: str | None
    created_at: datetime


class UsageReport(BaseModel):
    today: UsageTotals
    month: UsageTotals
    budget_micros: int
    budget_used_micros: int
    budget_ratio: float
    daily: list[DailyPoint]
    targets: list[TargetSlice]
    top_users: list[UserSlice]
    failures: list[FailureItem]
    pending_manual: int


def _day_start(now: datetime) -> datetime:
    local = now.astimezone(CN_TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


@router.get("/usage", response_model=UsageReport)
async def usage_report(
    auth: Annotated[AdminAuth, Depends(require_roles(*REVIEW_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
    days: int = Query(30, ge=7, le=90),
) -> UsageReport:
    now = datetime.now(UTC)
    month_start, month_end = month_window(now)
    today_start = _day_start(now)
    config = await get_moderation_settings(db)

    async def totals(start: datetime, end: datetime) -> UsageTotals:
        row = (
            await db.execute(
                select(
                    func.count(ModerationCall.id),
                    func.coalesce(func.sum(ModerationCall.cost_micros), 0),
                ).where(
                    ModerationCall.billed.is_(True),
                    ModerationCall.created_at >= start,
                    ModerationCall.created_at < end,
                )
            )
        ).one()
        return UsageTotals(
            calls=int(row[0] or 0),
            cost_micros=int(row[1] or 0),
            cost_yuan=_micros_to_yuan(int(row[1] or 0)),
        )

    day_expr = func.date_trunc(
        "day", func.timezone("Asia/Shanghai", ModerationCall.created_at)
    ).label("day")
    daily_rows = (
        await db.execute(
            select(
                day_expr,
                func.count(ModerationCall.id),
                func.coalesce(func.sum(ModerationCall.cost_micros), 0),
            )
            .where(
                ModerationCall.billed.is_(True),
                ModerationCall.created_at >= now - timedelta(days=days),
            )
            .group_by(day_expr)
            .order_by(day_expr)
        )
    ).all()

    target_rows = (
        await db.execute(
            select(
                ModerationCall.target,
                func.count(ModerationCall.id),
                func.coalesce(func.sum(ModerationCall.cost_micros), 0),
            )
            .where(
                ModerationCall.billed.is_(True),
                ModerationCall.created_at >= month_start,
                ModerationCall.created_at < month_end,
            )
            .group_by(ModerationCall.target)
        )
    ).all()

    user_rows = (
        await db.execute(
            select(
                ModerationCall.app_user_id,
                AppUser.display_name,
                func.count(ModerationCall.id),
                func.coalesce(func.sum(ModerationCall.cost_micros), 0),
            )
            .join(AppUser, AppUser.id == ModerationCall.app_user_id)
            .where(
                ModerationCall.billed.is_(True),
                ModerationCall.created_at >= month_start,
                ModerationCall.created_at < month_end,
            )
            .group_by(ModerationCall.app_user_id, AppUser.display_name)
            .order_by(func.count(ModerationCall.id).desc())
            .limit(20)
        )
    ).all()

    failure_rows = (
        await db.execute(
            select(ModerationCall)
            .where(ModerationCall.code != 0)
            .order_by(ModerationCall.created_at.desc())
            .limit(20)
        )
    ).scalars()

    month_total = await totals(month_start, month_end)
    pending_manual = int(
        (
            await db.execute(
                select(func.count(ContentReview.id)).where(
                    ContentReview.status == "pending", ContentReview.stage == "manual"
                )
            )
        ).scalar_one()
    )

    return UsageReport(
        today=await totals(today_start, now + timedelta(seconds=1)),
        month=month_total,
        budget_micros=config.monthly_budget_micros,
        budget_used_micros=month_total.cost_micros,
        budget_ratio=(
            round(month_total.cost_micros / config.monthly_budget_micros * 100, 1)
            if config.monthly_budget_micros
            else 0.0
        ),
        daily=[
            DailyPoint(
                day=row[0].strftime("%Y-%m-%d"),
                calls=int(row[1]),
                cost_yuan=_micros_to_yuan(int(row[2])),
            )
            for row in daily_rows
        ],
        targets=[
            TargetSlice(target=row[0], calls=int(row[1]), cost_yuan=_micros_to_yuan(int(row[2])))
            for row in target_rows
        ],
        top_users=[
            UserSlice(
                app_user_id=row[0],
                display_name=row[1],
                calls=int(row[2]),
                cost_yuan=_micros_to_yuan(int(row[3])),
            )
            for row in user_rows
        ],
        failures=[
            FailureItem(
                id=row.id,
                app_user_id=row.app_user_id,
                target=row.target,
                api=row.api,
                code=row.code,
                request_id=row.request_id,
                created_at=row.created_at,
            )
            for row in failure_rows
        ],
        pending_manual=pending_manual,
    )


@router.get("/usage/month-cost")
async def month_cost_quick(
    auth: Annotated[AdminAuth, Depends(require_roles(*REVIEW_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, int]:
    """给顶部状态条用的轻量接口，避免每次拉整份报表。"""
    return {"cost_micros": await month_cost_micros(db)}


# --------------------------------------------------------------------------- #
# 词库与白名单
# --------------------------------------------------------------------------- #


class KeywordItem(BaseModel):
    id: UUID
    word: str
    normalized: str
    category: str
    level: str
    gap: int
    source: str
    enabled: bool
    note: str
    hit_count: int
    last_hit_at: datetime | None


class KeywordPage(BaseModel):
    total: int
    items: list[KeywordItem]


class KeywordCreate(BaseModel):
    words: list[str] = Field(min_length=1, max_length=200)
    category: str = Field(default="custom", max_length=20)
    level: Literal["block", "review"] = "block"
    gap: int = Field(default=0, ge=0, le=4)
    note: str = Field(default="", max_length=200)


class KeywordImport(BaseModel):
    category: str = Field(default="custom", max_length=20)
    # 词库文件动辄上万行，4MB 足够放下百万字符的整份词表。
    text: str = Field(min_length=1, max_length=4_000_000)
    level: Literal["block", "review"] = "block"
    gap: int = Field(default=0, ge=0, le=4)
    note: str = Field(default="", max_length=200)
    source: Literal["builtin", "custom"] = "builtin"
    dry_run: bool = False


class KeywordPatch(BaseModel):
    level: Literal["block", "review"] | None = None
    gap: int | None = Field(default=None, ge=0, le=4)
    enabled: bool | None = None
    note: str | None = Field(default=None, max_length=200)


def _keyword_item(row: ModerationKeyword) -> KeywordItem:
    return KeywordItem(
        id=row.id,
        word=row.word,
        normalized=row.normalized,
        category=row.category,
        level=row.level,
        gap=row.gap,
        source=row.source,
        enabled=row.enabled,
        note=row.note,
        hit_count=row.hit_count,
        last_hit_at=row.last_hit_at,
    )


@router.get("/keywords", response_model=KeywordPage)
async def list_keywords(
    auth: Annotated[AdminAuth, Depends(require_roles(*CONFIG_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: str | None = None,
    category: str | None = None,
    enabled: bool | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> KeywordPage:
    statement = select(ModerationKeyword)
    counter = select(func.count(ModerationKeyword.id))
    if q:
        pattern = f"%{q.strip()}%"
        statement = statement.where(ModerationKeyword.word.ilike(pattern))
        counter = counter.where(ModerationKeyword.word.ilike(pattern))
    if category:
        statement = statement.where(ModerationKeyword.category == category)
        counter = counter.where(ModerationKeyword.category == category)
    if enabled is not None:
        statement = statement.where(ModerationKeyword.enabled.is_(enabled))
        counter = counter.where(ModerationKeyword.enabled.is_(enabled))

    total = int((await db.execute(counter)).scalar_one())
    rows = (
        await db.execute(
            statement.order_by(ModerationKeyword.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars()
    return KeywordPage(total=total, items=[_keyword_item(row) for row in rows])


class CategoryInfo(BaseModel):
    value: str
    label: str
    total: int
    enabled: int


class KeywordImportResult(BaseModel):
    category: str
    label: str
    total: int
    created: int
    duplicated: int
    invalid: int
    samples: list[str]
    dry_run: bool


@router.get("/keywords/categories", response_model=list[CategoryInfo])
async def list_keyword_categories(
    auth: Annotated[AdminAuth, Depends(require_roles(*CONFIG_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[CategoryInfo]:
    """分类及各自的词条数，给后台做分类标签用。"""
    rows = (
        await db.execute(
            select(
                ModerationKeyword.category,
                func.count(ModerationKeyword.id),
                func.count(ModerationKeyword.id).filter(
                    ModerationKeyword.enabled.is_(True)
                ),
            ).group_by(ModerationKeyword.category)
        )
    ).all()
    counts = {category: (int(total), int(enabled)) for category, total, enabled in rows}
    infos: list[CategoryInfo] = []
    for value, label in CATEGORIES:
        total, enabled = counts.pop(value, (0, 0))
        infos.append(
            CategoryInfo(value=value, label=label, total=total, enabled=enabled)
        )
    # 历史遗留的自定义分类值：别让它们的数据在后台看不见。
    for value, (total, enabled) in sorted(counts.items()):
        infos.append(
            CategoryInfo(value=value, label=value, total=total, enabled=enabled)
        )
    return infos


@router.post("/keywords/import", response_model=KeywordImportResult)
async def import_keywords(
    payload: KeywordImport,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KeywordImportResult:
    """按分类导入一整批词（一行一个），重复的自动跳过。

    归一化后全表只保留一份：同一个词已经存在于别的分类时算重复，不会重复入库。
    """
    _ensure_role(auth, CONFIG_ROLES)
    try:
        result = await import_words(
            db,
            category=payload.category,
            words=split_lines(payload.text),
            level=payload.level,
            gap=payload.gap,
            note=payload.note,
            source=payload.source,
            dry_run=payload.dry_run,
        )
    except InvalidCategory as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    if not payload.dry_run:
        await record_audit(
            db,
            admin_user_id=auth.admin.id,
            action="moderation.keywords.imported",
            target_type="moderation_keywords",
            target_id=payload.category,
            after={
                "total": result.total,
                "created": result.created,
                "duplicated": result.duplicated,
                "invalid": result.invalid,
            },
            ip=get_client_ip(request),
            user_agent=get_user_agent(request),
        )
        await db.commit()

    label = dict(CATEGORIES).get(payload.category, payload.category)
    return KeywordImportResult(
        category=payload.category,
        label=label,
        dry_run=payload.dry_run,
        **result.as_dict(),
    )


@router.post("/keywords", response_model=list[KeywordItem])
async def create_keywords(
    payload: KeywordCreate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[KeywordItem]:
    _ensure_role(auth, CONFIG_ROLES)
    if not is_valid_category(payload.category):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知分类：{payload.category}",
        )
    created: list[ModerationKeyword] = []
    skipped: list[str] = []
    for raw in payload.words:
        word = raw.strip()
        normalized = normalize_text(word)
        if not normalized:
            skipped.append(raw)
            continue
        # 全表唯一：同一个词换到别的分类也算重复，避免后台出现两行一样的词。
        exists = (
            await db.execute(
                select(ModerationKeyword.id).where(
                    ModerationKeyword.normalized == normalized
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            skipped.append(raw)
            continue
        row = ModerationKeyword(
            word=word[:64],
            normalized=normalized[:64],
            category=payload.category,
            level=payload.level,
            gap=payload.gap,
            source="custom",
            note=payload.note,
            created_by=auth.admin.id,
        )
        db.add(row)
        created.append(row)

    await db.flush()
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="moderation.keywords.created",
        target_type="moderation_keywords",
        target_id=payload.category,
        after={"created": len(created), "skipped": skipped[:20]},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return [_keyword_item(row) for row in created]


@router.patch("/keywords/{keyword_id}", response_model=KeywordItem)
async def patch_keyword(
    keyword_id: UUID,
    payload: KeywordPatch,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KeywordItem:
    _ensure_role(auth, CONFIG_ROLES)
    row = await db.get(ModerationKeyword, keyword_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="词条不存在")
    if payload.level is not None:
        row.level = payload.level
    if payload.gap is not None:
        row.gap = payload.gap
    if payload.enabled is not None:
        row.enabled = payload.enabled
    if payload.note is not None:
        row.note = payload.note
    await db.commit()
    return _keyword_item(row)


@router.delete("/keywords/{keyword_id}")
async def delete_keyword(
    keyword_id: UUID,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, bool]:
    _ensure_role(auth, CONFIG_ROLES)
    row = await db.get(ModerationKeyword, keyword_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="词条不存在")
    await db.delete(row)
    await db.commit()
    return {"deleted": True}


class AllowlistItem(BaseModel):
    id: UUID
    phrase: str
    normalized: str
    note: str
    created_at: datetime


class AllowlistCreate(BaseModel):
    phrases: list[str] = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=200)


@router.get("/allowlist", response_model=list[AllowlistItem])
async def list_allowlist(
    auth: Annotated[AdminAuth, Depends(require_roles(*CONFIG_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[AllowlistItem]:
    rows = (
        await db.execute(
            select(ModerationAllowlist).order_by(ModerationAllowlist.created_at.desc())
        )
    ).scalars()
    return [
        AllowlistItem(
            id=row.id,
            phrase=row.phrase,
            normalized=row.normalized,
            note=row.note,
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.post("/allowlist", response_model=list[AllowlistItem])
async def create_allowlist(
    payload: AllowlistCreate,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[AllowlistItem]:
    _ensure_role(auth, CONFIG_ROLES)
    created: list[ModerationAllowlist] = []
    for raw in payload.phrases:
        phrase = raw.strip()
        normalized = normalize_text(phrase)
        if not normalized:
            continue
        exists = (
            await db.execute(
                select(ModerationAllowlist.id).where(
                    ModerationAllowlist.normalized == normalized
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        row = ModerationAllowlist(
            phrase=phrase[:64], normalized=normalized[:64], note=payload.note
        )
        db.add(row)
        created.append(row)
    await db.commit()
    return [
        AllowlistItem(
            id=row.id,
            phrase=row.phrase,
            normalized=row.normalized,
            note=row.note,
            created_at=row.created_at,
        )
        for row in created
    ]


@router.delete("/allowlist/{entry_id}")
async def delete_allowlist(
    entry_id: UUID,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, bool]:
    _ensure_role(auth, CONFIG_ROLES)
    row = await db.get(ModerationAllowlist, entry_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="白名单项不存在")
    await db.delete(row)
    await db.commit()
    return {"deleted": True}


class KeywordPreviewRequest(BaseModel):
    text: str = Field(min_length=1, max_length=200)


class KeywordPreviewResponse(BaseModel):
    verdict: str
    normalized: str
    hits: list[dict[str, Any]]


@router.post("/keywords/preview", response_model=KeywordPreviewResponse)
async def preview_keywords(
    payload: KeywordPreviewRequest,
    auth: Annotated[AdminAuth, Depends(require_roles(*CONFIG_ROLES))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> KeywordPreviewResponse:
    """调词前先试一下：既验证能不能拦住，也验证会不会误伤正常昵称。"""
    specs = await orchestrator.load_keyword_specs(db)
    allowlist = await orchestrator.load_allowlist(db)
    from app.services.moderation.keywords import evaluate_text

    evaluation = evaluate_text(payload.text, specs, allowlist)
    return KeywordPreviewResponse(
        verdict=evaluation.verdict,
        normalized=evaluation.normalized,
        hits=[
            {
                "word": hit.word,
                "category": hit.category,
                "level": hit.level,
                "mode": hit.mode,
                "matched": hit.matched,
            }
            for hit in evaluation.hits
        ]
        + [
            {
                "word": f"rule:{rule.rule}",
                "category": rule.category,
                "level": rule.level,
                "mode": "rule",
                "matched": rule.matched,
            }
            for rule in evaluation.rule_hits
        ],
    )
