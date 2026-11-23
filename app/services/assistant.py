from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_user import AppUserProfile
from app.models.task import Project, Task
from app.services.assistant_settings import AssistantSettings, get_assistant_settings

LUNCH_START = 12 * 60
LUNCH_MINUTES = 60
BUFFER_MINUTES = 10
FALLBACK_TIMEZONE = "Asia/Shanghai"


@dataclass(slots=True)
class PlanBlock:
    start: time
    duration_minutes: int
    kind: str
    title: str
    task_id: UUID | None = None


@dataclass(slots=True)
class PlanResult:
    summary: str
    blocks: list[PlanBlock]
    source: str


@dataclass(slots=True)
class LLMUsage:
    model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _clock(minutes: int) -> time:
    return time(hour=(minutes // 60) % 24, minute=minutes % 60)


def _parse_clock(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


async def open_tasks_for(db: AsyncSession, user_id: UUID, day: date) -> list[Task]:
    result = await db.execute(
        select(Task)
        .where(
            Task.app_user_id == user_id,
            Task.scheduled_on == day,
            Task.deleted_at.is_(None),
            Task.completed_at.is_(None),
            Task.skipped_at.is_(None),
        )
        .order_by(Task.priority, Task.scheduled_time, Task.position)
    )
    return list(result.scalars())


async def work_window(db: AsyncSession, user_id: UUID) -> tuple[time, time]:
    profile = await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id == user_id))
    if profile is None:
        return time(9, 0), time(18, 0)
    return profile.work_start, profile.work_end


def _ordered(tasks: list[Task]) -> list[Task]:
    return sorted(
        tasks,
        key=lambda task: (
            task.priority,
            not task.is_highlighted,
            _minutes(task.scheduled_time) if task.scheduled_time else 24 * 60,
            task.position,
        ),
    )


def _kind_of(task: Task) -> str:
    return "focus" if task.priority <= 2 else "task"


def _duration_for(task: Task, proposed: int | None = None) -> int:
    duration = task.duration_minutes or proposed or (60 if task.priority <= 2 else 30)
    return max(10, min(duration, 180))


def _overlaps(start: int, end: int, other_start: int, other_end: int) -> bool:
    return start < other_end and other_start < end


def _first_free(
    start_at: int, duration: int, limit: int, busy: list[tuple[int, int]]
) -> int | None:
    """从 [start_at] 起找第一个能放下 [duration] 且不碰 [busy] 的位置。"""
    candidate = start_at
    while candidate + duration <= limit:
        conflict = next(
            (
                (begin, end)
                for begin, end in busy
                if candidate < end and begin < candidate + duration
            ),
            None,
        )
        if conflict is None:
            return candidate
        candidate = conflict[1] + BUFFER_MINUTES
    return None


def heuristic_plan(tasks: list[Task], start: time, end: time) -> PlanResult:
    if not tasks:
        return PlanResult(
            summary="今天没有待办任务，可以留出整块时间做自己想做的事。",
            blocks=[],
            source="heuristic",
        )

    start_min, end_min = _minutes(start), _minutes(end)
    fixed = sorted(
        (task for task in tasks if task.scheduled_time is not None),
        key=lambda task: (_minutes(task.scheduled_time), task.priority, task.position),
    )
    blocks: list[PlanBlock] = []
    busy: list[tuple[int, int]] = []

    # 用户自己定好时间的任务原样落位，作为当天时间轴的锚点。
    for task in fixed:
        begin = _minutes(task.scheduled_time)
        span = _duration_for(task)
        blocks.append(
            PlanBlock(
                start=_clock(begin),
                duration_minutes=span,
                kind=_kind_of(task),
                title=task.title,
                task_id=task.id,
            )
        )
        busy.append((begin, begin + span))

    lunch = (LUNCH_START, LUNCH_START + LUNCH_MINUTES)
    lunch_free = (
        start_min < LUNCH_START
        and lunch[1] <= end_min
        and not any(_overlaps(lunch[0], lunch[1], begin, finish) for begin, finish in busy)
    )
    if lunch_free:
        busy.append(lunch)

    cursor = start_min
    unscheduled = 0
    filled_after_lunch = False
    for task in _ordered([task for task in tasks if task.scheduled_time is None]):
        span = _duration_for(task)
        slot = _first_free(cursor, span, end_min, busy)
        if slot is None:
            unscheduled += 1
            continue
        blocks.append(
            PlanBlock(
                start=_clock(slot),
                duration_minutes=span,
                kind=_kind_of(task),
                title=task.title,
                task_id=task.id,
            )
        )
        busy.append((slot, slot + span))
        cursor = slot + span + BUFFER_MINUTES
        if slot >= lunch[1]:
            filled_after_lunch = True

    if lunch_free and filled_after_lunch:
        blocks.append(
            PlanBlock(
                start=_clock(LUNCH_START),
                duration_minutes=LUNCH_MINUTES,
                kind="break",
                title="午休",
            )
        )
    blocks.sort(key=lambda block: _minutes(block.start))

    summary = f"今天有 {len(tasks)} 个待办。"
    if fixed:
        summary += f"其中 {len(fixed)} 个已按你设定的时间保留，其余任务排进空档。"
    else:
        summary += (
            f"按优先级排进 {start.strftime('%H:%M')}-{end.strftime('%H:%M')}，"
            "先专注高优先级任务，再用碎片时间处理其余事项。"
        )
    if unscheduled:
        summary += f"有 {unscheduled} 个任务放不下，建议顺延到明天。"
    return PlanResult(summary=summary, blocks=blocks, source="heuristic")


def _prompt(day: date, tasks: list[Task], start: time, end: time) -> str:
    items = [
        {
            "task_id": str(task.id),
            "title": task.title,
            "priority": task.priority,
            "duration_minutes": task.duration_minutes,
            "scheduled_time": (
                task.scheduled_time.strftime("%H:%M") if task.scheduled_time else None
            ),
            "is_highlighted": task.is_highlighted,
            "project_id": str(task.project_id) if task.project_id else None,
        }
        for task in tasks
    ]
    return (
        "你是 Anchor 的每日计划助手。请根据用户的待办任务和工作时间，生成一份"
        "现实可执行的时间表。\n"
        f"日期：{day.isoformat()}；工作时间：{start.strftime('%H:%M')}-"
        f"{end.strftime('%H:%M')}。\n"
        f"待办任务：{json.dumps(items, ensure_ascii=False)}\n"
        "规则：\n"
        "1. 只能使用给定任务，task_id 必须原样来自列表，不得编造任务；每个任务最多出现一次。\n"
        "2. scheduled_time 不为 null 的任务是用户已定好时间的固定安排：start 必须与"
        "该时间完全一致，时长优先用 duration_minutes；不得移动、拆分，也不能与其他块重叠。"
        "它们就是时间轴上的锚点，其余任务要绕着它们排。\n"
        "3. 没有 scheduled_time 的任务才由你按优先级安排，必须落在工作时间内，"
        "且不得与固定安排重叠。若新安排跨越 12:00，安排一个 60 分钟的午休块"
        "（kind=break，task_id=null），午休也不要压住固定安排。\n"
        "4. 优先级 1-2 的任务优先安排为 focus（45-90 分钟）；其余 kind=task"
        "（20-45 分钟）；相邻块之间留 5-10 分钟缓冲。\n"
        "5. 最多 10 个块；放不下的任务不要硬塞。\n"
        "6. summary 用一句中文概括今天的节奏，并说明已按原时间保留了哪些固定安排。\n"
        '只返回 JSON：{"summary": "...", "blocks": [{"task_id": "...", '
        '"start": "09:00", "duration_minutes": 60, "kind": "focus"}]}'
    )


def _parse_payload(
    payload: object, tasks: list[Task], start: time, end: time
) -> tuple[str, list[PlanBlock]] | None:
    if not isinstance(payload, dict):
        return None
    raw_blocks = payload.get("blocks")
    if not isinstance(raw_blocks, list):
        return None
    by_id = {str(task.id): task for task in tasks}
    start_min, end_min = _minutes(start), _minutes(end)
    seen: set[str] = set()
    fixed_blocks: list[PlanBlock] = []
    flexible_blocks: list[PlanBlock] = []
    break_blocks: list[PlanBlock] = []

    for raw in raw_blocks:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("kind")
        if kind not in {"focus", "task", "break"}:
            continue
        proposed_start = _parse_clock(raw.get("start"))
        proposed_duration = raw.get("duration_minutes")
        if proposed_start is None or not isinstance(proposed_duration, int):
            continue
        proposed_duration = max(10, min(proposed_duration, 180))
        if kind == "break":
            if proposed_start < start_min or proposed_start + proposed_duration > end_min:
                continue
            break_blocks.append(
                PlanBlock(
                    start=_clock(proposed_start),
                    duration_minutes=proposed_duration,
                    kind="break",
                    title="午休",
                )
            )
            continue
        task_id = raw.get("task_id")
        task = by_id.get(task_id) if isinstance(task_id, str) else None
        if task is None or str(task.id) in seen:
            continue
        seen.add(str(task.id))
        if task.scheduled_time is not None:
            # 已定好时间的任务不接受模型改时间：钉回用户设定的时刻。
            begin = _minutes(task.scheduled_time)
            fixed_blocks.append(
                PlanBlock(
                    start=_clock(begin),
                    duration_minutes=_duration_for(task, proposed_duration),
                    kind=_kind_of(task),
                    title=task.title,
                    task_id=task.id,
                )
            )
            continue
        if proposed_start < start_min or proposed_start + proposed_duration > end_min:
            continue
        flexible_blocks.append(
            PlanBlock(
                start=_clock(proposed_start),
                duration_minutes=proposed_duration,
                kind=kind,
                title=task.title,
                task_id=task.id,
            )
        )

    if not fixed_blocks and not flexible_blocks and not break_blocks:
        return None

    # 模型漏掉的固定安排也要出现在计划里，不能因为没排就消失。
    for task in tasks:
        if task.scheduled_time is None or str(task.id) in seen:
            continue
        seen.add(str(task.id))
        begin = _minutes(task.scheduled_time)
        fixed_blocks.append(
            PlanBlock(
                start=_clock(begin),
                duration_minutes=_duration_for(task),
                kind=_kind_of(task),
                title=task.title,
                task_id=task.id,
            )
        )

    blocks: list[PlanBlock] = []

    def _fits(block: PlanBlock) -> bool:
        begin = _minutes(block.start)
        finish = begin + block.duration_minutes
        return not any(
            _overlaps(
                begin,
                finish,
                _minutes(other.start),
                _minutes(other.start) + other.duration_minutes,
            )
            for other in blocks
        )

    # 固定安排优先级最高，其余块撞上锚点就舍弃，避免把时间写成重叠。
    for block in sorted(fixed_blocks, key=lambda item: _minutes(item.start)):
        if _fits(block):
            blocks.append(block)
    for block in sorted(flexible_blocks, key=lambda item: _minutes(item.start)):
        if _fits(block):
            blocks.append(block)
    for block in sorted(break_blocks, key=lambda item: _minutes(item.start)):
        if _fits(block):
            blocks.append(block)

    if not blocks:
        return None
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = f"今天有 {len(tasks)} 个待办，已安排好时间线。"
    blocks.sort(key=lambda block: _minutes(block.start))
    return summary.strip()[:240], blocks


def _token_count(value: object) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None


def _parse_deepseek_response(
    data: object, usage: LLMUsage | None, fallback_model: str
) -> object | None:
    if not isinstance(data, dict):
        return None
    if usage is not None:
        raw_usage = data.get("usage")
        raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
        model = data.get("model")
        usage.model = model if isinstance(model, str) else fallback_model
        usage.prompt_tokens = _token_count(raw_usage.get("prompt_tokens"))
        usage.completion_tokens = _token_count(raw_usage.get("completion_tokens"))
    content = data["choices"][0]["message"]["content"]
    if not isinstance(content, str):
        return None
    return json.loads(content)


async def _request_deepseek(config: AssistantSettings, prompt: str) -> dict[str, object]:
    """发一次聊天补全请求；失败会抛异常，交给调用方决定降级方式。"""
    api_key = config.secret_value
    if not config.enabled or not api_key:
        raise RuntimeError("AI 助手未启用或缺少 API Key")
    url = f"{config.base_url.rstrip('/')}/chat/completions"
    body = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": "你只输出合法 JSON，不输出多余文字。"},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
        "max_tokens": 900,
    }
    async with httpx.AsyncClient(timeout=config.timeout_seconds, trust_env=False) as client:
        response = await client.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError("AI 响应格式不正确")
    return data


