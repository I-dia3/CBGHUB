"""Cloud vault storage (spec §2.3): per-user envelope keys, AES-256-GCM
content-addressed blobs, a pluggable object store, per-user dedup only.

Object format: ``CBGB1 ‖ key_id (u32 BE) ‖ nonce (12) ‖ ciphertext‖tag`` with
AAD ``"cbg-blob-v1" ‖ user_id ‖ content_hash``. Object keys are HMACs under the
user's vault key, so the bucket reveals neither user ids nor content hashes.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import struct
import uuid
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.context import AppContext
from app.db.models import Blob, User, VaultKey
from app.errors import ApiError
from app.security.keywrap import unwrap_data_key, wrap_data_key

MAGIC = b"CBGB1"


# ------------------------------------------------------------- object store --


class BlobStore(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None: ...

    async def exists(self, key: str) -> bool: ...


class LocalFsBlobStore:
    """Files under a root directory (a Compose volume on the VPS; D-P6)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        if ".." in key or key.startswith("/") or "\\" in key:
            raise ValueError("unsafe object key")
        return self.root / key

    def _put(self, key: str, data: bytes) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp-{uuid.uuid4().hex}")
        tmp.write_bytes(data)
        os.replace(tmp, p)  # atomic: readers never see a partial object

    async def put(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self._put, key, data)

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(self._path(key).read_bytes)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(lambda: self._path(key).unlink(missing_ok=True))

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).exists)


class S3BlobStore:
    """Any S3-compatible store (S3, R2, B2, MinIO). ``client`` is a boto3-style
    S3 client; created lazily from settings when not supplied (boto3 is an
    optional dependency, installed only where S3 is used)."""

    def __init__(self, bucket: str, client: Any) -> None:
        self.bucket = bucket
        self.client = client

    @classmethod
    def from_settings(cls, s: Settings) -> S3BlobStore:
        import boto3  # optional dependency

        client = boto3.client(
            "s3",
            endpoint_url=s.cbg_s3_endpoint or None,
            region_name=s.cbg_s3_region,
            aws_access_key_id=s.cbg_s3_access_key_id,
            aws_secret_access_key=s.cbg_s3_secret_access_key,
        )
        return cls(s.cbg_s3_bucket, client)

    async def put(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self.client.put_object, Bucket=self.bucket, Key=key, Body=data)

    async def get(self, key: str) -> bytes:
        resp = await asyncio.to_thread(self.client.get_object, Bucket=self.bucket, Key=key)
        return await asyncio.to_thread(resp["Body"].read)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self.client.delete_object, Bucket=self.bucket, Key=key)

    async def exists(self, key: str) -> bool:
        try:
            await asyncio.to_thread(self.client.head_object, Bucket=self.bucket, Key=key)
            return True
        except Exception:  # noqa: BLE001 - botocore ClientError 404
            return False


def make_blob_store(s: Settings) -> BlobStore:
    return S3BlobStore.from_settings(s) if s.cbg_blob_store == "s3" else LocalFsBlobStore(s.cbg_blob_dir)


# --------------------------------------------------------------- vault keys --


def _vault_aad(user_id: uuid.UUID, key_id: int) -> bytes:
    return b"cbg-vault-v1|" + user_id.bytes + struct.pack(">I", key_id)


async def vault_key(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID) -> tuple[int, bytes]:
    """The user's active vault DEK, created on first use (race-safe)."""
    row = await session.scalar(select(VaultKey).where(VaultKey.user_id == user_id, VaultKey.status == "active"))
    if row is None:
        dek = os.urandom(32)
        wrapped, env = wrap_data_key(dek, _vault_aad(user_id, 1), ctx.key_wrapper)
        await session.execute(
            pg_insert(VaultKey)
            .values(user_id=user_id, key_id=1, wrapped_key=wrapped, key_envelope=env, status="active",
                    created_at=ctx.clock.now())
            .on_conflict_do_nothing()
        )
        row = await session.scalar(select(VaultKey).where(VaultKey.user_id == user_id, VaultKey.status == "active"))
        assert row is not None
    return row.key_id, unwrap_data_key(row.key_envelope, _vault_aad(user_id, row.key_id), ctx.key_wrapper)


async def vault_key_by_id(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, key_id: int) -> bytes:
    row = await session.get(VaultKey, (user_id, key_id))
    if row is None:
        raise ApiError(500, "vault_key_missing", "Vault key missing.")
    return unwrap_data_key(row.key_envelope, _vault_aad(user_id, key_id), ctx.key_wrapper)


