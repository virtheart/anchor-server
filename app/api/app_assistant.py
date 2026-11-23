from datetime import UTC, datetime
from datetime import date as Date
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, require_beta_cohort
from app.core.db import get_session
from app.models.assistant import AssistantUsage
from app.services import ai_credits
from app.services import assistant as assistant_service
from app.services import membership as membership_service
from app.services.assistant_settings import get_assistant_settings

router = APIRouter(prefix="/app/assistant", tags=["app-assistant"])

AssistantSource = Literal["deepseek", "heuristic"]

# 《人工智能生成合成内容标识办法》要求的隐式标识：随模型结果返回生成主体与编号。
AIGC_PRODUCER = "贵州云轻软网络科技有限公司"


class AigcOut(BaseModel):
    label: Literal["AIGC"] = "AIGC"
    content_producer: str
    produce_id: UUID
    model: str | None = None
    created_at: datetime


def _aigc(
    source: str, usage: assistant_service.LLMUsage
) -> AigcOut | None:
    if source != "deepseek":
        return None
    return AigcOut(
        content_producer=AIGC_PRODUCER,
        produce_id=uuid4(),
        model=usage.model,
        created_at=datetime.now(UTC),
    )



class PlanRequest(BaseModel):
    date: Date | None = None


class PlanBlockOut(BaseModel):
    start: str
    duration_minutes: int
    kind: Literal["focus", "task", "break"]
    title: str
    task_id: UUID | None = None


class PlanOut(BaseModel):
    date: Date
    summary: str
    source: AssistantSource
    blocks: list[PlanBlockOut]
    aigc: AigcOut | None = None


class ChatMessageIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    messages: list[ChatMessageIn] = Field(min_length=1, max_length=10)


class ActionOut(BaseModel):
    type: Literal["move_task", "complete_task", "set_priority", "create_task"]
    task_id: UUID | None = None
    title: str | None = None
    scheduled_on: Date | None = None
    scheduled_time: str | None = None
    priority: int | None = Field(default=None, ge=1, le=4)
    project_id: UUID | None = None


class ChatOut(BaseModel):
    reply: str
    actions: list[ActionOut]
    source: AssistantSource
    aigc: AigcOut | None = None


class BreakdownRequest(BaseModel):
    task_id: UUID | None = None
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def require_target(self) -> "BreakdownRequest":
        if self.task_id is None and not (self.title or "").strip():
            raise ValueError("请选择或输入要拆解的任务")
        return self


class BreakdownStepOut(BaseModel):
    title: str
    minutes: int


class BreakdownOut(BaseModel):
    task_id: UUID | None = None
    summary: str
    steps: list[BreakdownStepOut]
    source: AssistantSource
    aigc: AigcOut | None = None


class BrainDumpRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class DumpTaskOut(BaseModel):
    title: str
    scheduled_on: Date | None = None
    scheduled_time: str | None = None
    priority: int = Field(ge=1, le=4)
    project_id: UUID | None = None


class BrainDumpOut(BaseModel):
    tasks: list[DumpTaskOut]
    source: AssistantSource
    aigc: AigcOut | None = None


class RebalanceMoveOut(BaseModel):
    task_id: UUID
    title: str
    from_on: Date
    to_on: Date
    scheduled_time: str | None = None


class RebalanceOut(BaseModel):
    summary: str
    moves: list[RebalanceMoveOut]
    source: AssistantSource
    aigc: AigcOut | None = None


def _today() -> Date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


async def _consume_quota(
    db: AsyncSession, user_id: UUID, kind: str, day: Date
) -> ai_credits.QuotaCharge:
    settings = await get_assistant_settings(db)
    try:
        return await ai_credits.consume_quota(
            db, user_id, kind, day, free_limit=settings.free_daily_points
        )
    except ai_credits.InsufficientCredits as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "ai_quota_exhausted",
                "message": "今天的免费 AI 点数已用完，购买点数包可继续使用",
                "free_points": settings.free_daily_points,
                "ai_credits": exc.balance,
            },
        ) from exc


async def _refund_quota(db: AsyncSession, charge: ai_credits.QuotaCharge) -> None:
    await charge.refund(db)
    await db.commit()


async def _record_usage(
    db: AsyncSession,
    *,
    user_id: UUID,
    kind: str,
    source: str,
    started: float,
    usage: assistant_service.LLMUsage | None = None,
) -> None:
    db.add(
        AssistantUsage(
            app_user_id=user_id,
            kind=kind,
            source=source,
            model=usage.model if usage and usage.model else None,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
            duration_ms=int((perf_counter() - started) * 1000),
        )
    )
    await db.commit()