async def _call_deepseek(
    config: AssistantSettings, prompt: str, usage: LLMUsage | None = None
) -> object | None:
    try:
        data = await _request_deepseek(config, prompt)
        return _parse_deepseek_response(data, usage, config.model)
    except Exception:
        return None


async def generate_plan(
    db: AsyncSession, user_id: UUID, day: date, *, usage: LLMUsage | None = None
) -> PlanResult:
    tasks = await open_tasks_for(db, user_id, day)
    start, end = await work_window(db, user_id)
    if not tasks:
        return heuristic_plan(tasks, start, end)

    payload = await _call_deepseek(
        await get_assistant_settings(db), _prompt(day, tasks, start, end), usage
    )
    parsed = _parse_payload(payload, tasks, start, end)
    if parsed is None:
        return heuristic_plan(tasks, start, end)
    summary, blocks = parsed
    return PlanResult(summary=summary, blocks=blocks, source="deepseek")


@dataclass(slots=True)
class AssistantContext:
    zone: ZoneInfo
    today: date
    now: datetime
    work_start: time
    work_end: time
    tasks: list[Task]
    projects: list[Project]


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or FALLBACK_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(FALLBACK_TIMEZONE)


def _task_item(task: Task) -> dict[str, object]:
    return {
        "task_id": str(task.id),
        "title": task.title,
        "description": (task.description or "")[:200],
        "scheduled_on": task.scheduled_on.isoformat() if task.scheduled_on else None,
        "scheduled_time": (task.scheduled_time.strftime("%H:%M") if task.scheduled_time else None),
        "priority": task.priority,
        "duration_minutes": task.duration_minutes,
        "project_id": str(task.project_id) if task.project_id else None,
        "project": task.project.name if task.project else None,
    }


