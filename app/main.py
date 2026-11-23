import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from structlog import get_logger

from app.api.router import api_router
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.logging import configure_logging
from app.core.rate_limit import RateLimitMiddleware
from app.core.redis import redis
from app.services.alerts import run_alert_scheduler
from app.services.assistant_settings import ensure_assistant_settings_seeded
from app.services.backups import run_backup_scheduler
from app.services.membership_notify import run_membership_expiry_scheduler
from app.services.moderation.seed import ensure_builtin_keywords
from app.services.reminders import run_reminder_scheduler
from app.services.storage_settings import ensure_storage_settings_seeded

logger = get_logger(__name__)


async def _seed_settings() -> None:
    try:
        async with SessionLocal() as session:
            if await ensure_storage_settings_seeded(session):
                await session.commit()
                logger.info("已从环境变量导入对象存储配置")
            if await ensure_assistant_settings_seeded(session):
                await session.commit()
                logger.info("已从环境变量导入 AI 助手配置")
            # 官方保留词必须随部署就有，否则刚上线那阵子谁都能冒充官方。
            if await ensure_builtin_keywords(session):
                await session.commit()
                logger.info("已同步官方保留词")
    except Exception as exc:  # 启动阶段允许后台稍后手动配置
        logger.warning("后台配置导入失败", error=type(exc).__name__, detail=str(exc)[:300])


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    await _seed_settings()
    stop_event = asyncio.Event()
    worker = (
        asyncio.create_task(run_reminder_scheduler(stop_event))
        if settings.reminder_worker_enabled
        else None
    )
    alerts = asyncio.create_task(run_alert_scheduler(stop_event))
    backups = (
        asyncio.create_task(run_backup_scheduler(stop_event))
        if settings.backup_worker_enabled
        else None
    )
    expiry = (
        asyncio.create_task(run_membership_expiry_scheduler(stop_event))
        if settings.membership_expiry_worker_enabled
        else None
    )
    try:
        yield
    finally:
        stop_event.set()
        await alerts
        if backups is not None:
            await backups
        if expiry is not None:
            await expiry
        if worker is not None:
            await worker
        await redis.aclose()
        await engine.dispose()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    docs_url=f"{settings.api_prefix}/docs",
    openapi_url=f"{settings.api_prefix}/openapi.json",
    redoc_url=None,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
app.add_middleware(RateLimitMiddleware)
app.include_router(api_router)


@app.get("/")
async def root() -> dict[str, str]:
    return {
        "service": settings.app_name,
        "status": "ok",
        "docs": f"{settings.api_prefix}/docs",
        "health": f"{settings.api_prefix}/health",
    }
