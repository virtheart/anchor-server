"""App 密码登录的失败限流。

按 IP 与账号两个维度计数：同一出口 IP 下的正常用户不会被单个账号的
失败拖累，攻击者也很难换号绕过。Redis 不可用时放行并记日志，登录本身
不受影响；这与后台登录守卫的取舍一致。
"""

import hashlib
import logging

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import redis

logger = logging.getLogger(__name__)
_WINDOW = settings.app_login_window_seconds


class AppLoginRateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("登录尝试过于频繁，请稍后再试")
        self.retry_after = max(retry_after, 1)


def _account_key(identifier: str) -> str:
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:32]
    return f"app:login:account:{digest}"


def _ip_key(ip: str | None) -> str:
    return f"app:login:ip:{ip or 'unknown'}"


async def check_login_limits(*, ip: str | None, identifier: str) -> None:
    account_key = _account_key(identifier)
    ip_key = _ip_key(ip)
    try:
        ip_count, account_count = await redis.mget(ip_key, account_key)
        if int(ip_count or 0) >= settings.app_login_ip_limit:
            ttl = int(await redis.ttl(ip_key))
            raise AppLoginRateLimited(ttl if ttl > 0 else _WINDOW)
        if int(account_count or 0) >= settings.app_login_account_limit:
            ttl = int(await redis.ttl(account_key))
            raise AppLoginRateLimited(ttl if ttl > 0 else _WINDOW)
    except RedisError:
        logger.warning("redis unavailable while checking app login limits", exc_info=True)


async def record_login_failure(*, ip: str | None, identifier: str) -> None:
    account_key = _account_key(identifier)
    ip_key = _ip_key(ip)
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.incr(account_key)
        pipe.expire(account_key, _WINDOW)
        pipe.incr(ip_key)
        pipe.expire(ip_key, _WINDOW)
        await pipe.execute()
    except RedisError:
        logger.warning("redis unavailable while recording app login failure", exc_info=True)


async def clear_login_failures(*, ip: str | None, identifier: str) -> None:
    try:
        await redis.delete(_account_key(identifier), _ip_key(ip))
    except RedisError:
        logger.warning("redis unavailable while clearing app login failures", exc_info=True)