async def load_context(db: AsyncSession, user_id: UUID) -> AssistantContext:
    profile = await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id == user_id))
    zone = _zone(profile.timezone if profile else None)
    now = datetime.now(zone)
    today = now.date()
    work_start = profile.work_start if profile else time(9, 0)
    work_end = profile.work_end if profile else time(18, 0)

    tasks = list(
        (
            await db.scalars(
                select(Task)
                .where(
                    Task.app_user_id == user_id,
                    Task.deleted_at.is_(None),
                    Task.completed_at.is_(None),
                    Task.skipped_at.is_(None),
                    or_(
                        Task.scheduled_on.is_(None),
                        Task.scheduled_on >= today - timedelta(days=7),
                        Task.scheduled_on <= today + timedelta(days=14),
                    ),
                )
                .order_by(Task.priority, Task.scheduled_on, Task.scheduled_time, Task.position)
                .limit(80)
            )
        ).all()
    )
    projects = list(
        (
            await db.scalars(
                select(Project)
                .where(Project.app_user_id == user_id, Project.deleted_at.is_(None))
                .order_by(Project.position, Project.created_at)
            )
        ).all()
    )
    return AssistantContext(
        zone=zone,
        today=today,
        now=now,
        work_start=work_start,
        work_end=work_end,
        tasks=tasks,
        projects=projects,
    )


