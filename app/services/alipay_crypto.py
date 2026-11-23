"""支付宝 RSA2 签名与验签的公共小工具。"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding


def sign_content(params: Mapping[str, str]) -> str:
    """支付宝签名串：去掉空值，按 key 字典序拼接。"""
    return "&".join(
        f"{key}={params[key]}" for key in sorted(params) if str(params[key]) != ""
    )


def sign(private_key_text: str, content: str) -> str:
    private_key = load_private_key(private_key_text)
    signature = private_key.sign(
        content.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256()
    )
    return base64.b64encode(signature).decode("ascii")


def verify(public_key_text: str, content: str, signature_b64: str) -> bool:
    public_key = load_public_key(public_key_text)
    try:
        public_key.verify(
            base64.b64decode(signature_b64),
            content.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError):
        return False
    return True


def load_private_key(raw: str) -> Any:
    pem = normalize_pem(raw, "PRIVATE KEY")
    try:
        return serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid private key") from exc


def load_public_key(raw: str) -> Any:
    pem = normalize_pem(raw, "PUBLIC KEY")
    try:
        return serialization.load_pem_public_key(pem.encode("ascii"))
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid public key") from exc


def normalize_pem(raw: str, label: str) -> str:
    text = (raw or "").strip().replace("\\n", "\n")
    if not text:
        raise ValueError("empty key")
    if "BEGIN" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return "\n".join(lines) + "\n"
    body = "".join(text.split())
    wrapped = "\n".join(body[index : index + 64] for index in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{wrapped}\n-----END {label}-----\n"
