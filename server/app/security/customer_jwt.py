"""Customer access JWTs (HS256 pinned). Staff never use JWTs at all."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

import jwt

ISSUER = "cbg-customer"
AUDIENCE = "cbg-api"
ALGORITHM = "HS256"


@dataclass(frozen=True, slots=True)
class AccessClaims:
    user_id: uuid.UUID
    session_id: uuid.UUID
    session_epoch: int


class InvalidAccessToken(Exception):
    pass


def issue_access_token(
    secret: str, *, user_id: uuid.UUID, session_id: uuid.UUID, session_epoch: int, now: datetime, ttl_seconds: int
) -> str:
    iat = int(now.timestamp())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": str(user_id),
        "sid": str(session_id),
        "epo": session_epoch,
        "iat": iat,
        "exp": iat + ttl_seconds,
    }
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


def decode_access_token(secret: str, token: str, *, now: datetime) -> AccessClaims:
    """Verify signature/iss/aud with PyJWT; expiry is checked against the
    injected clock (PyJWT would read the wall clock)."""
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "sid", "iss", "aud"], "verify_exp": False, "verify_iat": False},
        )
        if not isinstance(claims.get("epo"), int) or not isinstance(claims["exp"], int):
            raise InvalidAccessToken("bad claims")
        if int(now.timestamp()) >= claims["exp"]:
            raise InvalidAccessToken("expired")
        return AccessClaims(uuid.UUID(claims["sub"]), uuid.UUID(claims["sid"]), claims["epo"])
    except (jwt.PyJWTError, ValueError, KeyError, TypeError) as exc:
        raise InvalidAccessToken(str(exc)) from exc