def _parse_date(raw: object, ctx: AssistantContext, *, max_days: int = 365) -> date | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = date.fromisoformat(raw.strip())
    except ValueError:
        return None
    if value < ctx.today - timedelta(days=7) or value > ctx.today + timedelta(days=max_days):
        return None
    return value


def _validated_actions(raw: object, ctx: AssistantContext) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        return []
    by_id = {str(task.id): task for task in ctx.tasks}
    projects = {str(project.id): project for project in ctx.projects}
    actions: list[dict[str, object]] = []
    seen: set[tuple[object, ...]] = set()
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "create_task":
            title = item.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            title = title.strip()[:500]
            scheduled_on = _parse_date(item.get("scheduled_on"), ctx)
            start = _parse_clock(item.get("scheduled_time"))
            if start is None:
                scheduled_time = None
            elif scheduled_on is None:
                continue
            else:
                scheduled_time = _clock(start).strftime("%H:%M")
            priority = item.get("priority")
            priority = priority if isinstance(priority, int) and 1 <= priority <= 4 else 4
            project_id = item.get("project_id")
            project_id = (
                project_id if isinstance(project_id, str) and project_id in projects else None
            )
            key = ("create_task", title, scheduled_on, scheduled_time)
            if key in seen:
                continue
            seen.add(key)
            actions.append(
                {
                    "type": "create_task",
                    "task_id": None,
                    "title": title,
                    "scheduled_on": scheduled_on,
                    "scheduled_time": scheduled_time,
                    "priority": priority,
                    "project_id": project_id,
                }
            )
            continue

        task_id = item.get("task_id")
        task = by_id.get(task_id) if isinstance(task_id, str) else None
        if task is None:
            continue
        if kind == "move_task":
            scheduled_on = _parse_date(item.get("scheduled_on"), ctx)
            if scheduled_on is None:
                continue
            start = _parse_clock(item.get("scheduled_time"))
            scheduled_time = _clock(start).strftime("%H:%M") if start is not None else None
            key = ("move_task", str(task.id), scheduled_on, scheduled_time)
            if key in seen:
                continue
            seen.add(key)
            actions.append(
                {
                    "type": "move_task",
                    "task_id": str(task.id),
                    "title": task.title,
                    "scheduled_on": scheduled_on,
                    "scheduled_time": scheduled_time,
                    "priority": None,
                    "project_id": None,
                }
            )
        elif kind == "complete_task":
            key = ("complete_task", str(task.id))
            if key in seen:
                continue
            seen.add(key)
            actions.append(
                {
                    "type": "complete_task",
                    "task_id": str(task.id),
                    "title": task.title,
                    "scheduled_on": None,
                    "scheduled_time": None,
                    "priority": None,
                    "project_id": None,
                }
            )
        elif kind == "set_priority":
            priority = item.get("priority")
            if not isinstance(priority, int) or not 1 <= priority <= 4:
                continue
            key = ("set_priority", str(task.id), priority)
            if key in seen:
                continue
            seen.add(key)
            actions.append(
                {
                    "type": "set_priority",
                    "task_id": str(task.id),
                    "title": task.title,
                    "scheduled_on": None,
                    "scheduled_time": None,
                    "priority": priority,
                    "project_id": None,
                }
            )
    return actions


