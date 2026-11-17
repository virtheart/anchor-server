import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from app.api.router import api_router
from app.core.config import settings
from app.core.db import engine
from app.core.logging import configure_logging
from app.core.rate_limit import RateLimitMiddleware
from app.core.redis import redis
from app.services.alerts import run_alert_scheduler
from app.services.reminders import run_reminder_scheduler


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    stop_event = asyncio.Event()
    worker = (
        asyncio.create_task(run_reminder_scheduler(stop_event))
        if settings.reminder_worker_enabled
        else None
    )
    alerts = asyncio.create_task(run_alert_scheduler(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        await alerts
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
