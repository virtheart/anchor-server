import hashlib
import hmac
import json
import logging
import re
import secrets
import unicodedata
from typing import Literal

from email_validator import validate_email
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import redis

logger = logging.getLogger(__name__)

OtpChannel = Literal["phone", "email"]
_OTP_NAMESPACE = "auth:otp"


class OtpError(Exception):
    pass


class OtpTargetError(OtpError):
    pass


class OtpCooldown(OtpError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("验证码发送过于频繁，请稍后再试")
        self.retry_after = retry_after


class OtpRateLimited(OtpError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("请求过于频繁，请稍后再试")
        self.retry_after = retry_after


class OtpInvalid(OtpError):
    pass


class OtpUnavailable(OtpError):
    pass


def normalize_phone(value: str) -> str:
    cleaned = re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", value).strip())
    if cleaned.startswith("+86"):
        cleaned = cleaned[3:]
    elif cleaned.startswith("0086"):
        cleaned = cleaned[4:]
    elif cleaned.startswith("86") and len(cleaned) == 13:
        cleaned = cleaned[2:]
    if not re.fullmatch(r"1[3-9]\d{9}", cleaned):
        raise OtpTargetError("请输入有效的中国大陆手机号")
    return cleaned


def normalize_otp_target(channel: OtpChannel, value: str) -> str:
    if channel == "phone":
        return normalize_phone(value)
    try:
        return validate_email(value.strip(), check_deliverability=False).normalized.lower()
    except ValueError as exc:
        raise OtpTargetError("请输入有效的邮箱地址") from exc


def _key(*parts: str) -> str:
    return ":".join((_OTP_NAMESPACE, *parts))


def _code_hash(code: str) -> str:
    secret = settings.app_secret_key.get_secret_value().encode("utf-8")
    return hmac.new(secret, code.encode("utf-8"), hashlib.sha256).hexdigest()


async def issue_code(*, channel: OtpChannel, target: str, ip: str | None) -> str:
    cooldown_key = _key("cooldown", channel, target)
    ip_key = _key("send:ip", ip or "unknown")
    code_key = _key("code", channel, target)
    try:
        retry_after = int(await redis.ttl(cooldown_key))
        if retry_after > 0:
            raise OtpCooldown(retry_after)

        ip_count = int(await redis.get(ip_key) or 0)
        if ip_count >= settings.app_otp_send_ip_hourly:
            raise OtpRateLimited(3600)

        code = f"{secrets.randbelow(900000) + 100000:06d}"
        payload = json.dumps({"code_hash": _code_hash(code), "channel": channel})
        pipe = redis.pipeline(transaction=True)
        pipe.set(code_key, payload, ex=settings.app_otp_ttl_seconds)
        pipe.set(cooldown_key, "1", ex=settings.app_otp_cooldown_seconds)
        pipe.incr(ip_key)
        pipe.expire(ip_key, 3600)
        await pipe.execute()
    except RedisError as exc:
        logger.error("redis unavailable while issuing verification code", exc_info=True)
        raise OtpUnavailable("验证码服务暂不可用，请稍后再试") from exc

    if settings.env == "development":
        logger.info("verification code issued channel=%s target=%s code=%s", channel, target, code)
    return code


async def discard_code(*, channel: OtpChannel, target: str) -> None:
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.delete(_key("code", channel, target))
        pipe.delete(_key("cooldown", channel, target))
        pipe.delete(_key("attempt", channel, target))
        await pipe.execute()
    except RedisError:
        logger.warning("redis unavailable while discarding verification code", exc_info=True)


async def verify_code(*, channel: OtpChannel, target: str, code: str) -> None:
    code_key = _key("code", channel, target)
    attempt_key = _key("attempt", channel, target)
    try:
        raw = await redis.get(code_key)
        if raw is None:
            raise OtpInvalid("验证码已失效，请重新获取")

        attempts = int(await redis.incr(attempt_key))
        if attempts == 1:
            await redis.expire(attempt_key, settings.app_otp_ttl_seconds)
        if attempts > settings.app_otp_max_attempts:
            await redis.delete(code_key)
            raise OtpInvalid("尝试次数过多，请重新获取验证码")

        payload = json.loads(raw)
        if not hmac.compare_digest(str(payload.get("code_hash", "")), _code_hash(code)):
            remaining = max(settings.app_otp_max_attempts - attempts, 0)
            if remaining == 0:
                await redis.delete(code_key)
                raise OtpInvalid("验证码错误，尝试次数已用完，请重新获取")
            raise OtpInvalid(f"验证码错误，还可尝试 {remaining} 次")
    except RedisError as exc:
        logger.error("redis unavailable while verifying code", exc_info=True)
        raise OtpUnavailable("验证码服务暂不可用，请稍后再试") from exc
    except json.JSONDecodeError as exc:
        await redis.delete(code_key)
        raise OtpInvalid("验证码已失效，请重新获取") from exc

    try:
        pipe = redis.pipeline(transaction=False)
        pipe.delete(code_key)
        pipe.delete(attempt_key)
        pipe.delete(_key("cooldown", channel, target))
        await pipe.execute()
    except RedisError:
        logger.warning("redis unavailable while clearing verification code", exc_info=True)