def _chat_prompt(ctx: AssistantContext, messages: list[tuple[str, str]]) -> str:
    items = [_task_item(task) for task in ctx.tasks]
    projects = [{"project_id": str(project.id), "name": project.name} for project in ctx.projects]
    history = "\n".join(f"{role}: {content}" for role, content in messages[-8:])
    return (
        "你是 Anchor 待办 App 的中文规划助手，只处理与任务、日程、习惯和专注相关的问题。\n"
        f"当前时间：{ctx.now.strftime('%Y-%m-%d %H:%M')}，星期{ctx.now.isoweekday()}，"
        f"时区 {ctx.zone.key}。\n"
        f"工作时间：{ctx.work_start.strftime('%H:%M')}-{ctx.work_end.strftime('%H:%M')}。\n"
        f"可用任务：{json.dumps(items, ensure_ascii=False)}\n"
        f"可用项目：{json.dumps(projects, ensure_ascii=False)}\n"
        f"对话：\n{history}\n"
        "规则：\n"
        "1. 回答简洁、可执行，不要编造用户没有的任务或项目。\n"
        "2. 需要改任务时给出 actions，只能使用列表中的 task_id / project_id。\n"
        "3. 日期用 YYYY-MM-DD，时间用 HH:MM；move_task 必须给 scheduled_on。\n"
        "4. actions 最多 8 条，没有动作就返回空数组。\n"
        '5. 只返回 JSON：{"reply": "...", "actions": [{"type": "move_task", '
        '"task_id": "...", "scheduled_on": "2026-11-18", "scheduled_time": null}]}。'
        " 允许 type：move_task / complete_task / set_priority / create_task；"
        "create_task 需 title，可选 scheduled_on / scheduled_time / priority / project_id。"
    )


