import base64
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from json import JSONDecodeError
from typing import Any
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from app.services.alipay_settings import AlipayOAuthSettings

ALIPAY_GATEWAY = "https://openapi.alipay.com/gateway.do"
ALIPAY_SANDBOX_GATEWAY = "https://openapi-sandbox.dl.alipaydev.com/gateway.do"

logger = logging.getLogger(__name__)

_ERROR_MESSAGES = {
    "isv.code-invalid": "支付宝授权码无效，请重新登录",
    "isv.code-used": "支付宝授权码已被使用，请重新登录",
    "isv.code-expired": "支付宝授权码已过期，请重新登录",
    "isv.app-not-online": "支付宝应用尚未上线，暂时无法登录",
    "isv.invalid-app-id": "支付宝应用 ID 不正确",
    "isv.insufficient-isv-permissions": "支付宝应用权限不足，请检查开放平台配置",
    "isv.permission-denied": "支付宝应用权限不足，请检查开放平台配置",
    "isv.invalid-signature": "支付宝应用密钥配置有误",
}


class AlipayOAuthError(Exception):
    pass


class AlipayOAuthUnavailable(AlipayOAuthError):
    pass


class AlipayOAuthRejected(AlipayOAuthError):
    pass


@dataclass(frozen=True, slots=True)
class AlipayIdentity:
    provider_user_id: str
    open_id: str | None
    user_id: str
    claims: dict[str, Any]


def build_auth_info(config: AlipayOAuthSettings, *, target_id: str | None = None) -> str:
    params = {
        "apiname": "com.alipay.account.auth",
        "app_id": config.app_id,
        "app_name": "mc",
        "auth_type": "AUTHACCOUNT",
        "biz_type": "openservice",
        "method": "alipay.open.auth.sdk.code.get",
        "pid": config.pid,
        "product_id": "APP_FAST_LOGIN",
        "scope": "kuaijie",
        "sign_type": "RSA2",
        "target_id": target_id or uuid4().hex,
    }
    content = _sign_content(params)
    signature = _sign(config.app_private_key or "", content)
    return f"{content}&sign={quote(signature, safe='')}"


async def fetch_identity(config: AlipayOAuthSettings, *, code: str) -> AlipayIdentity:
    params = {
        "app_id": config.app_id,
        "method": "alipay.system.oauth.token",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "grant_type": "authorization_code",
        "code": code,
    }
    params["sign"] = _sign(config.app_private_key or "", _sign_content(params))

    gateway = ALIPAY_SANDBOX_GATEWAY if config.sandbox else ALIPAY_GATEWAY
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), trust_env=False
        ) as client:
            response = await client.post(
                gateway,
                data=params,
                headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"},
            )
    except httpx.HTTPError as exc:
        raise AlipayOAuthUnavailable("无法连接支付宝服务，请稍后再试") from exc

    if response.status_code != 200:
        raise AlipayOAuthUnavailable(f"支付宝服务返回异常状态 {response.status_code}")

    try:
        body = response.json()
    except ValueError as exc:
        raise AlipayOAuthUnavailable("支付宝服务返回格式异常") from exc
    if not isinstance(body, dict):
        raise AlipayOAuthUnavailable("支付宝服务返回格式异常")

    error = body.get("error_response")
    if isinstance(error, dict):
        raise AlipayOAuthRejected(_error_message(error))

    node = body.get("alipay_system_oauth_token_response")
    if not isinstance(node, dict):
        raise AlipayOAuthUnavailable("支付宝服务未返回授权信息")

    _verify_response(config, response.text, "alipay_system_oauth_token_response")

    if node.get("code") not in (None, "10000"):
        raise AlipayOAuthRejected(_error_message(node))

    access_token = _first_text(node, "access_token")
    user_id = _first_text(node, "user_id")
    open_id = _first_text(node, "open_id")
    provider_user_id = open_id or user_id
    if not access_token or not provider_user_id:
        raise AlipayOAuthUnavailable("支付宝服务未返回用户标识")

    claims = dict(node)
    claims.pop("access_token", None)
    claims.pop("refresh_token", None)

    # 昵称 / 头像属于「有更好、没有也能登录」的信息：失败不阻断登录。
    profile = await _fetch_userinfo(config, access_token=access_token)
    if profile is not None:
        claims["profile"] = profile

    return AlipayIdentity(
        provider_user_id=provider_user_id,
        open_id=open_id,
        user_id=user_id or provider_user_id,
        claims=claims,
    )


