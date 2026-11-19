import json
import secrets
from datetime import UTC, datetime, timedelta

from alibabacloud_dysmsapi20170525 import models as sms_models
from alibabacloud_dysmsapi20170525.client import Client
from alibabacloud_tea_openapi import utils_models as open_api_models
from darabonba.runtime import RuntimeOptions

from app.services.sms_settings import SMS_TEMPLATE_MAP, SmsSettings


class SmsError(Exception):
    pass


class SmsNotConfigured(SmsError):
    pass


class SmsSendError(SmsError):
    pass


def _client(config: SmsSettings) -> Client:
    if not config.enabled:
        raise SmsNotConfigured("短信服务未启用")
    if not config.access_key_id or not config.access_key_secret:
        raise SmsNotConfigured("阿里云 AccessKey 未配置")
    if not config.sign_name:
        raise SmsNotConfigured("短信签名未配置")

    sdk_config = open_api_models.Config(
        access_key_id=config.access_key_id,
        access_key_secret=config.access_key_secret,
    )
    sdk_config.endpoint = config.endpoint
    return Client(sdk_config)


async def send_template_sms(
    config: SmsSettings,
    *,
    template_key: str,
    phone: str,
    params: dict[str, str],
) -> str:
    """按业务模板发送短信。

    模板变量名由模板内容决定（`${planName}` 之类），调用方只负责给值；
    缺变量时直接报错而不是让阿里云拒发，日志里能一眼定位是哪段文案没对齐。
    """
    definition = SMS_TEMPLATE_MAP.get(template_key)
    if definition is None:
        raise SmsNotConfigured(f"未知的短信模板：{template_key}")
    template_code = config.template_code(template_key)
    if not template_code:
        raise SmsNotConfigured(f"短信模板未配置：{definition.label}")

    values = {key: str(value) for key, value in params.items()}
    missing = [name for name in definition.variables if name not in values]
    if missing:
        raise SmsSendError(
            f"短信模板 {definition.label} 缺少变量：{', '.join(missing)}"
        )

    request = sms_models.SendSmsRequest(
        phone_numbers=phone,
        sign_name=config.sign_name,
        template_code=template_code,
        template_param=json.dumps(values, ensure_ascii=False),
    )
    runtime = RuntimeOptions(connect_timeout=5000, read_timeout=10000)
    try:
        response = await _client(config).send_sms_with_options_async(request, runtime)
    except SmsError:
        raise
    except Exception as exc:
        raise SmsSendError(f"短信发送失败：{type(exc).__name__}: {exc}") from exc

    body = response.body
    if response.status_code != 200 or body is None or body.code != "OK":
        code_text = getattr(body, "code", "UnknownError") if body else "UnknownError"
        message = getattr(body, "message", "短信服务返回异常") if body else "短信服务返回异常"
        raise SmsSendError(f"短信发送失败：{code_text}: {message}")
    return str(body.biz_id or "")


async def send_sms_code(
    config: SmsSettings,
    *,
    phone: str,
    code: str,
    template_key: str = "login",
) -> str:
    return await send_template_sms(
        config, template_key=template_key, phone=phone, params={"code": code}
    )


async def send_membership_activated_sms(
    config: SmsSettings,
    *,
    phone: str,
    plan_name: str,
    end_time: str,
) -> str:
    return await send_template_sms(
        config,
        template_key="membership_activated",
        phone=phone,
        params={"planName": plan_name, "endTime": end_time},
    )


async def send_membership_expiring_sms(
    config: SmsSettings,
    *,
    phone: str,
    plan_name: str,
    end_time: str,
    days_left: int,
) -> str:
    return await send_template_sms(
        config,
        template_key="membership_expiring",
        phone=phone,
        params={
            "planName": plan_name,
            "endTime": end_time,
            "daysLeft": str(days_left),
        },
    )


async def send_refund_completed_sms(
    config: SmsSettings,
    *,
    phone: str,
    order_no: str,
    amount: str,
) -> str:
    return await send_template_sms(
        config,
        template_key="refund",
        phone=phone,
        params={"orderNo": order_no, "amount": amount},
    )


async def send_test_sms(
    config: SmsSettings, *, phone: str, template_key: str = "login"
) -> str:
    """后台测试发送：按模板需要的变量塞样例值，便于逐个核对文案。"""
    definition = SMS_TEMPLATE_MAP.get(template_key)
    if definition is None:
        raise SmsNotConfigured(f"未知的短信模板：{template_key}")
    today = datetime.now(UTC).date()
    samples = {
        "code": f"{secrets.randbelow(900000) + 100000:06d}",
        "planName": "Pro",
        "endTime": (today + timedelta(days=30)).strftime("%Y-%m-%d"),
        "daysLeft": "3",
        "orderNo": f"TEST{today:%Y%m%d}0001",
        "amount": "9.90",
    }
    params = {name: samples.get(name, "测试") for name in definition.variables}
    return await send_template_sms(
        config, template_key=template_key, phone=phone, params=params
    )
