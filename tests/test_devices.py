from app.services.devices import display_device_name


def test_xiaomi_market_name() -> None:
    assert display_device_name("Xiaomi 25019PNF3C") == "小米15 Ultra"


def test_samsung_model_codes() -> None:
    assert display_device_name("Samsung SM-S918B") == "三星Galaxy S23 Ultra"
    assert display_device_name("SM-S9180") == "三星Galaxy S23 Ultra"


def test_other_brands() -> None:
    assert display_device_name("OPPO PHY110") == "OPPO Find X7 Ultra"
    assert display_device_name("vivo V2227A") == "vivo X90 Pro+"
    assert display_device_name("OnePlus CPH2447") == "一加11 5G"


def test_marketing_name_without_code_still_localized() -> None:
    assert display_device_name("Xiaomi Redmi Note 12 Pro+") == "红米Note 12 Pro+"
    assert display_device_name("Xiaomi Redmi K70 Pro") == "红米K70 Pro"


def test_market_name_from_system_property() -> None:
    assert display_device_name("Xiaomi Xiaomi 15 Ultra") == "小米15 Ultra"
    assert display_device_name("Samsung Galaxy S23 Ultra") == "三星Galaxy S23 Ultra"
    assert display_device_name("OPPO Find X7 Ultra") == "OPPO Find X7 Ultra"
    assert display_device_name("vivo X90 Pro+") == "vivo X90 Pro+"


def test_unknown_code_keeps_raw_label() -> None:
    assert display_device_name("Xiaomi ZZZZ999") == "Xiaomi ZZZZ999"


def test_non_android_labels_unchanged() -> None:
    assert display_device_name("iPhone15,2 (iOS 18.2)") == "iPhone15,2 (iOS 18.2)"
    assert display_device_name("MacBookPro18,3 (macOS 15.1)") == "MacBookPro18,3 (macOS 15.1)"
    assert display_device_name("LENOVO 21CB (Windows 11)") == "LENOVO 21CB (Windows 11)"


def test_platform_names() -> None:
    assert display_device_name("android") == "Android"
    assert display_device_name("macos") == "macOS"


def test_user_agent_fallback() -> None:
    assert display_device_name("Dart/3.13 (dart:io)") == "App 客户端"
    assert display_device_name("python-httpx/0.28.1") == "API 客户端"
    assert (
        display_device_name(
            None,
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "Chrome/131.0.0.0 Safari/537.36",
        )
        == "Chrome · macOS"
    )


def test_empty_values() -> None:
    assert display_device_name(None) is None
    assert display_device_name("   ") is None
    assert display_device_name("未知设备") == "未知设备"
