import re

from app.services.display_names import display_name_for, generate_default_nickname

_PATTERN = re.compile(r"^Anchor用户 [A-HJ-NP-Z2-9]{8}$")


def test_generate_default_nickname_is_distinguishable() -> None:
    first = generate_default_nickname()
    second = generate_default_nickname()

    assert _PATTERN.fullmatch(first)
    assert _PATTERN.fullmatch(second)
    assert first != second


def test_display_name_prefers_wechat_nickname() -> None:
    claims = {"profile": {"nickname": "  微信 小锚  ", "headimgurl": "https://img"}}

    assert display_name_for("wechat", claims) == "微信 小锚"


def test_display_name_prefers_alipay_nickname() -> None:
    claims = {"profile": {"nick_name": "支付宝小二"}}

    assert display_name_for("alipay", claims) == "支付宝小二"


def test_display_name_truncates_to_app_limit() -> None:
    claims = {"profile": {"nickname": "锚" * 30}}

    result = display_name_for("wechat", claims)

    assert len(result) == 24
    assert result == "锚" * 24


def test_display_name_truncates_emoji_by_utf16_units() -> None:
    claims = {"profile": {"nickname": "😀" * 20}}

    result = display_name_for("wechat", claims)

    # App 的 Dart String.length 把 emoji 算 2 个单位，12 个刚好到上限。
    assert result == "😀" * 12


def test_display_name_falls_back_when_missing_or_blank() -> None:
    assert _PATTERN.fullmatch(display_name_for(None, None))
    assert _PATTERN.fullmatch(display_name_for("alipay", {"profile": {}}))
    assert _PATTERN.fullmatch(display_name_for("wechat", {"profile": {"nickname": " "}}))
