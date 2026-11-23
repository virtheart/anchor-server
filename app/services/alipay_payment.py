"""支付宝 App 支付：下单签名、异步通知验签、主动查单。"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.services.alipay_crypto import sign, sign_content, verify
from app.services.alipay_settings import AlipayOAuthSettings

logger = logging.getLogger(__name__)

ALIPAY_GATEWAY = "https://openapi.alipay.com/gateway.do"
ALIPAY_SANDBOX_GATEWAY = "https://openapi-sandbox.dl.alipaydev.com/gateway.do"
SHANGHAI = ZoneInfo("Asia/Shanghai")


class AlipayPaymentError(Exception):
    def __init__(self, message: str, code: str = "payment_error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AlipayPaymentUnavailable(AlipayPaymentError):
    def __init__(self, message: str = "支付暂未开放") -> None:
        super().__init__(message, code="payment_unavailable")


def _gateway(config: AlipayOAuthSettings) -> str:
    return ALIPAY_SANDBOX_GATEWAY if config.sandbox else ALIPAY_GATEWAY


def _notify_url() -> str:
    return f"{settings.public_base_url.rstrip('/')}/api/payments/alipay/notify"


def _base_params(config: AlipayOAuthSettings, method: str) -> dict[str, str]:
    return {
        "app_id": config.app_id,
        "method": method,
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
    }


def _signed_params(
    config: AlipayOAuthSettings, method: str, biz: dict[str, Any]
) -> dict[str, str]:
    params = _base_params(config, method)
    params["biz_content"] = json.dumps(
        biz, ensure_ascii=False, separators=(",", ":")
    )
    params["sign"] = sign(config.app_private_key or "", sign_content(params))
    return params


def build_app_pay_order(config: AlipayOAuthSettings, order: Any) -> str:
    """生成支付宝 SDK 需要的 orderStr。"""
    if not config.payment_configured:
        raise AlipayPaymentUnavailable()
    biz = {
        "out_trade_no": order.out_trade_no,
        "total_amount": f"{order.amount_cents / 100:.2f}",
        "subject": order.product_name,
        "product_code": "QUICK_MSECURITY_PAY",
        "timeout_express": "15m",
    }
    params = _base_params(config, "alipay.trade.app.pay")
    params["notify_url"] = _notify_url()
    params["biz_content"] = json.dumps(
        biz, ensure_ascii=False, separators=(",", ":")
    )
    params["sign"] = sign(config.app_private_key or "", sign_content(params))
    return "&".join(
        f"{key}={quote(str(value), safe='')}" for key, value in sorted(params.items())
    )


def verify_notify(config: AlipayOAuthSettings, params: dict[str, str]) -> bool:
    data = {key: value for key, value in params.items() if key not in ("sign", "sign_type")}
    signature = params.get("sign") or ""
    if not signature:
        return False
    try:
        return verify(config.alipay_public_key, sign_content(data), signature)
    except Exception:
        logger.warning("支付宝回调验签异常", exc_info=True)
        return False


async def query_trade(config: AlipayOAuthSettings, out_trade_no: str) -> dict[str, Any]:
    if not config.payment_configured:
        raise AlipayPaymentUnavailable()
    try:
        params = _signed_params(
            config, "alipay.trade.query", {"out_trade_no": out_trade_no}
        )
    except ValueError as exc:
        raise AlipayPaymentError(
            "应用私钥格式无效，请在后台重新粘贴开放平台生成的应用私钥", code="bad_private_key"
        ) from exc
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0)
        ) as client:
            response = await client.post(
                _gateway(config),
                data=params,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=utf-8"
                },
            )
    except httpx.HTTPError as exc:
        raise AlipayPaymentError("查询支付宝订单失败", code="network_error") from exc
    if response.status_code >= 400:
        raise AlipayPaymentError("查询支付宝订单失败", code="http_error")
    try:
        payload = response.json()
    except ValueError as exc:
        raise AlipayPaymentError("支付宝返回格式异常", code="bad_response") from exc

    error = payload.get("error_response")
    if error:
        message = str(error.get("sub_msg") or error.get("msg") or "支付宝返回错误")
        raise AlipayPaymentError(
            message, code=str(error.get("sub_code") or error.get("code") or "alipay_error")
        )

    node_name = "alipay_trade_query_response"
    node = payload.get(node_name) or {}
    signature = payload.get("sign")
    if signature:
        content = _extract_node_text(response.text, node_name)
        try:
            verified = bool(content) and verify(config.alipay_public_key, content, signature)
        except Exception as exc:
            raise AlipayPaymentError(
                "支付宝公钥格式无效，无法校验响应签名", code="bad_key"
            ) from exc
        if not verified:
            raise AlipayPaymentError("支付宝响应验签失败", code="bad_signature")
    if str(node.get("code")) != "10000":
        message = str(node.get("sub_msg") or node.get("msg") or "支付宝查单失败")
        raise AlipayPaymentError(
            message, code=str(node.get("sub_code") or "trade_query_failed")
        )
    return node


def _extract_node_text(raw: str, node_name: str) -> str | None:
    marker = f'"{node_name}"'
    start = raw.find(marker)
    if start < 0:
        return None
    start = raw.find("{", start)
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(raw)):
        char = raw[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return raw[start : index + 1]
    return None
