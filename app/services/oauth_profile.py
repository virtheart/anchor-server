"""从各渠道授权结果里取展示用的昵称 / 头像。

取不到就返回 None —— 这些只是"有更好"的信息，任何情况下都不应阻断登录或绑定。
"""

from typing import Any


def _text(source: Any, *keys: str) -> str | None:
    if not isinstance(source, dict):
        return None
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def profile_of(provider: str, claims: dict[str, Any]) -> tuple[str | None, str | None]:
    """返回 (nickname, avatar_url)。"""

    profile = claims.get("profile")
    source = {**claims, **profile} if isinstance(profile, dict) else claims

    if provider == "wechat":
        return _text(source, "nickname"), _text(source, "headimgurl", "headimgurl_large")
    if provider == "alipay":
        return _text(source, "nick_name", "nickname", "user_name"), _text(
            source, "avatar", "avatar_url"
        )
    return _text(source, "nickname", "nick_name"), _text(
        source, "avatar", "avatar_larger", "avatar_url"
    )
