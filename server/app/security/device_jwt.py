"""Desktop sync access tokens (spec §4.1, D-P11): 15 minutes, HS256 with
their OWN secret and audience, minted on device activate/refresh. Every sync
request re-checks the device row and entitlement, so revocation still bites
within one request."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

import jwt

ISSUER = "cbg-device"
AUDIENCE = "cbg-sync"
ALGORITHM = "HS256"


@dataclass(frozen=True, slots=True)
class DeviceClaims:
    user_id: uuid.UUID
    device_id: uuid.UUID
    session_epoch: int


class InvalidDeviceToken(Exception):
    pass


def issue_device_access_token(
    secret: str, *, user_id: uuid.UUID, device_id: uuid.UUID, session_epoch: int, now: datetime, ttl_seconds: int
) -> tuple[str, int]:
    iat = int(now.timestamp())
    exp = iat + ttl_seconds
    token = jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": str(user_id), "did": str(device_id), "epo": session_epoch,
         "iat": iat, "exp": exp},
        secret,
        algorithm=ALGORITHM,
    )
    return token, exp


def decode_device_access_token(secret: str, token: str, *, now: datetime) -> DeviceClaims:
    try:
        c = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "did", "iss", "aud"], "verify_exp": False, "verify_iat": False},
        )
        if not isinstance(c.get("epo"), int) or not isinstance(c["exp"], int) or int(now.timestamp()) >= c["exp"]:
            raise InvalidDeviceToken("expired or malformed")
        return DeviceClaims(uuid.UUID(c["sub"]), uuid.UUID(c["did"]), c["epo"])
    except (jwt.PyJWTError, ValueError, KeyError, TypeError) as exc:
        raise InvalidDeviceToken(str(exc)) from exc
