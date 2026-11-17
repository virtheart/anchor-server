import base64
import hashlib
import re
import secrets
import unicodedata

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

_password_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
)


class PasswordPolicyError(ValueError):
    pass


def normalize_email(email: str) -> str:
    return unicodedata.normalize("NFKC", email).strip().lower()


def hash_password(password: str) -> str:
    validate_password_strength(password)
    return _password_hasher.hash(password)


def hash_app_password(password: str) -> str:
    """哈希已按 App 策略校验过的密码；不套用后台管理员策略。"""
    return _password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _password_hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def validate_password_strength(password: str) -> None:
    if len(password) < 12:
        raise PasswordPolicyError("密码至少需要 12 个字符")
    if len(password) > 128:
        raise PasswordPolicyError("密码不能超过 128 个字符")
    categories = sum(
        bool(pattern.search(password))
        for pattern in (
            re.compile(r"[a-z]"),
            re.compile(r"[A-Z]"),
            re.compile(r"\d"),
            re.compile(r"[^a-zA-Z0-9]"),
        )
    )
    if categories < 3:
        raise PasswordPolicyError("密码需包含大小写字母、数字、符号中的至少三类")


def generate_session_token() -> str:
    return secrets.token_urlsafe(48)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _fernet() -> Fernet:
    digest = hashlib.sha256(settings.app_secret_key.get_secret_value().encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("无法解密敏感配置，请检查 APP_SECRET_KEY 是否变更") from exc
