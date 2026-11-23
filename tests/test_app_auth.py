import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.core.app_tokens import AccessTokenError, create_access_token, decode_access_token
from app.services.otp import OtpTargetError, normalize_otp_target, normalize_phone


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("19288304637", "19288304637"),
        (" 192 8830 4637 ", "19288304637"),
        ("+86 192-8830-4637", "19288304637"),
        ("008619288304637", "19288304637"),
        ("8619288304637", "19288304637"),
        ("１９２８８３０４６３７", "19288304637"),
    ],
)
def test_normalize_phone_accepts_mainland_formats(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "1288304637", "192883046371", "abcdefghijk", "+85219288304637"],
)
def test_normalize_phone_rejects_invalid_input(raw: str) -> None:
    with pytest.raises(OtpTargetError):
        normalize_phone(raw)


def test_normalize_otp_target_handles_channels() -> None:
    assert normalize_otp_target("phone", "+86 192 8830 4637") == "19288304637"
    assert normalize_otp_target("email", "  Notify@Virtheart.com ") == "notify@virtheart.com"


def test_normalize_otp_target_rejects_bad_email() -> None:
    with pytest.raises(OtpTargetError):
        normalize_otp_target("email", "not-an-email")


def test_access_token_round_trip() -> None:
    user_id, session_id = uuid4(), uuid4()
    token, expires_in = create_access_token(user_id=user_id, session_id=session_id)

    claims = decode_access_token(token)

    assert claims.user_id == user_id
    assert claims.session_id == session_id
    assert expires_in > 0


def test_access_token_rejects_tampering() -> None:
    token, _ = create_access_token(user_id=uuid4(), session_id=uuid4())
    header, payload, signature = token.split(".")
    tampered = ".".join((header, payload, signature[:-1] + ("A" if signature[-1] != "A" else "B")))

    with pytest.raises(AccessTokenError):
        decode_access_token(tampered)


def test_access_token_rejects_garbage() -> None:
    with pytest.raises(AccessTokenError):
        decode_access_token("not-a-jwt")


async def test_code_login_records_registration_ip_and_default_nickname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from fastapi import status

    from app.api import app_auth
    from app.core.db import get_session
    from app.main import app
    from app.models.app_user import AppUser

    class StubResult:
        def scalar_one_or_none(self) -> None:
            return None

    class StubDb:
        def __init__(self) -> None:
            self.added: list[object] = []
            self.committed = False

        async def execute(self, statement: object) -> StubResult:
            return StubResult()

        def add(self, obj: object) -> None:
            self.added.append(obj)

        async def flush(self) -> None:
            for obj in self.added:
                if isinstance(obj, AppUser):
                    obj.id = uuid4()
                    obj.status = "active"
                    obj.created_at = datetime.now(UTC)

        async def commit(self) -> None:
            self.committed = True

    class IssuedSession:
        access_token = "access-token"
        expires_in = 1800
        refresh_token = "refresh-token"
        refresh_expires_in = 2592000

    async def fake_verify(*args: object, **kwargs: object) -> None:
        return None

    async def fake_issue(*args: object, **kwargs: object) -> IssuedSession:
        return IssuedSession()

    monkeypatch.setattr(app_auth, "verify_code", fake_verify)
    monkeypatch.setattr(app_auth, "issue_app_session", fake_issue)
    db = StubDb()
    app.dependency_overrides[get_session] = lambda: db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/api/auth/login",
                json={
                    "channel": "email",
                    "target": "new.user@virtheart.com",
                    "code": "123456",
                },
                headers={"x-forwarded-for": "203.0.113.20, 10.0.0.1"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == status.HTTP_200_OK
    users = [obj for obj in db.added if isinstance(obj, AppUser)]
    assert len(users) == 1
    assert users[0].registration_ip == "203.0.113.20"
    assert re.fullmatch(r"Anchor用户 [A-HJ-NP-Z2-9]{8}", users[0].display_name)
    assert db.committed is True
