"""新账号默认展示名：第三方昵称优先，拿不到时生成带随机后缀的名字。"""

import unicodedata
from secrets import choice
from typing import Any

from app.services.oauth_profile import profile_of

_DEFAULT_PREFIX = "Anchor用户"
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_NICKNAME_UNITS = 24


def _utf16_units(text: str) -> int:
    """App 的昵称校验按 Dart UTF-16 长度算，emoji 占 2 个单位。"""

    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _clean_nickname(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None

    result: list[str] = []
    units = 0
    for char in cleaned:
        if unicodedata.category(char).startswith("C"):
            continue
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > _NICKNAME_UNITS:
            break
        result.append(char)
        units += width

    nickname = "".join(result).strip()
    return nickname if _utf16_units(nickname) >= 2 else None


def generate_default_nickname() -> str:
    """后台可区分的默认名，避免所有未填昵称的账号都叫「Anchor 用户」。"""

    suffix = "".join(choice(_ALPHABET) for _ in range(8))
    return f"{_DEFAULT_PREFIX} {suffix}"


def display_name_for(provider: str | None, claims: dict[str, Any] | None) -> str:
    """建号时的展示名：第三方昵称可用则沿用，否则用随机默认名。"""

    if provider and claims:
        nickname, _ = profile_of(provider, claims)
        cleaned = _clean_nickname(nickname)
        if cleaned:
            return cleaned
    return generate_default_nickname()
