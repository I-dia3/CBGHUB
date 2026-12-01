"""Creator Stamps: envelope encryption at rest + DB-level immutability."""

from __future__ import annotations

import uuid

import branch_core
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import CreatorStamp
from app.security.keywrap import KeyUnwrapError, LocalKeyWrapper, open_private_key
from app.services.stamps import sign_manifest
from tests.helpers import register


async def _stamp(ctx, user_id: str) -> CreatorStamp:  # noqa: ANN001
    async with ctx.sessionmaker() as s:
        st = await s.scalar(select(CreatorStamp).where(CreatorStamp.user_id == uuid.UUID(user_id)))
        assert st is not None
        return st


async def test_private_key_only_stored_encrypted_and_signs(client, ctx):
    body = await register(client)
    st = await _stamp(ctx, body["user"]["id"])
    env = st.key_envelope
    assert env["alg"] == "AES-256-GCM" and env["kek_id"] == "kek-test" and env["aad_version"] == 1
    assert set(env) == {"alg", "kek_id", "wrapped_dek", "nonce", "aad_version"}
    seed = open_private_key(st.encrypted_private_key, env, st.creator_stamp_id, ctx.key_wrapper)
    assert len(seed) == 32 and seed not in st.encrypted_private_key
    assert bytes(branch_core.public_key_from_seed(seed)) == st.public_key
    assert branch_core.derive_creator_stamp_id(st.public_key) == st.creator_stamp_id

    signed = sign_manifest(ctx, st, {"creator_stamp_id": st.creator_stamp_id, "pen_name": st.pen_name, "format_version": 1})
    assert branch_core.verify_branch_signature(signed.manifest_bytes, signed.signature, st.public_key) == "valid"


async def test_wrong_kek_or_aad_fails(client, ctx):
    st = await _stamp(ctx, (await register(client))["user"]["id"])
    other = LocalKeyWrapper("kek-test", b"\x99" * 32)
    with pytest.raises(KeyUnwrapError):
        open_private_key(st.encrypted_private_key, st.key_envelope, st.creator_stamp_id, other)
    with pytest.raises(KeyUnwrapError):  # ciphertext can't be moved to another stamp id
        open_private_key(st.encrypted_private_key, st.key_envelope, "CBG-0000-0000-0000-0000", ctx.key_wrapper)
    with pytest.raises(KeyUnwrapError):
        open_private_key(st.encrypted_private_key, {**st.key_envelope, "kek_id": "unknown"}, st.creator_stamp_id, ctx.key_wrapper)


async def test_no_api_returns_private_material(client, ctx):
    body = await register(client)
    me = (await client.get("/api/v1/me")).text
    st = await _stamp(ctx, body["user"]["id"])
    assert st.key_envelope["wrapped_dek"] not in me and "encrypted_private_key" not in me


@pytest.mark.parametrize(
    "assignment",
    [
        "creator_stamp_id = 'CBG-0000-0000-0000-0000'",
        "public_key = decode(repeat('00', 32), 'hex')",
        "encrypted_private_key = '\\x00'::bytea",
        "key_envelope = '{}'::jsonb",
        "created_at = now() - interval '1 day'",
    ],
)
async def test_immutable_columns_rejected_by_trigger(client, ctx, owner_engine: AsyncEngine, assignment):
    body = await register(client)
    # Even the table OWNER (full privileges) is stopped by the trigger.
    async with owner_engine.connect() as c:
        with pytest.raises(Exception, match="immutable except pen_name"):
            await c.execute(text(f"UPDATE creator_stamps SET {assignment} WHERE user_id = :u"), {"u": body["user"]["id"]})


async def test_delete_rejected_and_app_role_lacks_privileges(client, ctx, owner_engine: AsyncEngine):
    body = await register(client)
    uid = body["user"]["id"]
    async with owner_engine.connect() as c:
        with pytest.raises(Exception, match="cannot be deleted"):
            await c.execute(text("DELETE FROM creator_stamps WHERE user_id = :u"), {"u": uid})
    async with ctx.engine.connect() as c:
        with pytest.raises(Exception, match="permission denied"):
            await c.execute(text("DELETE FROM creator_stamps WHERE user_id = :u"), {"u": uid})
    async with ctx.engine.connect() as c:
        with pytest.raises(Exception, match="permission denied"):
            await c.execute(text("UPDATE creator_stamps SET public_key = public_key WHERE user_id = :u"), {"u": uid})


async def test_pen_name_update_allowed(client, ctx):
    body = await register(client)
    async with ctx.engine.begin() as c:
        await c.execute(text("UPDATE creator_stamps SET pen_name = 'New Pen' WHERE user_id = :u"), {"u": body["user"]["id"]})
    assert (await _stamp(ctx, body["user"]["id"])).pen_name == "New Pen"
