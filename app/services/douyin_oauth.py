from dataclasses import dataclass
from typing import Any

import httpx

from app.services.douyin_settings import DouyinOAuthSettings

DOUYIN_TOKEN_URL = "https://open.douyin.com/oauth/access_token/"

_ERROR_MESSAGES = {
    10002: "抖音登录参数有误，请重新登录",
    10007: "抖音授权码已过期，请重新登录",
    10008: "抖音授权已失效，请重新登录",
    10013: "抖音应用密钥配置有误",
    10014: "抖音 Client Key 不匹配",
}


class DouyinOAuthError(Exception):
    pass


class DouyinOAuthUnavailable(DouyinOAuthError):
    pass


class DouyinOAuthRejected(DouyinOAuthError):
    pass


@dataclass(frozen=True, slots=True)
class DouyinIdentity:
    provider_user_id: str
    open_id: str | None
    user_id: str | None
    claims: dict[str, Any]


async def fetch_identity(config: DouyinOAuthSettings, *, code: str) -> DouyinIdentity:
    data = {
        "client_key": config.client_key,
        "client_secret": config.client_secret or "",
        "code": code,
        "grant_type": "authorization_code",
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), trust_env=False
        ) as client:
            response = await client.post(
                DOUYIN_TOKEN_URL,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.HTTPError as exc:
        raise DouyinOAuthUnavailable("无法连接抖音服务，请稍后再试") from exc

    if response.status_code != 200:
        raise DouyinOAuthUnavailable(f"抖音服务返回异常状态 {response.status_code}")

    try:
        body = response.json()
    except ValueError as exc:
        raise DouyinOAuthUnavailable("抖音服务返回格式异常") from exc
    if not isinstance(body, dict):
        raise DouyinOAuthUnavailable("抖音服务返回格式异常")

    node = body.get("data")
    if not isinstance(node, dict):
        raise DouyinOAuthUnavailable("抖音服务未返回授权信息")

    error_code = node.get("error_code")
    if isinstance(error_code, int) and error_code != 0:
        raise DouyinOAuthRejected(_error_message(node, error_code))

    open_id = _first_text(node, "open_id")
    if not open_id:
        raise DouyinOAuthUnavailable("抖音服务未返回用户标识")

    claims = dict(node)
    claims.pop("access_token", None)
    claims.pop("refresh_token", None)
    return DouyinIdentity(
        provider_user_id=open_id,
        open_id=open_id,
        user_id=None,
        claims=claims,
    )


def _error_message(node: dict[str, Any], error_code: int) -> str:
    if error_code in _ERROR_MESSAGES:
        return _ERROR_MESSAGES[error_code]
    return _first_text(node, "description") or "抖音登录失败，请稍后再试"


def _first_text(data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None
