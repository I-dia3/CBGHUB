"""The Python binding must be byte-identical to the pure-Rust lib: same
shared vectors as ``cargo test`` (crates/branch_core/test-vectors)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta, timezone

import branch_core
import pytest

from tests.conftest import REPO_DIR

VECTORS = REPO_DIR / "crates" / "branch_core" / "test-vectors"


def load(name: str) -> dict:
    return json.loads((VECTORS / name).read_text(encoding="utf-8"))


def ts(v: int) -> datetime:
    return datetime.fromtimestamp(v, UTC)


def payload(p: dict) -> dict:
    out = dict(p)
    out["issued_at"] = ts(p["issued_at"])
    if "lease_expires_at" in p:
        out["lease_expires_at"] = ts(p["lease_expires_at"])
    return out


def test_keys_and_stamp_ids():
    k = load("keys.json")
    for c in k["creators"]:
        kp = branch_core.keypair_from_seed(bytes.fromhex(c["seed_hex"]))
        assert kp.public_key.hex() == c["public_key_hex"]
        assert kp.creator_stamp_id == c["creator_stamp_id"]
        assert branch_core.derive_creator_stamp_id(kp.public_key) == c["creator_stamp_id"]
        assert branch_core.is_valid_creator_stamp_id(kp.creator_stamp_id)
        assert "private_key" not in repr(kp) or "redacted" in repr(kp)
    assert branch_core.public_key_from_seed(bytes.fromhex(k["server"]["seed_hex"])).hex() == k["server"]["public_key_hex"]


def test_generated_keypair():
    kp = branch_core.generate_creator_keypair()
    assert len(kp.public_key) == 32 and len(kp.private_key) == 32
    assert branch_core.derive_creator_stamp_id(kp.public_key) == kp.creator_stamp_id
    assert kp.private_key.hex() not in repr(kp)


def test_device_ids():
    for c in load("device-ids.json")["cases"]:
        assert branch_core.derive_device_id_hash(c["app_id"], c["machine_id"]) == c["device_id_hash"]


def test_leases_byte_exact_and_verdicts():
    v = load("leases.json")
    seed = bytes.fromhex(v["server_seed_hex"])
    keys = {"server": bytes.fromhex(v["server_public_key_hex"]), "other": bytes.fromhex(v["other_public_key_hex"])}
    for lease in v["leases"]:
        token = branch_core.issue_device_license_lease(payload(lease["payload"]), seed)
        assert token == lease["token"], lease["name"]
        assert branch_core.lease_key_id(token) == lease["payload"]["kid"]
        for c in lease["checks"]:
            verdict = branch_core.verify_device_license_lease(
                token, c["device_id_hash"], keys[c["key"]], ts(c["now"]), expected_app_id=c["expected_app_id"]
            )
            assert verdict.status == c["status"], (lease["name"], c["name"])
            if verdict.status == "invalid_signature":
                assert verdict.claims is None
            else:
                assert verdict.claims["user_id"] == lease["payload"]["user_id"]
                assert verdict.claims["lease_expires_at"] == ts(lease["payload"]["lease_expires_at"])


def test_invalid_tokens():
    v = load("leases.json")
    pk = bytes.fromhex(v["server_public_key_hex"])
    for t in v["invalid_tokens"]:
        verdict = branch_core.verify_device_license_lease(
            t["token"], v["invalid_tokens_device_id_hash"], pk, ts(v["invalid_tokens_now"])
        )
        assert verdict.status == "invalid_signature", t["name"]
    # Non-string tokens are malformed input, not exceptions.
    assert branch_core.verify_device_license_lease(None, "0" * 64, pk, ts(0)).status == "invalid_signature"  # type: ignore[arg-type]


def test_issue_errors():
    v = load("leases.json")
    seed = bytes.fromhex(v["server_seed_hex"])
    for c in v["issue_errors"]:
        with pytest.raises(branch_core.BranchCoreError):
            branch_core.issue_device_license_lease(payload(c["payload"]), seed)
    good = payload(v["leases"][0]["payload"])
    with pytest.raises(ValueError):
        branch_core.issue_device_license_lease(good, seed[:31])
    with pytest.raises(ValueError, match="naive"):
        branch_core.issue_device_license_lease({**good, "issued_at": datetime(2027, 1, 1)}, seed)
    with pytest.raises(ValueError, match="unknown"):
        branch_core.issue_device_license_lease({**good, "extra": 1}, seed)


def test_aware_non_utc_datetimes_convert_exactly():
    v = load("leases.json")
    seed = bytes.fromhex(v["server_seed_hex"])
    lease = v["leases"][0]
    p = payload(lease["payload"])
    plus2 = timezone(timedelta(hours=2))
    p["issued_at"] = p["issued_at"].astimezone(plus2)
    p["lease_expires_at"] = p["lease_expires_at"].astimezone(plus2)
    assert branch_core.issue_device_license_lease(p, seed) == lease["token"]


def test_denial_notices():
    v = load("leases.json")
    seed = bytes.fromhex(v["server_seed_hex"])
    pk = bytes.fromhex(v["server_public_key_hex"])
    for n in v["denial_notices"]:
        token = branch_core.issue_denial_notice(payload(n["payload"]), seed)
        assert token == n["token"], n["name"]
        verdict = branch_core.verify_device_license_lease(token, n["device_id_hash"], pk, ts(n["now"]), expected_app_id="branch")
        assert verdict.status == n["status"]
        assert branch_core.verify_device_license_lease(token, n["device_id_hash"], pk, ts(0)).status != "valid"
    with pytest.raises(ValueError):
        branch_core.issue_denial_notice(payload(v["leases"][0]["payload"]), seed)  # has lease_expires_at


def test_manifests():
    v = load("manifests.json")
    seed = bytes.fromhex(v["creator_seed_hex"])
    signed = branch_core.sign_branch_manifest(v["manifest"], seed)
    assert signed.manifest_bytes == v["manifest_bytes"].encode()
    assert signed.signature.hex() == v["signature_hex"]
    for c in v["verify_cases"]:
        verdict = branch_core.verify_branch_signature(
            base64.b64decode(c["manifest_bytes_b64"]), bytes.fromhex(c["signature_hex"]), bytes.fromhex(c["public_key_hex"])
        )
        assert verdict == c["verdict"], c["name"]
    for c in v["canonical_cases"]:
        assert branch_core.canonical_json(json.loads(c["input"])) == c["canonical"].encode()
    for c in v["sign_errors"]:
        with pytest.raises(branch_core.BranchCoreError):
            branch_core.sign_branch_manifest(c["manifest"], seed)
    # Python-specific: bool is not int, non-str keys rejected.
    kp = branch_core.keypair_from_seed(seed)
    assert b'"flag":true' in branch_core.sign_branch_manifest({"creator_stamp_id": kp.creator_stamp_id, "flag": True}, seed).manifest_bytes
    with pytest.raises(branch_core.BranchCoreError):
        branch_core.sign_branch_manifest({"creator_stamp_id": kp.creator_stamp_id, 1: "x"}, seed)


def test_archive():
    v = load("archive.json")
    hashes = {}
    for c in v["cases"]:
        entries = [(e["path"], base64.b64decode(e["content_b64"])) for e in c["entries"]]
        h = branch_core.compute_branch_archive_hash(entries)
        assert h.hex() == c["hash_hex"], c["name"]
        hashes[c["name"]] = h
    assert hashes["base"] == hashes["reordered"]
    for c in v["rejects"]:
        entries = [(e["path"], base64.b64decode(e["content_b64"])) for e in c["entries"]]
        with pytest.raises(branch_core.BranchCoreError):
            branch_core.compute_branch_archive_hash(entries)
