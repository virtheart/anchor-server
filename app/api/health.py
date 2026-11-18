import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx
from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.rabbit import ping_rabbitmq
from app.core.redis import redis
from app.services.s3_media import ObjectStorageNotConfigured, ping_bucket
from app.services.storage_settings import get_storage_settings

router = APIRouter(tags=["health"])

Check = Callable[[], Awaitable[None]]


async def _timed(name: str, check: Check) -> tuple[str, dict[str, object]]:
    started = time.perf_counter()
    try:
        await check()
        return name, {
            "ok": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except Exception as exc:  # 健康检查要报告失败，不能把异常抛给客户端
        return name, {
            "ok": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        }


async def _check_postgres() -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _check_redis() -> None:
    await redis.ping()


async def _check_meilisearch() -> None:
    async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
        response = await client.get(
            f"{settings.meili_url.rstrip('/')}/health",
            headers={"Authorization": f"Bearer {settings.meili_master_key}"},
        )
        response.raise_for_status()


async def _check_rabbitmq() -> None:
    await ping_rabbitmq()


async def _check_s3() -> None:
    async with SessionLocal() as session:
        config = await get_storage_settings(session)
    if not config.ready:
        raise ObjectStorageNotConfigured("对象存储未配置")
    await ping_bucket(config)


@router.get("/health")
async def liveness() -> dict[str, str]:
    return {
        "status": "ok",
        "service": settings.app_name,
        "version": settings.app_version,
        "env": settings.env,
    }


async def dependency_checks() -> dict[str, dict[str, object]]:
    checks = await asyncio.gather(
        _timed("postgres", _check_postgres),
        _timed("redis", _check_redis),
        _timed("meilisearch", _check_meilisearch),
        _timed("rabbitmq", _check_rabbitmq),
        _timed("s3", _check_s3),
    )
    return dict(checks)


CRITICAL_CHECKS = ("postgres", "redis", "meilisearch", "rabbitmq")


def checks_healthy(result: dict[str, dict[str, object]]) -> bool:
    return all(bool(result[name].get("ok")) for name in CRITICAL_CHECKS)


@router.get("/health/deps")
async def dependencies(response: Response) -> dict[str, object]:
    result = await dependency_checks()
    healthy = checks_healthy(result)
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if healthy else "degraded", "checks": result}