def _chat_fallback(ctx: AssistantContext) -> str:
    open_today = [task for task in ctx.tasks if task.scheduled_on == ctx.today]
    overdue = [task for task in ctx.tasks if task.scheduled_on and task.scheduled_on < ctx.today]
    unscheduled = [task for task in ctx.tasks if task.scheduled_on is None]
    if not open_today and not overdue and not unscheduled:
        return "今天没有未完成的任务，可以留一点时间做复盘或安排明天。"
    parts = [f"今天还有 {len(open_today)} 个待办"]
    if overdue:
        parts.append(f"其中 {len(overdue)} 个已逾期")
    if unscheduled:
        parts.append(f"收件箱里还有 {len(unscheduled)} 个未排期任务")
    top = sorted(open_today, key=lambda task: task.priority)[:3]
    if top:
        names = "、".join(task.title for task in top)
        parts.append(f"建议先处理：{names}")
    return "，".join(parts) + "。"


async def chat(
    db: AsyncSession,
    user_id: UUID,
    messages: list[tuple[str, str]],
    *,
    usage: LLMUsage | None = None,
) -> tuple[str, list[dict[str, object]], str]:
    ctx = await load_context(db, user_id)
    payload = await _call_deepseek(
        await get_assistant_settings(db), _chat_prompt(ctx, messages), usage
    )
    if isinstance(payload, dict):
        reply = payload.get("reply")
        if isinstance(reply, str) and reply.strip():
            return reply.strip()[:1200], _validated_actions(payload.get("actions"), ctx), "deepseek"
    return _chat_fallback(ctx), [], "heuristic"


def _breakdown_prompt(title: str, description: str) -> str:
    return (
        "你是任务拆解助手。把下面的任务拆成 2-6 个可执行步骤，每步 5-120 分钟，"
        "步骤之间按执行顺序排列，不要重复任务本身。\n"
        f"任务：{title}\n描述：{description or '无'}\n"
        '只返回 JSON：{"summary": "一句中文概括", '
        '"steps": [{"title": "步骤", "minutes": 25}]}。'
    )


def _parse_steps(payload: object) -> tuple[str, list[dict[str, object]]] | None:
    if not isinstance(payload, dict):
        return None
    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list):
        return None
    steps: list[dict[str, object]] = []
    for item in raw_steps[:6]:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        minutes = item.get("minutes")
        if not isinstance(title, str) or not title.strip():
            continue
        if not isinstance(minutes, int):
            minutes = 25
        steps.append(
            {
                "title": title.strip()[:240],
                "minutes": max(5, min(minutes, 120)),
            }
        )
    if len(steps) < 2:
        return None
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = f"已拆成 {len(steps)} 个步骤。"
    return summary.strip()[:240], steps


def _fallback_steps(title: str) -> tuple[str, list[dict[str, object]]]:
    short = title.strip()[:40] or "这个任务"
    steps = [
        {"title": f"明确「{short}」的目标与完成标准", "minutes": 15},
        {"title": "收集所需资料与信息", "minutes": 25},
        {"title": "完成核心内容 / 初稿", "minutes": 45},
        {"title": "检查并收尾", "minutes": 15},
    ]
    return f"先拆成 {len(steps)} 步，从明确目标开始。", steps


async def breakdown(
    db: AsyncSession,
    user_id: UUID,
    *,
    task_id: UUID | None,
    title: str | None,
    description: str | None,
    usage: LLMUsage | None = None,
) -> tuple[str, list[dict[str, object]], str, Task | None]:
    task: Task | None = None
    if task_id is not None:
        task = await db.scalar(
            select(Task).where(
                Task.id == task_id,
                Task.app_user_id == user_id,
                Task.deleted_at.is_(None),
            )
        )
        if task is None:
            raise LookupError("任务不存在")
        title = task.title
        description = task.description
    final_title = (title or "").strip()
    if not final_title:
        raise ValueError("请选择或输入要拆解的任务")
    payload = await _call_deepseek(
        await get_assistant_settings(db),
        _breakdown_prompt(final_title, description or ""),
        usage,
    )
    parsed = _parse_steps(payload)
    if parsed is not None:
        summary, steps = parsed
        return summary, steps, "deepseek", task
    summary, steps = _fallback_steps(final_title)
    return summary, steps, "heuristic", task


