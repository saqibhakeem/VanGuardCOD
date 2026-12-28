"""Hashing and normalization helpers shared by API and seed code."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any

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


_PROCESS_SECRET = secrets.token_hex(32)


def _signing_key(purpose: str) -> bytes:
    from app.config import get_settings

    # Without SESSION_SECRET, sign-ins simply end when the server restarts.
    root = get_settings().session_secret or _PROCESS_SECRET
    return hmac.new(root.encode(), purpose.encode(), hashlib.sha256).digest()


def sign_token(purpose: str, claims: Mapping[str, Any], *, seconds: float) -> str:
    """Return a signed, expiring token that is only valid for one purpose."""

    body = json.dumps({**claims, "exp": int(time.time() + seconds)}, separators=(",", ":"))
    payload = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    signature = hmac.new(_signing_key(purpose), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def read_token(purpose: str, token: str | None) -> dict[str, Any] | None:
    """Return the claims of a genuine, unexpired token, otherwise None."""

    payload, _, signature = (token or "").partition(".")
    expected = hmac.new(_signing_key(purpose), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    return claims if claims.get("exp", 0) > time.time() else None


def valid_twilio_signature(
    auth_token: str | None, url: str, form: Mapping[str, str], signature: str | None
) -> bool:
    """Check X-Twilio-Signature. Placeholder tokens never count as real ones."""

    if not auth_token or auth_token.lower().startswith("mock") or not signature:
        return False
    signed = url + "".join(f"{key}{form[key]}" for key in sorted(form))
    digest = hmac.new(auth_token.encode(), signed.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest), signature.encode())


def valid_meta_signature(app_secret: str | None, body: bytes, signature: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 header."""

    if not app_secret or not signature:
        return False
    expected = "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())
