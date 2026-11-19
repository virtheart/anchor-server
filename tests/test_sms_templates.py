"""短信多模板：后台按业务分别配置 CODE，发送时按场景取模板。"""

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.security import generate_csrf_token, generate_session_token, hash_session_token
from app.models.admin import AdminSession, AdminUser
from app.models.settings import AppSetting
from app.services.sms import SmsNotConfigured, SmsSendError, send_template_sms
from app.services.sms_settings import (
    SMS_TEMPLATES_KEY,
    SmsSettings,
    default_template_codes,
    get_sms_settings,
    get_sms_settings_view,
)


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _restore_sms_settings() -> AsyncIterator[None]:
    """保存/恢复整组短信配置。

    后台保存接口会顺手写 enabled / access_key_id 这些字段，测试里用假值
    提交会覆盖本机开发库里的真实配置，所以跑完要原样放回去。
    """
    async with SessionLocal() as db:
        rows = (
            await db.execute(select(AppSetting).where(AppSetting.group_name == "sms"))
        ).scalars().all()
        snapshot = [
            (row.key, row.value, row.secret_ciphertext, row.is_secret) for row in rows
        ]
    yield
    async with SessionLocal() as db:
        await db.execute(delete(AppSetting).where(AppSetting.group_name == "sms"))
        for key, value, cipher, is_secret in snapshot:
            db.add(
                AppSetting(
                    key=key,
                    group_name="sms",
                    value=value,
                    secret_ciphertext=cipher,
                    is_secret=is_secret,
                )
            )
        await db.commit()


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> AsyncIterator[dict[str, str]]:
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    async with SessionLocal() as db:
        record = AdminUser(
            email=f"sms-admin-{uuid.uuid4().hex}@example.com",
            password_hash="x",
            display_name="短信管理员",
            role="superadmin",
        )
        db.add(record)
        await db.flush()
        db.add(
            AdminSession(
                admin_user_id=record.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db.commit()
        admin_id = record.id
    client.cookies.set(settings.admin_session_cookie_name, token)
    client.cookies.set(settings.admin_csrf_cookie_name, csrf_token)
    try:
        yield {"x-csrf-token": csrf_token}
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(AppSetting).where(AppSetting.key == SMS_TEMPLATES_KEY))
            await db.execute(delete(AdminUser).where(AdminUser.id == admin_id))
            await db.commit()


def test_default_codes_cover_every_business_scenario() -> None:
    codes = default_template_codes()
    # 平台已经申请下来的模板，开箱即用，后台上线后不需要再抄一遍。
    assert codes["login"] == "SMS_477420019"
    assert codes["reset"] == "SMS_477360021"
    assert codes["membership_activated"] == "SMS_512671716"
    assert codes["membership_expiring"] == "SMS_512561708"
    assert codes["refund"] == "SMS_512571753"


async def test_missing_template_variable_is_reported_before_sending() -> None:
    config = SmsSettings(templates=default_template_codes())
    with pytest.raises(SmsSendError) as error:
        # 会员开通模板需要 planName 与 endTime，只给一个必须当场报错，
        # 而不是发出去被阿里云按模板校验拒掉。
        await send_template_sms(
            config,
            template_key="membership_activated",
            phone="13800000000",
            params={"planName": "Pro"},
        )
    assert "缺少变量" in str(error.value)


async def test_cleared_template_reports_not_configured() -> None:
    templates = default_template_codes()
    templates["refund"] = ""
    config = SmsSettings(templates=templates)
    with pytest.raises(SmsNotConfigured):
        await send_template_sms(
            config,
            template_key="refund",
            phone="13800000000",
            params={"orderNo": "A1", "amount": "1.00"},
        )


async def test_admin_reads_five_templates(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    response = await client.get("/api/admin/settings/sms", headers=admin)
    assert response.status_code == 200, response.text
    data = response.json()
    keys = [item["key"] for item in data["templates"]]
    assert keys == ["login", "reset", "membership_activated", "membership_expiring", "refund"]
    activated = next(item for item in data["templates"] if item["key"] == "membership_activated")
    assert activated["code"] == "SMS_512671716"
    assert activated["variables"] == ["planName", "endTime"]


async def test_admin_updates_one_template_only(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    async with SessionLocal() as db:
        before = await get_sms_settings(db)
    response = await client.put(
        "/api/admin/settings/sms",
        headers=admin,
        json={
            "enabled": True,
            "endpoint": "dysmsapi.aliyuncs.com",
            "access_key_id": "test-key",
            "sign_name": "贵州云轻软网络科技",
            "templates": {"membership_expiring": "SMS_999999999"},
        },
    )
    assert response.status_code == 200, response.text
    async with SessionLocal() as db:
        config = await get_sms_settings(db)
    assert config.template_code("membership_expiring") == "SMS_999999999"
    # 没提交的模板保持原值，不会被旧客户端清空。
    assert config.template_code("login") == before.template_code("login")
    assert config.template_code("refund") == before.template_code("refund")


async def test_unknown_template_key_is_rejected(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    response = await client.put(
        "/api/admin/settings/sms",
        headers=admin,
        json={
            "enabled": True,
            "endpoint": "dysmsapi.aliyuncs.com",
            "access_key_id": "test-key",
            "sign_name": "贵州云轻软网络科技",
            "templates": {"not_a_template": "SMS_1"},
        },
    )
    assert response.status_code == 422


async def test_legacy_single_template_still_works() -> None:
    """0.0.5 之前只有一个 template_code，升级后应视为登录模板。"""
    legacy_code = f"SMS_{secrets.randbelow(900000) + 100000}"
    async with SessionLocal() as db:
        await db.execute(
            delete(AppSetting).where(AppSetting.key == "sms.aliyun.template_code")
        )
        db.add(
            AppSetting(
                key="sms.aliyun.template_code",
                group_name="sms",
                value=legacy_code,
                is_secret=False,
            )
        )
        await db.commit()
    try:
        async with SessionLocal() as db:
            view = await get_sms_settings_view(db)
        login = next(item for item in view.templates if item.key == "login")
        assert login.code == legacy_code
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(AppSetting).where(AppSetting.key == "sms.aliyun.template_code")
            )
            await db.commit()