def _dump_prompt(text: str, ctx: AssistantContext) -> str:
    projects = [{"project_id": str(project.id), "name": project.name} for project in ctx.projects]
    return (
        "你是 Brain dump 整理助手。把用户的一段随手记录拆成独立任务，保留原意，"
        "不要编造新任务。\n"
        f"今天：{ctx.today.isoformat()}。可用项目：{json.dumps(projects, ensure_ascii=False)}\n"
        f"记录：{text}\n"
        "规则：\n"
        "1. 最多 10 条任务，标题不超过 200 字。\n"
        "2. 只有明确出现日期/时间时才填写 scheduled_on / scheduled_time，否则为 null。\n"
        "3. priority 1-4，默认 4；project_id 只能来自可用项目。\n"
        '只返回 JSON：{"tasks": [{"title": "...", "scheduled_on": null, '
        '"scheduled_time": null, "priority": 4, "project_id": null}]}。'
    )


def _parse_dump_tasks(payload: object, ctx: AssistantContext) -> list[dict[str, object]] | None:
    if not isinstance(payload, dict):
        return None
    raw_tasks = payload.get("tasks")
    if not isinstance(raw_tasks, list):
        return None
    project_ids = {str(project.id) for project in ctx.projects}
    tasks: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw_tasks[:10]:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        title = title.strip()[:200]
        if title in seen:
            continue
        seen.add(title)
        scheduled_on = _parse_date(item.get("scheduled_on"), ctx)
        start = _parse_clock(item.get("scheduled_time"))
        if start is None or scheduled_on is None:
            scheduled_time = None
        else:
            scheduled_time = _clock(start).strftime("%H:%M")
        priority = item.get("priority")
        priority = priority if isinstance(priority, int) and 1 <= priority <= 4 else 4
        project_id = item.get("project_id")
        project_id = (
            project_id if isinstance(project_id, str) and project_id in project_ids else None
        )
        tasks.append(
            {
                "title": title,
                "scheduled_on": scheduled_on,
                "scheduled_time": scheduled_time,
                "priority": priority,
                "project_id": project_id,
            }
        )
    return tasks or None


def _fallback_dump_tasks(text: str) -> list[dict[str, object]]:
    parts = re.split(r"[\n;；。]+", text)
    tasks: list[dict[str, object]] = []
    seen: set[str] = set()
    for part in parts:
        title = re.sub(r"^\s*(?:[-*•]|\d+[.、)])\s*", "", part).strip()
        if not title or title in seen:
            continue
        seen.add(title)
        tasks.append(
            {
                "title": title[:200],
                "scheduled_on": None,
                "scheduled_time": None,
                "priority": 4,
                "project_id": None,
            }
        )
        if len(tasks) >= 10:
            break
    return tasks


async def brain_dump(
    db: AsyncSession, user_id: UUID, text: str, *, usage: LLMUsage | None = None
) -> tuple[list[dict[str, object]], str]:
    ctx = await load_context(db, user_id)
    payload = await _call_deepseek(await get_assistant_settings(db), _dump_prompt(text, ctx), usage)
    tasks = _parse_dump_tasks(payload, ctx)
    if tasks:
        return tasks, "deepseek"
    return _fallback_dump_tasks(text), "heuristic"


def _task_minutes(task: Task) -> int:
    if task.duration_minutes:
        return task.duration_minutes
    return 60 if task.priority <= 2 else 30


def _rebalance_prompt(ctx: AssistantContext, tasks: list[Task]) -> str:
    loads: dict[str, int] = {}
    for offset in range(7):
        day = ctx.today + timedelta(days=offset)
        loads[day.isoformat()] = sum(
            _task_minutes(task) for task in tasks if task.scheduled_on == day
        )
    work_minutes = max(
        60,
        (ctx.work_end.hour * 60 + ctx.work_end.minute)
        - (ctx.work_start.hour * 60 + ctx.work_start.minute),
    )
    items = [_task_item(task) for task in tasks]
    return (
        "你是日程平衡助手。下面是未来 7 天已排期任务和每天预计工作量。\n"
        f"今天：{ctx.today.isoformat()}；每天可用工作时间约 {work_minutes} 分钟。\n"
        f"每天负荷：{json.dumps(loads, ensure_ascii=False)}\n"
        f"任务：{json.dumps(items, ensure_ascii=False)}\n"
        "规则：\n"
        "1. 只移动任务列表中的任务，不要改标题；优先移动低优先级任务。\n"
        "2. 目标日期必须在未来 7 天内，且不能是原日期。\n"
        "3. 最多移动 4 个任务；如果负荷已经均衡，moves 返回空数组。\n"
        '4. 只返回 JSON：{"summary": "...", "moves": [{"task_id": "...", '
        '"scheduled_on": "2026-11-19", "scheduled_time": null}]}。'
    )


