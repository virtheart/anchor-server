from datetime import time

import pytest
from pydantic import ValidationError

from app.api.app_profile import OnboardingRequest
from app.services.auth_settings import (
    AppPasswordPolicyError,
    AuthPolicy,
    AuthPolicyUpdate,
    validate_app_password,
)


def test_default_password_policy_requires_length_letters_and_digits() -> None:
    policy = AuthPolicy()

    with pytest.raises(AppPasswordPolicyError, match="12–24"):
        validate_app_password("abc12345", policy)
    with pytest.raises(AppPasswordPolicyError, match="数字"):
        validate_app_password("abcdefghijkl", policy)

    validate_app_password("abcdefgh1234", policy)


def test_password_policy_can_require_symbol() -> None:
    policy = AuthPolicy(password_require_symbol=True)

    with pytest.raises(AppPasswordPolicyError, match="符号"):
        validate_app_password("abcdefgh1234", policy)

    validate_app_password("abcdefgh12!4", policy)


def test_password_policy_honours_custom_range() -> None:
    policy = AuthPolicy(password_min_length=8, password_max_length=10)

    validate_app_password("abcdefg1", policy)
    with pytest.raises(AppPasswordPolicyError):
        validate_app_password("abcdefgh1234", policy)


@pytest.mark.parametrize("minimum,maximum", [(7, 24), (8, 25), (20, 12)])
def test_password_policy_rejects_out_of_bounds_range(minimum: int, maximum: int) -> None:
    with pytest.raises(ValidationError):
        AuthPolicyUpdate(
            sms_login_enabled=True,
            sms_reset_enabled=True,
            password_min_length=minimum,
            password_max_length=maximum,
            password_require_letter=True,
            password_require_digit=True,
            password_require_symbol=False,
        )


def _onboarding(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "version": 1,
        "nickname": "  春春  ",
        "age": 26,
        "gender": "female",
        "focus_areas": ["work", "study"],
        "work_start": "09:00",
        "work_end": "18:00",
        "energy_peak": "morning",
        "timezone": "Asia/Shanghai",
        "notifications_opt_in": True,
    }
    payload.update(overrides)
    return payload


def test_onboarding_request_normalizes_values() -> None:
    request = OnboardingRequest(**_onboarding())

    assert request.nickname == "春春"
    assert request.work_start == time(9)
    assert request.work_end == time(18)
    assert request.focus_areas == ["work", "study"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"age": 13},
        {"gender": "unknown"},
        {"focus_areas": []},
        {"focus_areas": ["work", "work"]},
        {"work_start": "18:00", "work_end": "09:00"},
        {"work_start": "09:00", "work_end": "09:00"},
        {"nickname": "  "},
    ],
)
def test_onboarding_request_rejects_invalid_values(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        OnboardingRequest(**_onboarding(**overrides))
