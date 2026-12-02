"""Sealing helpers for Phase 04 data at rest (background results, cached audio).

Format: ``magic(5) ‖ key_id (u32 BE) ‖ nonce (12) ‖ AES-256-GCM ciphertext‖tag``
under the user's Phase 02 vault key, with a purpose-specific AAD so a sealed
result can never be opened as audio (or as a vault blob), and vice versa.
"""

from __future__ import annotations

import os
import struct
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

RESULT = b"CBGR1"
AUDIO = b"CBGA1"


def seal(magic: bytes, dek: bytes, key_id: int, aad: bytes, plaintext: bytes) -> bytes:
    nonce = os.urandom(12)
    return magic + struct.pack(">I", key_id) + nonce + AESGCM(dek).encrypt(nonce, plaintext, aad)


def key_id_of(magic: bytes, blob: bytes) -> int:
    if blob[:5] != magic:
        raise ValueError("not a sealed object of this kind")
    return struct.unpack(">I", blob[5:9])[0]


def open_sealed(magic: bytes, dek: bytes, aad: bytes, blob: bytes) -> bytes:
    if blob[:5] != magic:
        raise ValueError("not a sealed object of this kind")
    return AESGCM(dek).decrypt(blob[9:21], blob[21:], aad)


def result_aad(user_id: uuid.UUID, project_id: uuid.UUID, result_id: uuid.UUID) -> bytes:
    return b"cbg-result-v1" + user_id.bytes + project_id.bytes + result_id.bytes


def audio_aad(user_id: uuid.UUID, cache_key: bytes) -> bytes:
    return b"cbg-audio-v1" + user_id.bytes + cache_key