async def _fetch_userinfo(
    config: AlipayOAuthSettings, *, access_token: str
) -> dict[str, Any] | None:
    """用授权令牌换昵称 / 头像；任何失败都只降级为空，不阻断登录。"""

    params = {
        "app_id": config.app_id,
        "method": "alipay.user.info.share",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "auth_token": access_token,
    }
    params["sign"] = _sign(config.app_private_key or "", _sign_content(params))
    gateway = ALIPAY_SANDBOX_GATEWAY if config.sandbox else ALIPAY_GATEWAY

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), trust_env=False
        ) as client:
            response = await client.post(
                gateway,
                data=params,
                headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"},
            )
        if response.status_code != 200:
            logger.warning("alipay userinfo http status=%s", response.status_code)
            return None

        body = response.json()
        if not isinstance(body, dict):
            logger.warning("alipay userinfo returned unexpected body")
            return None
        node = body.get("alipay_user_info_share_response")
        if not isinstance(node, dict):
            logger.warning("alipay userinfo response node missing")
            return None

        _verify_response(config, response.text, "alipay_user_info_share_response")
        if node.get("code") not in (None, "10000"):
            logger.warning("alipay userinfo rejected: %s", _error_message(node))
            return None

        profile: dict[str, Any] = {}
        for key in ("nick_name", "avatar", "gender", "province", "city"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                profile[key] = value.strip()
        return profile or None
    except (httpx.HTTPError, ValueError, AlipayOAuthError) as exc:
        logger.warning("alipay userinfo unavailable: %s", exc)
        return None


def _error_message(node: dict[str, Any]) -> str:
    sub_code = _first_text(node, "sub_code")
    if sub_code and sub_code in _ERROR_MESSAGES:
        return _ERROR_MESSAGES[sub_code]
    return _first_text(node, "sub_msg", "msg") or "支付宝登录失败"


def _sign_content(params: dict[str, str]) -> str:
    return "&".join(f"{key}={params[key]}" for key in sorted(params) if params[key] != "")


def _sign(private_key_text: str, content: str) -> str:
    private_key = _load_private_key(private_key_text)
    signature = private_key.sign(content.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def _verify_response(config: AlipayOAuthSettings, raw_text: str, node_key: str) -> None:
    try:
        public_key = _load_public_key(config.alipay_public_key)
    except ValueError as exc:
        raise AlipayOAuthUnavailable("支付宝公钥格式不正确") from exc

    signature = ""
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            signature = str(parsed.get("sign") or "")
    except JSONDecodeError:
        signature = ""

    node_raw = _extract_node_text(raw_text, node_key)
    if not signature or node_raw is None:
        raise AlipayOAuthUnavailable("支付宝返回数据缺少签名")

    try:
        public_key.verify(
            base64.b64decode(signature),
            node_raw.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError) as exc:
        raise AlipayOAuthRejected("支付宝返回数据签名校验失败") from exc


def _extract_node_text(raw_text: str, node_key: str) -> str | None:
    key_index = raw_text.find(f'"{node_key}"')
    if key_index < 0:
        return None
    start = raw_text.find("{", key_index)
    if start < 0:
        return None
    try:
        _, end = json.JSONDecoder().raw_decode(raw_text, start)
    except JSONDecodeError:
        return None
    return raw_text[start:end]


def _load_private_key(raw: str) -> Any:
    pem = _normalize_pem(raw, "PRIVATE KEY")
    try:
        return serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid private key") from exc


def _load_public_key(raw: str) -> Any:
    pem = _normalize_pem(raw, "PUBLIC KEY")
    try:
        return serialization.load_pem_public_key(pem.encode("ascii"))
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid public key") from exc


def _normalize_pem(raw: str, label: str) -> str:
    text = (raw or "").strip().replace("\\n", "\n")
    if not text:
        raise ValueError("empty key")
    if "BEGIN" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return "\n".join(lines) + "\n"
    body = "".join(text.split())
    wrapped = "\n".join(body[index : index + 64] for index in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{wrapped}\n-----END {label}-----\n"


def _first_text(data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None
