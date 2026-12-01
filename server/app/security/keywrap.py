"""Envelope encryption for Creator Stamp private keys (spec §2.4, D1).

seed --AES-256-GCM(DEK, AAD=stamp id)--> encrypted_private_key
DEK  --KeyWrapper (KEK, AAD=stamp id)--> key_envelope.wrapped_dek

``KeyWrapper`` is the seam for AWS/GCP KMS; ``kek_id`` supports rotation with
no schema change. Plaintext never leaves this module except to the signer.
"""

from __future__ import annotations

import base64
import os
from typing import Any, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ALG = "AES-256-GCM"
AAD_VERSION = 1


class KeyUnwrapError(Exception):
    pass


class KeyWrapper(Protocol):
    @property
    def kek_id(self) -> str: ...

    def wrap(self, dek: bytes, aad: bytes) -> bytes: ...

    def unwrap(self, wrapped: bytes, kek_id: str, aad: bytes) -> bytes: ...


class LocalKeyWrapper:
    """KEK held in process memory (from ``CBG_KEK``). Older KEKs may be
    supplied for unwrapping during rotation."""

    def __init__(self, kek_id: str, kek: bytes, retired: dict[str, bytes] | None = None) -> None:
        if len(kek) != 32:
            raise ValueError("KEK must be 32 bytes")
        self._kek_id = kek_id
        self._keys = {kek_id: kek, **(retired or {})}

    @property
    def kek_id(self) -> str:
        return self._kek_id

    def wrap(self, dek: bytes, aad: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(self._keys[self._kek_id]).encrypt(nonce, dek, b"cbg-dek-v1|" + aad)

    def unwrap(self, wrapped: bytes, kek_id: str, aad: bytes) -> bytes:
        key = self._keys.get(kek_id)
        if key is None:
            raise KeyUnwrapError(f"unknown kek_id {kek_id!r}")
        try:
            return AESGCM(key).decrypt(wrapped[:12], wrapped[12:], b"cbg-dek-v1|" + aad)
        except (InvalidTag, ValueError) as exc:
            raise KeyUnwrapError("DEK unwrap failed") from exc


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def seal_private_key(seed: bytes, creator_stamp_id: str, wrapper: KeyWrapper) -> tuple[bytes, dict[str, Any]]:
    aad = f"cbg-stamp-v{AAD_VERSION}|{creator_stamp_id}".encode()
    dek = bytearray(os.urandom(32))
    try:
        nonce = os.urandom(12)
        ciphertext = AESGCM(bytes(dek)).encrypt(nonce, seed, aad)
        wrapped = wrapper.wrap(bytes(dek), aad)
    finally:
        for i in range(len(dek)):
            dek[i] = 0
    envelope = {
        "alg": ALG,
        "kek_id": wrapper.kek_id,
        "wrapped_dek": _b64(wrapped),
        "nonce": _b64(nonce),
        "aad_version": AAD_VERSION,
    }
    return ciphertext, envelope


def open_private_key(
    ciphertext: bytes, envelope: dict[str, Any], creator_stamp_id: str, wrapper: KeyWrapper
) -> bytes:
    if envelope.get("alg") != ALG or envelope.get("aad_version") != AAD_VERSION:
        raise KeyUnwrapError("unsupported envelope")
    aad = f"cbg-stamp-v{AAD_VERSION}|{creator_stamp_id}".encode()
    dek = wrapper.unwrap(base64.b64decode(envelope["wrapped_dek"]), envelope["kek_id"], aad)
    try:
        return AESGCM(dek).decrypt(base64.b64decode(envelope["nonce"]), ciphertext, aad)
    except (InvalidTag, ValueError) as exc:
        raise KeyUnwrapError("private key decrypt failed") from exc
