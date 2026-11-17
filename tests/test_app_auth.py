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
