import json
import secrets

from alibabacloud_dysmsapi20170525 import models as sms_models
from alibabacloud_dysmsapi20170525.client import Client
from alibabacloud_tea_openapi import utils_models as open_api_models
from darabonba.runtime import RuntimeOptions

from app.services.sms_settings import SmsSettings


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
    if not config.sign_name or not config.template_code:
        raise SmsNotConfigured("短信签名或模板未配置")

    sdk_config = open_api_models.Config(
        access_key_id=config.access_key_id,
        access_key_secret=config.access_key_secret,
    )
    sdk_config.endpoint = config.endpoint
    return Client(sdk_config)


async def send_sms_code(config: SmsSettings, *, phone: str, code: str) -> str:
    request = sms_models.SendSmsRequest(
        phone_numbers=phone,
        sign_name=config.sign_name,
        template_code=config.template_code,
        template_param=json.dumps({config.template_param_name: code}),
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


async def send_test_sms(config: SmsSettings, *, phone: str) -> str:
    code = f"{secrets.randbelow(900000) + 100000:06d}"
    return await send_sms_code(config, phone=phone, code=code)
