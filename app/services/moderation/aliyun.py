"""阿里云内容安全（Green 2022-03-02）多模态异步审核客户端。

走官方 Python SDK `alibabacloud_green20220302`（签名、Body 构建、超时都交给 SDK）：
- `Client.multimodal_async_moderation_async` → 提交，返回 `Data.ReqId`
- `Client.describe_multimodal_moderation_result_async` → 查询 `Data.RiskLevel`

用 `*_async` 而非同步方法：同步方法会阻塞事件循环，把整个 API 拖慢。
SDK 只认 snake_case 的模型字段，`to_map()` 出来的又是 PascalCase，
这里统一先 `to_map()` 再按原始 JSON 结构解析，避免两套字段名混用。

两个硬约束写死在代码里而不是交配置：
1. 查询接口不计费，所以成本只在提交时记；轮询记录 `billed=False`。
2. 任何失败都抛 [AliyunModerationError]，**绝不** fail-open ——
   AK 过期、网络抖动、SDK 抛错都必须让编排器转人工或拒绝。
否则「审核接口挂了 = 所有内容自动通过」，等于把审核关掉。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from alibabacloud_green20220302 import models as green_models
from alibabacloud_green20220302.client import Client
from alibabacloud_tea_openapi import models as open_api_models

from app.services.moderation.settings import ModerationSettings

SUBMIT_ACTION = "MultimodalAsyncModeration"
RESULT_ACTION = "DescribeMultimodalModerationResult"
DEFAULT_REGION = "cn-shanghai"


class AliyunModerationError(RuntimeError):
    """调用阿里云失败。带 `retryable` 让编排器区分「等会儿再试」和「彻底不行」。"""

    def __init__(
        self,
        message: str,
        *,
        request_id: str | None = None,
        code: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.request_id = request_id
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class RiskLabel:
    label: str
    description: str = ""


@dataclass(frozen=True)
class ModerationResult:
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
        }


@dataclass(frozen=True)
class SubmitResult:
    req_id: str
    request_id: str | None
    raw: dict[str, Any]


def _region_of(endpoint: str) -> str:
    """`green-cip.cn-shanghai.aliyuncs.com` → `cn-shanghai`。

    SDK 要求显式 region_id，但我们后台只让填 endpoint（换地域改一处就够）。
    """
    parts = [part for part in endpoint.split(".") if part]
    if len(parts) >= 3 and parts[-2] == "aliyuncs":
        return parts[-3]
    return DEFAULT_REGION


def build_client(config: ModerationSettings) -> Client:
    """按当前配置构造 SDK 客户端。

    超时沿用后台的 `aliyun_timeout_seconds`；SDK 用毫秒。
    连接超时压到 3 秒以内，避免 endpoint 不通时把整个请求拖满读超时。
    """
    timeout_ms = config.aliyun_timeout_seconds * 1000
    return Client(
        open_api_models.Config(
            access_key_id=config.aliyun_access_key_id,
            access_key_secret=config.secret_value,
            endpoint=config.aliyun_endpoint,
            region_id=_region_of(config.aliyun_endpoint),
            connect_timeout=min(3000, timeout_ms),
            read_timeout=timeout_ms,
        )
    )


def _body_map(response: Any) -> dict[str, Any]:
    """把 SDK 的响应体转成原始 JSON 结构（PascalCase）。

    `to_map()` 输出的就是接口原样字段（`Data.ReqId`、`Data.RiskLevel`），
    直接喂给后面的解析逻辑，不用为 SDK 再维护一套 attribute 读取。
    """
    body = getattr(response, "body", None)
    if body is None:
        return {}
    to_map = getattr(body, "to_map", None)
    return to_map() if callable(to_map) else {}


async def _invoke(
    config: ModerationSettings,
    action: str,
    params: dict[str, str],
) -> tuple[dict[str, Any], int]:
    """发一次 SDK 调用，返回 (响应 JSON, 耗时毫秒)。"""
    started = time.perf_counter()
    client = build_client(config)
    try:
        if action == SUBMIT_ACTION:
            response = await client.multimodal_async_moderation_async(
                green_models.MultimodalAsyncModerationRequest(
                    service=params["Service"],
                    service_parameters=params["ServiceParameters"],
                )
            )
        elif action == RESULT_ACTION:
            response = await client.describe_multimodal_moderation_result_async(
                green_models.DescribeMultimodalModerationResultRequest(
                    req_id=params["ReqId"]
                )
            )
        else:  # pragma: no cover - 只有内部两处调用，写错是编程错误
            raise AliyunModerationError(f"未知的阿里云接口：{action}")
    except AliyunModerationError:
        raise
    except Exception as exc:  # SDK 抛 TeaException / 网络异常等
        raise AliyunModerationError(
            f"阿里云 SDK 调用失败：{type(exc).__name__}: {exc}",
            retryable=True,
        ) from exc

    latency_ms = int((time.perf_counter() - started) * 1000)
    data = _body_map(response)
    status_code = int(getattr(response, "status_code", 0) or 0)
    code = data.get("Code")
    if status_code >= 400 or code not in (200, "200", None):
        raise AliyunModerationError(
            str(data.get("Message") or data.get("Msg") or f"HTTP {status_code}"),
            request_id=data.get("RequestId"),
            code=str(code) if code is not None else None,
            retryable=status_code >= 500 or status_code == 429,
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
        # 官方文档的字段是单数 `Result`；早期示例出现过 `Results`，两种都兜住，
        # 否则 RiskLevel 有值但命中标签永远是空的，后台队列就没有依据可看。
        items = group.get("Result") or group.get("Results") or []
        for item in items:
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
