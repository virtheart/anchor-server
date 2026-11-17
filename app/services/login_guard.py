import logging

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import redis

logger = logging.getLogger(__name__)
_WINDOW = settings.admin_login_window_seconds


class LoginRateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("登录尝试过于频繁，请稍后再试")
        self.retry_after = retry_after


def _keys(ip: str | None, email: str) -> tuple[str, str]:
    return (
        f"admin:login:ip:{ip or 'unknown'}",
        f"admin:login:email:{email}",
    )


async def check_login_limits(*, ip: str | None, email: str) -> None:
    ip_key, email_key = _keys(ip, email)
    try:
        ip_count, email_count = await redis.mget(ip_key, email_key)
    except RedisError:
        logger.warning("redis unavailable while checking login limits", exc_info=True)
        return

    if int(ip_count or 0) >= settings.admin_login_ip_limit:
        raise LoginRateLimited(_WINDOW)
    if int(email_count or 0) >= settings.admin_login_email_limit:
        raise LoginRateLimited(_WINDOW)


async def record_login_failure(*, ip: str | None, email: str) -> None:
    ip_key, email_key = _keys(ip, email)
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.incr(ip_key)
        pipe.expire(ip_key, _WINDOW)
        pipe.incr(email_key)
        pipe.expire(email_key, _WINDOW)
        await pipe.execute()
    except RedisError:
        logger.warning("redis unavailable while recording login failure", exc_info=True)


async def clear_login_failures(*, ip: str | None, email: str) -> None:
    try:
        await redis.delete(*_keys(ip, email))
    except RedisError:
        logger.warning("redis unavailable while clearing login failures", exc_info=True)
