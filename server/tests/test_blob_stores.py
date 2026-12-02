"""Blob store adapters (D-P6): local disk, and S3-compatible against an
in-process fake client (no network)."""

from __future__ import annotations

import io

import pytest

from app.services.vault import LocalFsBlobStore, S3BlobStore


class FakeS3:
    """The subset of the boto3 S3 client API the adapter uses."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803
        self.objects[(Bucket, Key)] = Body

    def get_object(self, *, Bucket: str, Key: str) -> dict:  # noqa: N803
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def delete_object(self, *, Bucket: str, Key: str) -> None:  # noqa: N803
        self.objects.pop((Bucket, Key), None)

    def head_object(self, *, Bucket: str, Key: str) -> None:  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise KeyError("404")


@pytest.mark.parametrize("kind", ["local", "s3"])
async def test_store_round_trip(kind, tmp_path):
    store = LocalFsBlobStore(tmp_path) if kind == "local" else S3BlobStore("vault", FakeS3())
    key = "v1/abcd/ef01"
    assert not await store.exists(key)
    await store.put(key, b"ciphertext")
    assert await store.exists(key)
    assert await store.get(key) == b"ciphertext"
    await store.put(key, b"replaced")
    assert await store.get(key) == b"replaced"
    await store.delete(key)
    assert not await store.exists(key)
    await store.delete(key)  # idempotent


async def test_local_store_refuses_unsafe_keys(tmp_path):
    store = LocalFsBlobStore(tmp_path)
    for bad in ("../escape", "/abs", "a\\b"):
        with pytest.raises(ValueError):
            await store.put(bad, b"x")
