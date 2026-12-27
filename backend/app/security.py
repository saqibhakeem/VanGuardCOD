"""Hashing and normalization helpers shared by API and seed code."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets

_PHONE_SEPARATORS = re.compile(r"[\s\-().]+")


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()


def normalize_phone(raw_phone: str) -> str:
    phone = _PHONE_SEPARATORS.sub("", raw_phone.strip())
    if phone.startswith("00"):
        phone = f"+{phone[2:]}"
    if phone.startswith("+"):
        digits = phone[1:]
        return f"+{digits}" if digits.isdigit() else phone
    digits = phone.lstrip("0")
    if not digits.isdigit():
        return phone
    if len(digits) == 10:
        return f"+92{digits}"
    return f"+{digits}"


_SCRYPT = {"n": 2**14, "r": 8, "p": 1}
_UNUSED_HASH = "00" * 16 + "$" + "00" * 64


def hash_password(password: str) -> str:
    """Return a salted scrypt hash as ``salt$digest``."""

    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    """Check a password in constant time, doing the same work for unknown users."""

    salt, digest = (stored or _UNUSED_HASH).split("$")
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    return hmac.compare_digest(candidate.hex(), digest) and stored is not None
