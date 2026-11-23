from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import delete, func, select

from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser
from app.models.billing import AiCreditTransaction, AiCreditWallet, BillingOrder
from app.models.membership import AppUserMembership, MembershipRedemption
from app.services import ai_credits, billing
from app.services.alipay_crypto import sign, sign_content, verify
from app.services.alipay_payment import build_app_pay_order, verify_notify
from app.services.alipay_settings import AlipayOAuthSettings


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


def _keypair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


def _config() -> AlipayOAuthSettings:
    private_key, public_key = _keypair()
    return AlipayOAuthSettings(
        enabled=True,
        payment_enabled=True,
        sandbox=True,
        app_id="2021000000000000",
        pid="2088000000000000",
        app_private_key=private_key,
        alipay_public_key=public_key,
    )


def test_order_string_signature_and_notify_verification() -> None:
    config = _config()
    order = SimpleNamespace(
        out_trade_no="HB261119100000ABCDEF",
        amount_cents=3990,
        product_name="Pro 永久版",
    )
    order_str = build_app_pay_order(config, order)
    params = dict(parse_qsl(order_str))
    assert params["method"] == "alipay.trade.app.pay"
    assert params["sign_type"] == "RSA2"
    assert params["notify_url"].endswith("/api/payments/alipay/notify")
    assert '"total_amount":"39.90"' in params["biz_content"]
    signature = params.pop("sign")
    assert verify(config.alipay_public_key, sign_content(params), signature)

    notify = {
        "app_id": config.app_id,
        "seller_id": config.pid,
        "out_trade_no": order.out_trade_no,
        "trade_no": "2026111922000000000001",
        "trade_status": "TRADE_SUCCESS",
        "total_amount": "39.90",
        "sign_type": "RSA2",
    }
    content = sign_content(
        {key: value for key, value in notify.items() if key not in ("sign", "sign_type")}
    )
    notify["sign"] = sign(config.app_private_key or "", content)
    assert verify_notify(config, notify)
    notify["total_amount"] = "0.01"
    assert not verify_notify(config, notify)


async def _create_user() -> AppUser:
    async with SessionLocal() as db:
        user = AppUser(email=f"billing-{uuid4().hex}@example.com", display_name="支付测试")
        db.add(user)
        await db.commit()
        return user


async def _cleanup(user_id) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(AppUser).where(AppUser.id == user_id))
        await db.commit()


async def test_settle_order_grants_once() -> None:
    user = await _create_user()
    try:
        async with SessionLocal() as db:
            order = BillingOrder(
                out_trade_no=f"HB{uuid4().hex[:18].upper()}",
                app_user_id=user.id,
                product_code="pro_lifetime",
                product_name="Pro 永久版",
                product_kind="pro_lifetime",
                amount_cents=3990,
                credits=100,
                duration_days=36500,
                status="pending",
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
            db.add(order)
            await db.commit()

            settled, changed = await billing.settle_order(
                db,
                out_trade_no=order.out_trade_no,
                trade_no="2026111922000000000001",
                raw_notify={"trade_status": "TRADE_SUCCESS"},
            )
            await db.commit()
            assert settled is not None and changed is True

            _, changed_again = await billing.settle_order(
                db,
                out_trade_no=order.out_trade_no,
                trade_no="2026111922000000000001",
                raw_notify={"trade_status": "TRADE_SUCCESS"},
            )
            await db.commit()
            assert changed_again is False

            membership = await db.get(AppUserMembership, user.id)
            assert membership is not None
            assert membership.lifetime is True
            assert membership.source == "payment"
            wallet = await db.get(AiCreditWallet, user.id)
            assert wallet is not None and wallet.balance == 100
            redemption_count = (
                await db.execute(
                    select(func.count()).select_from(MembershipRedemption).where(
                        MembershipRedemption.app_user_id == user.id
                    )
                )
            ).scalar_one()
            assert redemption_count == 1
    finally:
        await _cleanup(user.id)


async def test_ai_credits_consume_and_refund() -> None:
    user = await _create_user()
    try:
        async with SessionLocal() as db:
            await ai_credits.credit_points(db, user.id, 10)
            await ai_credits.consume_points(db, user.id, 3, kind="chat")
            await ai_credits.refund_points(db, user.id, 3, kind="chat")
            await db.commit()
            wallet = await db.get(AiCreditWallet, user.id)
            assert wallet is not None
            assert wallet.balance == 10
            assert wallet.total_purchased == 10
            assert wallet.total_consumed == 3
            transactions = (
                await db.execute(
                    select(func.count()).select_from(AiCreditTransaction).where(
                        AiCreditTransaction.app_user_id == user.id
                    )
                )
            ).scalar_one()
            assert transactions == 3
            with pytest.raises(ai_credits.InsufficientCredits):
                await ai_credits.consume_points(db, user.id, 20, kind="rebalance")
    finally:
        await _cleanup(user.id)
