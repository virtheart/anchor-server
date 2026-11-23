import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.api.request_meta import get_client_ip
from app.core.config import settings
from app.core.redis import redis


class RateLimitMiddleware(BaseHTTPMiddleware):
    """按客户端 IP 对 App API 做固定窗口限流；管理后台与健康检查不在此列。"""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if (
            not settings.rate_limit_enabled
            or settings.env == "test"
            or request.method == "OPTIONS"
        ):
            return await call_next(request)

        prefix = settings.api_prefix
        path = request.url.path
        if (
            not path.startswith(f"{prefix}/")
            or path.startswith(f"{prefix}/admin")
            or path.startswith(f"{prefix}/health")
            or path.startswith(f"{prefix}/payments/alipay/notify")
            or path.startswith(f"{prefix}/docs")
            or path.startswith(f"{prefix}/openapi")
        ):
            return await call_next(request)

        limit = settings.rate_limit_per_minute
        window = int(time.time()) // 60
        ip = get_client_ip(request) or "unknown"
        key = f"ratelimit:app:{ip}:{window}"
        try:
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 70)
        except Exception:
            # Redis 不可用时放行，避免限流本身变成故障点。
            return await call_next(request)

        if count > limit:
            retry_after = 60 - int(time.time()) % 60
            return JSONResponse(
                status_code=429,
                content={"detail": "请求过于频繁，请稍后再试"},
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(max(limit - count, 0))
        return response
