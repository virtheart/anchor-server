import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from jwt import InvalidTokenError

from app.core.config import settings

_ALGORITHM = "HS256"


class AccessTokenError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    user_id: UUID
    session_id: UUID
    expires_at: datetime


def _signing_key() -> bytes:
    secret = settings.app_secret_key.get_secret_value().encode("utf-8")
    return hashlib.sha256(b"anchor:app-access-token:" + secret).digest()


def create_access_token(*, user_id: UUID, session_id: UUID) -> tuple[str, int]:
    now = datetime.now(UTC)
    ttl = timedelta(minutes=settings.app_access_token_minutes)
    payload = {
        "sub": str(user_id),
        "sid": str(session_id),
        "typ": "access",
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(payload, _signing_key(), algorithm=_ALGORITHM), int(ttl.total_seconds())


def decode_access_token(token: str) -> AccessTokenClaims:
    try:
        payload = jwt.decode(
            token,
            _signing_key(),
            algorithms=[_ALGORITHM],
            options={"require": ["sub", "sid", "typ", "exp"]},
        )
    except InvalidTokenError as exc:
        raise AccessTokenError("访问凭证无效或已过期") from exc
    if payload.get("typ") != "access":
        raise AccessTokenError("访问凭证类型错误")
    try:
        return AccessTokenClaims(
            user_id=UUID(str(payload["sub"])),
            session_id=UUID(str(payload["sid"])),
            expires_at=datetime.fromtimestamp(int(payload["exp"]), tz=UTC),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AccessTokenError("访问凭证内容无效") from exc
