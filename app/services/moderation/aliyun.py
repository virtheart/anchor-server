"""阿里云内容安全（Green 2022-03-02）多模态异步审核客户端。

只用标准库 + httpx 实现 ACS3-HMAC-SHA256 签名，不引 SDK：
- 提交 `MultimodalAsyncModeration`，返回 `Data.ReqId`
- 查询 `DescribeMultimodalModerationResult`，返回 `Data.RiskLevel` 与命中标签

两个硬约束写死在代码里而不是交配置：
1. 查询接口不计费，所以成本只在提交时记；轮询记录 `billed=False`。
2. 任何失败都抛 [AliyunModerationError]，**绝不** fail-open ——
   AK 过期、网络抖动、返回结构异常都必须让编排器转人工或拒绝。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.services.moderation.settings import ModerationSettings

ALGORITHM = "ACS3-HMAC-SHA256"
API_VERSION = "2022-03-02"
SUBMIT_ACTION = "MultimodalAsyncModeration"
RESULT_ACTION = "DescribeMultimodalModerationResult"


class AliyunModerationError(RuntimeError):
    """调用阿里云失败。带 `retryable` 让编排器区分「等会儿再试」和「彻底不行」。"""

    def __init__(
        self,
        message: str,
        *,
        request_id: str | None = None,
        code: str | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.request_id = request_id
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class RiskLabel:
    label: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class ModerationResult:
    """一次查询的结果快照，直接塞进 `content_reviews.aliyun_result`。"""

    req_id: str
    risk_level: str
    labels: tuple[RiskLabel, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "req_id": self.req_id,
            "risk_level": self.risk_level,
            "labels": [
                {"label": label.label, "description": label.description}
                for label in self.labels
            ],
            "raw": self.raw,
        }


@dataclass(frozen=True, slots=True)
class SubmitResult:
    req_id: str
    request_id: str | None
    raw: dict[str, Any]


def _percent_encode(value: str) -> str:
    return quote(value, safe="~")


def _canonical_query(params: dict[str, str]) -> str:
    return "&".join(
        f"{_percent_encode(key)}={_percent_encode(params[key])}" for key in sorted(params)
    )


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sign_request(
    *,
    access_key_id: str,
    access_key_secret: str,
    action: str,
    endpoint: str,
    body: dict[str, str],
    nonce: str,
    timestamp: str,
) -> tuple[str, dict[str, str], bytes]:
    """构造 V3 签名请求。返回 (url, headers, body_bytes)。

    参数走 form body（RPC 风格），canonical query 为空。
    抽成纯函数是为了能拿固定输入写断言，不必真联网。
    """
    payload = _canonical_query(body).encode()
    headers = {
        "host": endpoint,
        "x-acs-action": action,
        "x-acs-version": API_VERSION,
        "x-acs-date": timestamp,
        "x-acs-signature-nonce": nonce,
        "x-acs-content-sha256": _sha256_hex(payload),
        "content-type": "application/x-www-form-urlencoded",
    }
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
    canonical_request = "\n".join(
        [
            "POST",
            "/",
            "",
            canonical_headers,
            signed_headers,
            _sha256_hex(payload),
        ]
    )
    string_to_sign = f"{ALGORITHM}\n{_sha256_hex(canonical_request.encode())}"
    signature = hmac.new(
        access_key_secret.encode(), string_to_sign.encode(), hashlib.sha256
    ).hexdigest()
    headers["authorization"] = (
        f"{ALGORITHM} Credential={access_key_id},"
        f"SignedHeaders={signed_headers},Signature={signature}"
    )
    headers["accept"] = "application/json"
    return f"https://{endpoint}/", headers, payload


async def _invoke(
    config: ModerationSettings,
    action: str,
    params: dict[str, str],
) -> tuple[dict[str, Any], int]:
    """发一次请求，返回 (响应 JSON, 耗时毫秒)。"""
    started = time.perf_counter()
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    url, headers, payload = sign_request(
        access_key_id=config.aliyun_access_key_id,
        access_key_secret=config.secret_value,
        action=action,
        endpoint=config.aliyun_endpoint,
        body=params,
        nonce=uuid.uuid4().hex,
        timestamp=timestamp,
    )
    try:
        async with httpx.AsyncClient(timeout=config.aliyun_timeout_seconds) as client:
            response = await client.post(url, content=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise AliyunModerationError(f"阿里云请求失败：{exc}") from exc
    latency_ms = int((time.perf_counter() - started) * 1000)

    try:
        data = response.json()
    except ValueError as exc:
        raise AliyunModerationError(
            f"阿里云返回非 JSON（HTTP {response.status_code}）",
            retryable=response.status_code >= 500,
        ) from exc

    code = data.get("Code")
    if response.status_code >= 400 or code not in (200, "200", None):
        raise AliyunModerationError(
            str(data.get("Message") or data.get("Msg") or f"HTTP {response.status_code}"),
            request_id=data.get("RequestId"),
            code=str(code) if code is not None else None,
            retryable=response.status_code >= 500 or response.status_code == 429,
        )
    return data, latency_ms


def build_service_parameters(
    *, text: str, image_urls: list[str], title: str | None = None
) -> str:
    """多模态接口的 `mainContent` 与 `mainImages` 都是必选。

    改昵称时带当前生效头像、换头像时带当前昵称，判定对象是「这个昵称配这个头像」。
    """
    main: dict[str, Any] = {
        "mainContent": text,
        "mainImages": [{"imageUrl": url} for url in image_urls],
    }
    if title:
        main["mainTitle"] = title
    return json.dumps({"mainData": main}, ensure_ascii=False, separators=(",", ":"))


async def submit(
    config: ModerationSettings,
    *,
    text: str,
    image_urls: list[str],
    data_id: str | None = None,
) -> tuple[SubmitResult, int]:
    params: dict[str, str] = {
        "Service": config.aliyun_service,
        "ServiceParameters": build_service_parameters(text=text, image_urls=image_urls),
    }
    if data_id:
        params["DataId"] = data_id
    data, latency_ms = await _invoke(config, SUBMIT_ACTION, params)
    payload = data.get("Data") or {}
    req_id = payload.get("ReqId") or payload.get("TaskId")
    if not req_id:
        raise AliyunModerationError(
            "阿里云未返回 ReqId", request_id=data.get("RequestId")
        )
    return (
        SubmitResult(
            req_id=str(req_id), request_id=data.get("RequestId"), raw=payload
        ),
        latency_ms,
    )


async def fetch_result(
    config: ModerationSettings, req_id: str
) -> tuple[ModerationResult, int]:
    data, latency_ms = await _invoke(config, RESULT_ACTION, {"ReqId": req_id})
    payload = data.get("Data") or {}
    risk_level = str(payload.get("RiskLevel") or "").lower()
    if not risk_level:
        # 任务还没算完时 Data 可能只有 ReqId，RiskLevel 缺失 —— 这不是失败，是「再等等」。
        raise AliyunModerationError(
            "阿里云结果未就绪",
            request_id=data.get("RequestId"),
            code="PENDING",
            retryable=True,
        )

    labels: list[RiskLabel] = []
    for group in (payload.get("MainData"), *(payload.get("CommentDatas") or [])):
        if not isinstance(group, dict):
            continue
        for item in group.get("Results") or []:
            if isinstance(item, dict) and item.get("Label"):
                labels.append(
                    RiskLabel(
                        label=str(item.get("Label")),
                        description=str(item.get("Description") or ""),
                    )
                )
    # 去重但保留顺序，同一个标签可能同时出现在主内容与评论里
    deduped: list[RiskLabel] = []
    seen: set[str] = set()
    for label in labels:
        if label.label in seen:
            continue
        seen.add(label.label)
        deduped.append(label)

    return (
        ModerationResult(
            req_id=str(payload.get("ReqId") or req_id),
            risk_level=risk_level,
            labels=tuple(deduped),
            raw=payload,
        ),
        latency_ms,
    )


def decide(risk_level: str, config: ModerationSettings) -> str:
    """把风险等级翻译成 pass / review / block。

    `low` 与 `none` 都放行：low 是「疑似但很弱」，落到人工会把队列撑爆。
    """
    level = risk_level.lower()
    if level in config.aliyun_block_levels:
        return "block"
    if level in config.aliyun_review_levels:
        return "review"
    return "pass"


def estimate_cost_micros(
    *, image_count: int, text_chars: int, config: ModerationSettings
) -> int:
    """按图片张数 + 文本千字数计费（向上取整），与返回的 token 无关。"""
    if image_count <= 0 and text_chars <= 0:
        return 0
    units = (max(text_chars, 0) + 999) // 1000
    return image_count * config.price_image_micros + units * config.price_text_per_1k_micros