@router.post("/plan", response_model=PlanOut)
async def create_plan(
    payload: PlanRequest,
    auth: Annotated[AppAuth, Depends(require_beta_cohort)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PlanOut:
    day = payload.date or _today()
    charge = await _consume_quota(db, auth.user.id, "plan", _today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    try:
        result = await assistant_service.generate_plan(
            db, auth.user.id, day, usage=usage
        )
    except Exception:
        await _refund_quota(db, charge)
        raise
    if result.source != "deepseek" and charge.source == "credits":
        await charge.refund(db)
    await _record_usage(
        db,
        user_id=auth.user.id,
        kind="plan",
        source=result.source,
        started=started,
        usage=usage,
    )
    return PlanOut(
        date=day,
        summary=result.summary,
        source=result.source,
        blocks=[
            PlanBlockOut(
                start=block.start.strftime("%H:%M"),
                duration_minutes=block.duration_minutes,
                kind=block.kind,
                title=block.title,
                task_id=block.task_id,
            )
            for block in result.blocks
        ],
        aigc=_aigc(result.source, usage),
    )


@router.post("/chat", response_model=ChatOut)
async def create_chat(
    payload: ChatRequest,
    auth: Annotated[AppAuth, Depends(require_beta_cohort)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ChatOut:
    charge = await _consume_quota(db, auth.user.id, "chat", _today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    try:
        reply, actions, source = await assistant_service.chat(
            db,
            auth.user.id,
            [(message.role, message.content) for message in payload.messages],
            usage=usage,
        )
    except Exception:
        await _refund_quota(db, charge)
        raise
    if source != "deepseek" and charge.source == "credits":
        await charge.refund(db)
    await _record_usage(
        db,
        user_id=auth.user.id,
        kind="chat",
        source=source,
        started=started,
        usage=usage,
    )
    return ChatOut(
        reply=reply,
        actions=[ActionOut(**action) for action in actions],
        source=source,
        aigc=_aigc(source, usage),
    )


@router.post("/breakdown", response_model=BreakdownOut)
async def create_breakdown(
    payload: BreakdownRequest,
    auth: Annotated[AppAuth, Depends(require_beta_cohort)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BreakdownOut:
    charge = await _consume_quota(db, auth.user.id, "breakdown", _today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    try:
        summary, steps, source, task = await assistant_service.breakdown(
            db,
            auth.user.id,
            task_id=payload.task_id,
            title=payload.title,
            description=payload.description,
            usage=usage,
        )
    except LookupError as exc:
        await _refund_quota(db, charge)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        await _refund_quota(db, charge)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except Exception:
        await _refund_quota(db, charge)
        raise
    if source != "deepseek" and charge.source == "credits":
        await charge.refund(db)
    await _record_usage(
        db,
        user_id=auth.user.id,
        kind="breakdown",
        source=source,
        started=started,
        usage=usage,
    )
    return BreakdownOut(
        task_id=task.id if task else None,
        summary=summary,
        steps=[BreakdownStepOut(**step) for step in steps],
        source=source,
        aigc=_aigc(source, usage),
    )


@router.post("/brain-dump", response_model=BrainDumpOut)
async def create_brain_dump(
    payload: BrainDumpRequest,
    auth: Annotated[AppAuth, Depends(require_beta_cohort)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BrainDumpOut:
    charge = await _consume_quota(db, auth.user.id, "brain_dump", _today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    try:
        tasks, source = await assistant_service.brain_dump(
            db, auth.user.id, payload.text, usage=usage
        )
    except Exception:
        await _refund_quota(db, charge)
        raise
    if source != "deepseek" and charge.source == "credits":
        await charge.refund(db)
    await _record_usage(
        db,
        user_id=auth.user.id,
        kind="brain_dump",
        source=source,
        started=started,
        usage=usage,
    )
    return BrainDumpOut(
        tasks=[DumpTaskOut(**task) for task in tasks],
        source=source,
        aigc=_aigc(source, usage),
    )


@router.post("/rebalance", response_model=RebalanceOut)
async def create_rebalance(
    auth: Annotated[AppAuth, Depends(require_beta_cohort)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> RebalanceOut:
    charge = await _consume_quota(db, auth.user.id, "rebalance", _today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    try:
        summary, moves, source = await assistant_service.rebalance(
            db, auth.user.id, usage=usage
        )
    except Exception:
        await _refund_quota(db, charge)
        raise
    if source != "deepseek" and charge.source == "credits":
        await charge.refund(db)
    await _record_usage(
        db,
        user_id=auth.user.id,
        kind="rebalance",
        source=source,
        started=started,
        usage=usage,
    )
    return RebalanceOut(
        summary=summary,
        moves=[RebalanceMoveOut(**move) for move in moves],
        source=source,
        aigc=_aigc(source, usage),
    )


class QuotaOut(BaseModel):
    plan: str
    lifetime: bool
    free_daily_points: int
    free_points_used: int
    free_points_remaining: int
    ai_credits: int
    costs: dict[str, int]


@router.get("/quota", response_model=QuotaOut)
async def get_quota(
    auth: Annotated[AppAuth, Depends(require_beta_cohort)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> QuotaOut:
    state = await membership_service.membership_state(db, auth.user.id)
    return QuotaOut(
        plan=state.plan,
        lifetime=state.lifetime,
        free_daily_points=state.free_daily_points,
        free_points_used=state.free_points_used,
        free_points_remaining=state.free_points_remaining,
        ai_credits=state.ai_credits,
        costs=ai_credits.AI_KIND_COSTS,
    )