def _parse_moves(
    payload: object, ctx: AssistantContext, tasks: list[Task]
) -> tuple[str, list[dict[str, object]]] | None:
    if not isinstance(payload, dict):
        return None
    raw_moves = payload.get("moves")
    if not isinstance(raw_moves, list):
        return None
    by_id = {str(task.id): task for task in tasks}
    moves: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw_moves[:4]:
        if not isinstance(item, dict):
            continue
        task = by_id.get(item.get("task_id")) if isinstance(item.get("task_id"), str) else None
        target = _parse_date(item.get("scheduled_on"), ctx, max_days=7)
        if task is None or target is None or target == task.scheduled_on or str(task.id) in seen:
            continue
        seen.add(str(task.id))
        start = _parse_clock(item.get("scheduled_time"))
        moves.append(
            {
                "task_id": str(task.id),
                "title": task.title,
                "from_on": task.scheduled_on,
                "to_on": target,
                "scheduled_time": _clock(start).strftime("%H:%M") if start else None,
            }
        )
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = f"建议调整 {len(moves)} 个任务。" if moves else "这几天的任务量已经比较均衡。"
    return summary.strip()[:240], moves


def _fallback_rebalance(
    ctx: AssistantContext, tasks: list[Task]
) -> tuple[str, list[dict[str, object]]]:
    days = [ctx.today + timedelta(days=offset) for offset in range(7)]
    loads = {
        day: sum(_task_minutes(task) for task in tasks if task.scheduled_on == day) for day in days
    }
    work_minutes = max(
        60,
        (ctx.work_end.hour * 60 + ctx.work_end.minute)
        - (ctx.work_start.hour * 60 + ctx.work_start.minute),
    )
    moves: list[dict[str, object]] = []
    moved: set[UUID] = set()
    for day in sorted(days, key=lambda item: loads[item], reverse=True):
        if loads[day] <= work_minutes:
            break
        candidates = sorted(
            (task for task in tasks if task.scheduled_on == day and task.id not in moved),
            key=lambda task: (-task.priority, _task_minutes(task)),
        )
        for task in candidates:
            target = min(days, key=lambda item: loads[item])
            if target == day or loads[target] + _task_minutes(task) > work_minutes:
                continue
            moves.append(
                {
                    "task_id": str(task.id),
                    "title": task.title,
                    "from_on": day,
                    "to_on": target,
                    "scheduled_time": (
                        task.scheduled_time.strftime("%H:%M") if task.scheduled_time else None
                    ),
                }
            )
            moved.add(task.id)
            loads[day] -= _task_minutes(task)
            loads[target] += _task_minutes(task)
            if len(moves) >= 4 or loads[day] <= work_minutes:
                break
    if not moves:
        return "这几天的任务量已经比较均衡，暂时不需要调整。", []
    return f"从高负荷日挪出 {len(moves)} 个任务，给重点事项腾出时间。", moves


async def rebalance(
    db: AsyncSession, user_id: UUID, *, usage: LLMUsage | None = None
) -> tuple[str, list[dict[str, object]], str]:
    ctx = await load_context(db, user_id)
    window_end = ctx.today + timedelta(days=6)
    tasks = [
        task
        for task in ctx.tasks
        if task.scheduled_on is not None and ctx.today <= task.scheduled_on <= window_end
    ]
    if not tasks:
        return "未来 7 天还没有排期任务，先安排几件重要的事再来看平衡。", [], "heuristic"
    payload = await _call_deepseek(
        await get_assistant_settings(db), _rebalance_prompt(ctx, tasks), usage
    )
    parsed = _parse_moves(payload, ctx, tasks)
    if parsed is not None:
        summary, moves = parsed
        return summary, moves, "deepseek"
    summary, moves = _fallback_rebalance(ctx, tasks)
    return summary, moves, "heuristic"