def _tag(key: bytes, label: bytes) -> str:
    return hmac.new(key, label, hashlib.sha256).hexdigest()


def object_key(dek: bytes, user_id: uuid.UUID, content_hash: bytes) -> str:
    return f"v1/{_tag(dek, b'user|' + user_id.bytes)[:32]}/{_tag(dek, b'blob|' + content_hash)}"


def _aad(user_id: uuid.UUID, content_hash: bytes) -> bytes:
    return b"cbg-blob-v1" + user_id.bytes + content_hash


def seal(dek: bytes, key_id: int, user_id: uuid.UUID, content_hash: bytes, plaintext: bytes) -> bytes:
    nonce = os.urandom(12)
    return MAGIC + struct.pack(">I", key_id) + nonce + AESGCM(dek).encrypt(nonce, plaintext, _aad(user_id, content_hash))


def open_sealed(dek: bytes, user_id: uuid.UUID, content_hash: bytes, blob: bytes) -> bytes:
    if blob[:5] != MAGIC:
        raise ApiError(500, "vault_corrupt", "Stored content is damaged.")
    try:
        return AESGCM(dek).decrypt(blob[9:21], blob[21:], _aad(user_id, content_hash))
    except InvalidTag as exc:
        raise ApiError(500, "vault_corrupt", "Stored content is damaged.") from exc


def encrypt_small(dek: bytes, label: bytes, plaintext: bytes) -> bytes:
    """Encrypt a small value (e.g. a project title) bound to `label`."""
    nonce = os.urandom(12)
    return nonce + AESGCM(dek).encrypt(nonce, plaintext, b"cbg-field-v1|" + label)


def decrypt_small(dek: bytes, label: bytes, blob: bytes) -> bytes:
    return AESGCM(dek).decrypt(blob[:12], blob[12:], b"cbg-field-v1|" + label)


# -------------------------------------------------------------------- blobs --


async def missing(session: AsyncSession, user_id: uuid.UUID, hashes: list[bytes]) -> list[bytes]:
    if not hashes:
        return []
    have = set(
        (await session.scalars(select(Blob.content_hash).where(Blob.user_id == user_id, Blob.content_hash.in_(hashes)))).all()
    )
    seen: set[bytes] = set()
    out = []
    for h in hashes:
        if h not in have and h not in seen:
            seen.add(h)
            out.append(h)
    return out


async def bytes_used(session: AsyncSession, user_id: uuid.UUID) -> int:
    return int(await session.scalar(select(func.coalesce(func.sum(Blob.size), 0)).where(Blob.user_id == user_id)) or 0)


async def put_blob(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, claimed: bytes, data: bytes) -> bool:
    """Verify, encrypt, store. Returns False if this user already had it (dedup)."""
    s = ctx.settings
    if len(data) > s.cbg_vault_max_blob_bytes:
        raise ApiError(413, "storage_cap_reached", "This file is larger than the per-file limit.",
                       limit=s.cbg_vault_max_blob_bytes)
    actual = hashlib.sha256(data).digest()
    if not hmac.compare_digest(actual, claimed):
        raise ApiError(422, "hash_mismatch", "Uploaded content does not match its hash.")
    if await session.get(Blob, (user_id, actual)) is not None:
        return False
    # Serialise this user's uploads for the per-user byte cap.
    await session.scalar(select(User.id).where(User.id == user_id).with_for_update())
    if await bytes_used(session, user_id) + len(data) > s.cbg_vault_max_user_bytes:
        raise ApiError(409, "storage_cap_reached", "Your cloud storage limit has been reached.",
                       limit=s.cbg_vault_max_user_bytes)
    key_id, dek = await vault_key(ctx, session, user_id)
    sealed = seal(dek, key_id, user_id, actual, data)
    okey = object_key(dek, user_id, actual)
    await ctx.blob_store.put(okey, sealed)
    await session.execute(
        pg_insert(Blob)
        .values(user_id=user_id, content_hash=actual, object_key=okey, size=len(data), stored_size=len(sealed),
                vault_key_id=key_id, created_at=ctx.clock.now())
        .on_conflict_do_nothing()
    )
    await session.commit()
    return True


async def get_blob(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, content_hash: bytes) -> bytes:
    row = await session.get(Blob, (user_id, content_hash))
    if row is None:
        raise ApiError(404, "not_found", "Not found.")
    dek = await vault_key_by_id(ctx, session, user_id, row.vault_key_id)
    return open_sealed(dek, user_id, content_hash, await ctx.blob_store.get(row.object_key))
