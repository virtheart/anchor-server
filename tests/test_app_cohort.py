from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from app.core.app_tokens import create_access_token
from app.core.db import SessionLocal, engine
from app.models.app_user import AppUser, AppUserSession


@pytest.fixture(autouse=True)
async def _dispose_db_engine() -> AsyncIterator[None]:
    yield
    await engine.dispose()


async def _create_user(cohort: str) -> tuple[UUID, dict[str, str]]:
    async with SessionLocal() as db:
        user = AppUser(
            email=f"cohort-{uuid4().hex}@example.com",
            display_name="分组测试",
            cohort=cohort,
        )
        db.add(user)
        await db.flush()
        session = AppUserSession(
            app_user_id=user.id,
            refresh_token_hash=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            device_name="pytest",
        )
        db.add(session)
        await db.commit()
        token, _ = create_access_token(user_id=user.id, session_id=session.id)
        return user.id, {"Authorization": f"Bearer {token}"}


async def test_products_hide_ai_credits_for_standard_user(
    client: httpx.AsyncClient,
) -> None:
    _, headers = await _create_user("standard")
    response = await client.get("/api/app/billing/products", headers=headers)
    assert response.status_code == 200, response.text
    kinds = {item["kind"] for item in response.json()["items"]}
    assert "ai_credits" not in kinds
    assert "pro_lifetime" in kinds


async def test_products_show_ai_credits_for_beta_user(
    client: httpx.AsyncClient,
) -> None:
    _, headers = await _create_user("beta")
    response = await client.get("/api/app/billing/products", headers=headers)
    assert response.status_code == 200, response.text
    kinds = {item["kind"] for item in response.json()["items"]}
    assert "ai_credits" in kinds


async def test_standard_user_cannot_order_ai_credits(
    client: httpx.AsyncClient,
) -> None:
    _, headers = await _create_user("standard")
    response = await client.post(
        "/api/app/billing/orders",
        headers=headers,
        json={"product_code": "ai_100"},
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "ai_unavailable"
