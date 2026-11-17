import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any

from redis.exceptions import RedisError

from app.core.redis import redis

logger = logging.getLogger(__name__)

TICKET_TTL_SECONDS = 10 * 60
_NAMESPACE = "oauth:pending"


class OAuthTicketError(Exception):
    pass


class OAuthTicketUnavailable(OAuthTicketError):
    pass


class OAuthTicketInvalid(OAuthTicketError):
    pass


@dataclass(frozen=True, slots=True)
class PendingOAuthAccount:
    """第三方身份在「注册 / 绑定」前的短期保存。

    provider 与 provider_user_id 必须成对使用：微信、支付宝、小米的 openid
    命名空间互不相通，仅凭 openid 不能判断是同一个账号。
    """

    provider: str
    provider_user_id: str
    open_id: str | None
    user_id: str | None
    claims: dict[str, Any]

    def to_json(self) -> str:
        return json.dumps(
            {
                "provider": self.provider,
                "provider_user_id": self.provider_user_id,
                "open_id": self.open_id,
                "user_id": self.user_id,
                "claims": self.claims,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str) -> "PendingOAuthAccount":
        try:
            data = json.loads(raw)
            provider = str(data["provider"])
            provider_user_id = str(data["provider_user_id"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise OAuthTicketInvalid("登录信息已失效，请重新使用支付宝登录") from exc
        claims = data.get("claims")
        return cls(
            provider=provider,
            provider_user_id=provider_user_id,
            open_id=data.get("open_id"),
            user_id=data.get("user_id"),
            claims=claims if isinstance(claims, dict) else {},
        )


def _key(ticket: str) -> str:
    return f"{_NAMESPACE}:{ticket}"


async def issue_ticket(account: PendingOAuthAccount) -> str:
    ticket = secrets.token_urlsafe(32)
    try:
        await redis.set(_key(ticket), account.to_json(), ex=TICKET_TTL_SECONDS)
    except RedisError as exc:
        logger.error("redis unavailable while issuing oauth ticket", exc_info=True)
        raise OAuthTicketUnavailable("登录服务暂不可用，请稍后再试") from exc
    return ticket


async def read_ticket(ticket: str) -> PendingOAuthAccount:
    try:
        raw = await redis.get(_key(ticket))
    except RedisError as exc:
        logger.error("redis unavailable while reading oauth ticket", exc_info=True)
        raise OAuthTicketUnavailable("登录服务暂不可用，请稍后再试") from exc
    if raw is None:
        raise OAuthTicketInvalid("登录信息已失效，请重新使用支付宝登录")
    return PendingOAuthAccount.from_json(raw)


async def consume_ticket(ticket: str) -> None:
    try:
        await redis.delete(_key(ticket))
    except RedisError:
        # 票据过期自然失效；即使删除失败，身份唯一约束也能阻止重复建号/绑定。
        logger.warning("redis unavailable while consuming oauth ticket", exc_info=True)
