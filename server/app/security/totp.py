"""Staff TOTP (RFC 6238, 30 s, 6 digits). Secrets are AES-GCM encrypted at rest
with ``CBG_STAFF_TOTP_KEY`` and bound to the staff id; codes can't be replayed
(``totp_last_step``)."""

from __future__ import annotations

import os
import uuid
from datetime import datetime

import pyotp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ISSUER = "CBG Staff"
STEP = 30


def new_secret() -> str:
    return pyotp.random_base32()


def encrypt_secret(key: bytes, staff_id: uuid.UUID, secret: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, secret.encode(), b"cbg-staff-totp|" + staff_id.bytes)


def decrypt_secret(key: bytes, staff_id: uuid.UUID, blob: bytes) -> str | None:
    try:
        return AESGCM(key).decrypt(blob[:12], blob[12:], b"cbg-staff-totp|" + staff_id.bytes).decode()
    except (InvalidTag, ValueError):
        return None


def provisioning_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def verify(secret: str, code: str, now: datetime, last_step: int | None) -> int | None:
    """Return the matched time-step (accepting ±1 step of drift), or None.
    A step at or before ``last_step`` is a replay and is rejected."""
    if not code or not code.isdigit() or len(code) != 6:
        return None
    totp = pyotp.TOTP(secret)
    current = int(now.timestamp()) // STEP
    for step in (current, current - 1, current + 1):
        if last_step is not None and step <= last_step:
            continue
        if pyotp.utils.strings_equal(totp.generate_otp(step), code):
            return step
    return None


def code_at(secret: str, now: datetime) -> str:
    """Test helper: the code valid at ``now``."""
    return pyotp.TOTP(secret).generate_otp(int(now.timestamp()) // STEP)
