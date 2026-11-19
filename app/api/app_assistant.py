from datetime import date as Date
from datetime import datetime, timezone
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.app_dependencies import AppAuth, get_current_app_auth
from app.core.db import get_session
from app.core.redis import redis
from app.models.assistant import AssistantUsage
from app.services import assistant as assistant_service
from app.services import membership as membership_service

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
        created_at=datetime.now(timezone.utc),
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


async def _consume_quota(
    db: AsyncSession, user_id: UUID, kind: str, day: Date
) -> None:
    key = f"assistant:{kind}:{user_id}:{day.isoformat()}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60 * 60 * 48)
    except Exception:
        return
    limit = await membership_service.assistant_limit_for_user(db, user_id)
    if count > limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="今天的 AI 助手次数已用完，Pro 会员每日额度更高",
        )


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
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PlanOut:
    day = payload.date or Date.today()
    await _consume_quota(db, auth.user.id, "plan", day)
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    result = await assistant_service.generate_plan(db, auth.user.id, day, usage=usage)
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
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ChatOut:
    await _consume_quota(db, auth.user.id, "chat", Date.today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    reply, actions, source = await assistant_service.chat(
        db,
        auth.user.id,
        [(message.role, message.content) for message in payload.messages],
        usage=usage,
    )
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
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BreakdownOut:
    await _consume_quota(db, auth.user.id, "breakdown", Date.today())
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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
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
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BrainDumpOut:
    await _consume_quota(db, auth.user.id, "brain_dump", Date.today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    tasks, source = await assistant_service.brain_dump(
        db, auth.user.id, payload.text, usage=usage
    )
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
    auth: Annotated[AppAuth, Depends(get_current_app_auth)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> RebalanceOut:
    await _consume_quota(db, auth.user.id, "rebalance", Date.today())
    started = perf_counter()
    usage = assistant_service.LLMUsage()
    summary, moves, source = await assistant_service.rebalance(
        db, auth.user.id, usage=usage
    )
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
