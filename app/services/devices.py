"""设备名归一化：把厂商上报的机型代码翻译成用户看得懂的市场名。

App 在 Android 上上报 `"${manufacturer} ${model}"`（例如 `Xiaomi 25019PNF3C`），
后台直接展示会全是代码。这里按 Google Play 官方设备清单把 Model 查成 Marketing
Name，再按品牌补中文（`小米15 Ultra`）。数据由 `scripts/build_device_models.py`
生成，随仓库放在 `app/data/device_models.json`。

只在展示层转换，不改库里的原始值：用户以后换设备、清单更新都能自愈；查不到时
原样返回，宁可不好看也不乱猜。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

_DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "device_models.json"

BRAND_DISPLAY: dict[str, str] = {
    "xiaomi": "小米",
    "redmi": "红米",
    "mi": "小米",
    "poco": "POCO",
    "huawei": "华为",
    "honor": "荣耀",
    "samsung": "三星",
    "oppo": "OPPO",
    "vivo": "vivo",
    "iqoo": "iQOO",
    "oneplus": "一加",
    "realme": "真我",
    "meizu": "魅族",
    "zte": "中兴",
    "nubia": "努比亚",
    "motorola": "摩托罗拉",
    "sony": "索尼",
    "google": "谷歌",
    "lenovo": "联想",
    "asus": "华硕",
    "nokia": "诺基亚",
    "nothing": "Nothing",
    "black shark": "黑鲨",
    "blackshark": "黑鲨",
    "infinix": "Infinix",
    "tecno": "TECNO",
    "itel": "itel",
    "tcl": "TCL",
    "hmd global": "HMD",
    "microsoft": "微软",
    "lg": "LG",
    "lge": "LG",
    "htc": "HTC",
    "sharp": "夏普",
    "fujitsu": "富士通",
    "kyocera": "京瓷",
    "fairphone": "Fairphone",
}

PLATFORM_NAMES = {
    "android": "Android",
    "ios": "iOS",
    "macos": "macOS",
    "windows": "Windows",
    "linux": "Linux",
}

_ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(BRAND_DISPLAY.items(), key=lambda item: len(item[0]), reverse=True)
)
_MODEL_CODE = re.compile(r"^[A-Z0-9][A-Z0-9._/+\-]*$")
_UA_HINTS = ("mozilla/", "dart/", "okhttp/", "python-", "curl/", "go-http-client/", "httpx/")


def _normalize(value: str) -> str:
    return " ".join(value.split())


def _starts_with_word(value: str, alias: str) -> bool:
    lowered = value.casefold()
    return (
        lowered == alias
        or lowered.startswith(f"{alias} ")
        or lowered.startswith(f"{alias}(")
        or lowered.startswith(f"{alias}-")
    )


def _has_cjk(value: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in value)


def _brand_display(brand: str) -> str | None:
    return BRAND_DISPLAY.get(brand.casefold())


@lru_cache(maxsize=1)
def _models() -> dict[str, list[list[str]]]:
    payload = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    models = payload.get("models")
    if not isinstance(models, dict):
        raise RuntimeError("device_models.json 格式不正确")
    return models


def _model_variants(model: str) -> tuple[str, ...]:
    key = _normalize(model).upper()
    variants = [key]
    for separator in ("/", "("):
        if separator in key:
            head = key.split(separator, 1)[0].strip()
            if head and head not in variants:
                variants.append(head)
    compact = key.replace(" ", "")
    if compact and compact not in variants:
        variants.append(compact)
    return tuple(variants)


def _lookup(brand: str | None, model: str) -> tuple[str, str] | None:
    models = _models()
    for key in _model_variants(model):
        entries = models.get(key)
        if not entries:
            continue
        if brand:
            wanted = brand.casefold()
            for entry in entries:
                if len(entry) == 2 and entry[0].casefold() == wanted:
                    return entry[0], entry[1]
            # 品牌对不上时，只有像机型代码的 key 才敢跨品牌认（例如把
            # "Xiaomi SM-S9180" 认成三星）；"ULTRA" 这种词不算。
            if not (any(char.isdigit() for char in key) and " " not in key):
                continue
        first = entries[0]
        if len(first) == 2:
            return first[0], first[1]
    return None


def _join_brand(brand: str, name: str) -> str:
    display = _brand_display(brand) or brand
    rest = name
    for alias, alias_display in _ALIASES:
        if _starts_with_word(name, alias):
            rest = _normalize(name[len(alias) :].lstrip(" -"))
            display = alias_display
            break
    rest = rest or name
    if _has_cjk(display):
        if rest.casefold().startswith(display.casefold()):
            return rest
        return f"{display}{rest}"
    if _starts_with_word(name, display) or _starts_with_word(name, brand):
        return name
    return f"{display} {rest}"


def _ua_display(user_agent: str | None) -> str | None:
    if not user_agent:
        return None
    lowered = user_agent.casefold()
    if lowered.startswith(("dart/", "okhttp/")):
        return "App 客户端"
    if (
        lowered.startswith(("python-", "python/"))
        or "httpx/" in lowered
        or "go-http-client" in lowered
    ):
        return "API 客户端"
    if lowered.startswith("curl/"):
        return "命令行"
    if "mozilla/" not in lowered:
        return None

    if "android" in lowered:
        platform = "Android"
    elif "iphone" in lowered or "ipad" in lowered:
        platform = "iOS"
    elif "windows" in lowered:
        platform = "Windows"
    elif "cros" in lowered:
        platform = "ChromeOS"
    elif "mac os x" in lowered or "macintosh" in lowered:
        platform = "macOS"
    elif "linux" in lowered:
        platform = "Linux"
    else:
        platform = ""

    if "edg/" in lowered:
        browser = "Edge"
    elif "firefox/" in lowered:
        browser = "Firefox"
    elif "chrome/" in lowered or "crios/" in lowered:
        browser = "Chrome"
    elif "safari/" in lowered:
        browser = "Safari"
    else:
        browser = ""

    if browser and platform:
        return f"{browser} · {platform}"
    return browser or platform or "浏览器"


def _looks_like_user_agent(label: str) -> bool:
    lowered = label.casefold()
    return any(hint in lowered for hint in _UA_HINTS)


def _parse_android(label: str) -> str:
    tokens = label.split(" ")
    for count in range(1, min(3, len(tokens) - 1) + 1):
        hit = _lookup(" ".join(tokens[:count]), " ".join(tokens[count:]))
        if hit:
            return _join_brand(*hit)
    hit = _lookup(None, label)
    if hit:
        return _join_brand(*hit)

    brand, rest = tokens[0], " ".join(tokens[1:])
    if _brand_display(brand) is None:
        return label
    if " " not in rest and any(char.isdigit() for char in rest) and _MODEL_CODE.match(rest.upper()):
        return label
    return _join_brand(brand, rest)


def display_device_name(device_name: str | None, user_agent: str | None = None) -> str | None:
    """返回适合展示的设备名；判断不了时保留原值。"""
    label = _normalize(device_name or "")
    if not label:
        return _ua_display(user_agent) or user_agent
    if label.casefold() in PLATFORM_NAMES:
        return PLATFORM_NAMES[label.casefold()]
    if "未知设备" in label or label.startswith(("iPhone", "iPad", "iPod")):
        return label
    lowered = label.casefold()
    if "(macos" in lowered or "(windows" in lowered or "(ios " in lowered:
        return label
    if _looks_like_user_agent(label):
        return _ua_display(label) or label
    return _parse_android(label)
