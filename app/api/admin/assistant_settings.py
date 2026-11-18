import json
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.dependencies import (
    AdminAuth,
    get_client_ip,
    get_user_agent,
    require_csrf,
    require_roles,
)
from app.core.db import get_session
from app.services.assistant_settings import (
    AssistantModelList,
    AssistantSettings,
    AssistantSettingsUpdate,
    AssistantSettingsView,
    get_assistant_settings,
    get_assistant_settings_view,
    list_assistant_models,
    normalize_base_url,
    probe_assistant,
    save_assistant_settings,
)
from app.services.audit import record_audit

router = APIRouter(prefix="/settings", tags=["admin-settings"])


class AssistantTestResponse(BaseModel):
    status: Literal["ok"]
    message: str
    model: str
    model_count: int
    latency_ms: float


class AssistantModelsRequest(BaseModel):
    base_url: str | None = None
    api_key: str | None = None


def _ensure_config_role(auth: AdminAuth) -> None:
    if auth.admin.role not in ("superadmin", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有操作权限")


def _models_error(exc: Exception) -> HTTPException:
    if isinstance(exc, json.JSONDecodeError):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="AI 服务返回了无法解析的数据"
        )
    if isinstance(exc, ValueError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, httpx.HTTPStatusError):
        detail = (
            "API Key 无效或无权限"
            if exc.response.status_code in (401, 403)
            else f"AI 服务返回 {exc.response.status_code}"
        )
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail="无法连接 AI 服务，请检查地址与网络"
    )


def _with_overrides(
    config: AssistantSettings, payload: AssistantModelsRequest
) -> AssistantSettings:
    updates: dict[str, object] = {}
    if payload.base_url and payload.base_url.strip():
        updates["base_url"] = normalize_base_url(payload.base_url)
    api_key = (payload.api_key or "").strip()
    if api_key:
        updates["api_key"] = SecretStr(api_key)
    return config.model_copy(update=updates) if updates else config


@router.get("/assistant", response_model=AssistantSettingsView)
async def read_assistant_settings(
    auth: Annotated[AdminAuth, Depends(require_roles("superadmin", "admin"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AssistantSettingsView:
    return await get_assistant_settings_view(db)


@router.put("/assistant", response_model=AssistantSettingsView)
async def update_assistant_settings(
    payload: AssistantSettingsUpdate,
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AssistantSettingsView:
    _ensure_config_role(auth)
    after, before = await save_assistant_settings(db, payload, updated_by=auth.admin.id)
    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.assistant.updated",
        target_type="app_settings",
        target_id="assistant",
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return after


@router.post("/assistant/models", response_model=AssistantModelList)
async def read_assistant_models(
    payload: AssistantModelsRequest,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AssistantModelList:
    _ensure_config_role(auth)
    try:
        config = _with_overrides(await get_assistant_settings(db), payload)
        return await list_assistant_models(config)
    except (json.JSONDecodeError, ValueError, httpx.HTTPError) as exc:
        raise _models_error(exc) from exc


@router.post("/assistant/test", response_model=AssistantTestResponse)
async def test_assistant_settings(
    request: Request,
    auth: Annotated[AdminAuth, Depends(require_csrf)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AssistantTestResponse:
    _ensure_config_role(auth)
    config = await get_assistant_settings(db)
    try:
        result = await probe_assistant(config)
    except (json.JSONDecodeError, ValueError, httpx.HTTPError) as exc:
        raise _models_error(exc) from exc

    await record_audit(
        db,
        admin_user_id=auth.admin.id,
        action="settings.assistant.tested",
        target_type="assistant",
        target_id=config.model,
        after={"model": config.model, "model_count": result.model_count},
        ip=get_client_ip(request),
        user_agent=get_user_agent(request),
    )
    await db.commit()
    return AssistantTestResponse(
        status="ok",
        message="AI 服务连接正常",
        model=config.model,
        model_count=result.model_count,
        latency_ms=result.latency_ms,
    )
