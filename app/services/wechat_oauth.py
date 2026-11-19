"""微信移动应用登录：用客户端 SDK 拿到的一次性 code 换取 openid / unionid。

链路与支付宝、抖音一致：客户端只负责唤起微信授权拿到 code，服务端用
AppSecret 去 `sns/oauth2/access_token` 换身份，AppSecret 不出服务器。
"""

from dataclasses import dataclass
from typing import Any

import httpx

from app.services.wechat_settings import WeChatOAuthSettings

WECHAT_TOKEN_URL = "https://api.weixin.qq.com/sns/oauth2/access_token"
WECHAT_USERINFO_URL = "https://api.weixin.qq.com/sns/userinfo"

_ERROR_MESSAGES = {
    -1: "微信服务繁忙，请稍后再试",
    40001: "微信 AppSecret 配置有误",
    40003: "微信用户标识无效，请重新登录",
    40013: "微信 AppID 配置有误",
    40029: "微信授权码无效或已过期，请重新登录",
    40125: "微信 AppSecret 配置有误",
    40163: "微信授权码已被使用，请重新登录",
    41008: "缺少微信授权码，请重新登录",
    42001: "微信登录凭证已过期，请重新登录",
}


class WeChatOAuthError(Exception):
    pass


class WeChatOAuthUnavailable(WeChatOAuthError):
    pass


class WeChatOAuthRejected(WeChatOAuthError):
    pass


@dataclass(frozen=True, slots=True)
class WeChatIdentity:
    provider_user_id: str
    open_id: str | None
    user_id: str | None
    claims: dict[str, Any]


async def fetch_identity(config: WeChatOAuthSettings, *, code: str) -> WeChatIdentity:
    token = await _get_json(
        WECHAT_TOKEN_URL,
        params={
            "appid": config.app_id,
            "secret": config.app_secret or "",
            "code": code,
            "grant_type": "authorization_code",
        },
        unavailable="无法连接微信服务，请稍后再试",
    )

    open_id = _first_text(token, "openid")
    if not open_id:
        raise WeChatOAuthUnavailable("微信服务未返回用户标识")

    access_token = _first_text(token, "access_token")
    union_id = _first_text(token, "unionid")

    claims: dict[str, Any] = {
        key: value
        for key, value in token.items()
        if key not in {"access_token", "refresh_token", "openid", "unionid"}
    }
    claims["openid"] = open_id
    if union_id:
        claims["unionid"] = union_id

    # 昵称头像属于「有更好、没有也能登录」的信息：拉取失败不阻断登录。
    profile = await _fetch_userinfo(access_token=access_token, open_id=open_id)
    if profile is not None:
        if not union_id:
            union_id = _first_text(profile, "unionid")
        claims["profile"] = profile

    return WeChatIdentity(
        provider_user_id=open_id,
        open_id=open_id,
        user_id=union_id,
        claims=claims,
    )


async def _fetch_userinfo(*, access_token: str | None, open_id: str) -> dict[str, Any] | None:
    if not access_token:
        return None
    try:
        data = await _get_json(
            WECHAT_USERINFO_URL,
            params={"access_token": access_token, "openid": open_id, "lang": "zh_CN"},
        )
    except WeChatOAuthError:
        return None
    if not isinstance(data, dict) or _errcode(data) is not None:
        return None
    return data


async def _get_json(
    url: str,
    *,
    params: dict[str, str],
    unavailable: str = "微信服务返回异常",
) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0), trust_env=False) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise WeChatOAuthUnavailable(unavailable) from exc

    if response.status_code != 200:
        raise WeChatOAuthUnavailable(f"微信服务返回异常状态 {response.status_code}")

    try:
        body = response.json()
    except ValueError as exc:
        raise WeChatOAuthUnavailable("微信服务返回格式异常") from exc
    if not isinstance(body, dict):
        raise WeChatOAuthUnavailable("微信服务返回格式异常")

    errcode = _errcode(body)
    if errcode is not None:
        raise WeChatOAuthRejected(_error_message(body, errcode))
    return body


def _errcode(body: dict[str, Any]) -> int | None:
    raw = body.get("errcode")
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw or None
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip()) or None
    return None


def _error_message(body: dict[str, Any], errcode: int) -> str:
    if errcode in _ERROR_MESSAGES:
        return _ERROR_MESSAGES[errcode]
    return _first_text(body, "errmsg") or "微信登录失败，请稍后再试"


def _first_text(data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None
