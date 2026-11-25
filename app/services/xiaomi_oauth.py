from dataclasses import dataclass
from typing import Any

import httpx

from app.services.oauth_settings import XiaomiOAuthSettings
from app.services.otp import OtpTargetError
from app.services.otp import normalize_phone as normalize_cn_phone

XIAOMI_USERINFO_URL = "https://account.xiaomi.com/oauth2/userInfo"

_ERROR_MESSAGES = {
    109000: "小米账号服务暂时不可用，请稍后再试",
    109001: "操作过于频繁，请稍后再试",
    109002: "登录参数无效，请重新授权",
    109003: "应用尚未获得小米一键登录权限",
    109006: "仅支持中国大陆小米账号",
    109007: "未成年人账号暂不支持",
    109008: "小米账号未绑定安全手机号",
    109009: "登录凭证已失效，请重新授权",
    109010: "请先同意小米账号隐私协议",
    109012: "已取消小米账号授权",
}


class XiaomiOAuthError(Exception):
    pass


class XiaomiOAuthUnavailable(XiaomiOAuthError):
    pass


class XiaomiOAuthRejected(XiaomiOAuthError):
    pass


@dataclass(frozen=True, slots=True)
class XiaomiIdentity:
    provider_user_id: str
    open_id: str
    union_id: str | None
    phone: str | None
    pure_phone: str | None
    phone_country_code: str | None
    phone_valid: int | None
    claims: dict[str, Any]


async def fetch_one_click_identity(
    config: XiaomiOAuthSettings, *, code: str
) -> XiaomiIdentity:
    payload = {
        "code": code,
        "client_id": config.app_id,
        "client_secret": config.app_secret,
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), trust_env=False
        ) as client:
            response = await client.post(
                XIAOMI_USERINFO_URL,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.HTTPError as exc:
        raise XiaomiOAuthUnavailable("无法连接小米账号服务") from exc

    if response.status_code != 200:
        raise XiaomiOAuthUnavailable(f"小米账号服务返回异常状态 {response.status_code}")
    try:
        body = response.json()
    except ValueError as exc:
        raise XiaomiOAuthUnavailable("小米账号服务返回格式异常") from exc

    error_code = body.get("code")
    if error_code not in (0, "0", None):
        try:
            numeric_code = int(error_code)
        except (TypeError, ValueError):
            numeric_code = 0
        message = _ERROR_MESSAGES.get(numeric_code, body.get("description") or "小米登录失败")
        raise XiaomiOAuthRejected(message)

    data = body.get("data")
    if not isinstance(data, dict):
        raise XiaomiOAuthUnavailable("小米账号服务未返回用户信息")

    open_id = _first_text(data, "openId", "open_id")
    union_id = _first_text(data, "unionId", "union_id")
    if not open_id:
        raise XiaomiOAuthUnavailable("小米账号服务未返回 OpenID")

    return XiaomiIdentity(
        provider_user_id=open_id,
        open_id=open_id,
        union_id=union_id,
        phone=_first_text(data, "phone"),
        pure_phone=_first_text(data, "purePhone", "pure_phone"),
        phone_country_code=_first_text(data, "phoneCountryCode", "phone_country_code"),
        phone_valid=_first_int(data, "phoneValid", "phone_valid"),
        claims=data,
    )


def normalize_phone(identity: XiaomiIdentity) -> str | None:
    country_code = (identity.phone_country_code or "").strip()
    if country_code not in ("", "+86", "86", "0086"):
        raise OtpTargetError("仅支持中国大陆手机号")
    raw_phone = identity.pure_phone or identity.phone
    if not raw_phone:
        return None
    return normalize_cn_phone(raw_phone)


def _first_text(data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _first_int(data: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None
