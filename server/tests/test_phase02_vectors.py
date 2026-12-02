"""Phase 02 shared vectors through the Python binding: byte-identical to the
pure-Rust lib (cargo test) and the WASM build (smoke.mjs)."""

from __future__ import annotations

import json

import branch_core
import pytest

from tests.conftest import REPO_DIR
from tests.helpers import branch_files

VECTORS = REPO_DIR / "crates" / "branch_core" / "test-vectors"
PV = json.loads((VECTORS / "provenance.json").read_text(encoding="utf-8"))
FX = VECTORS / "fixtures"
AUTH = [(PV["authority"]["kid"], bytes.fromhex(PV["authority"]["public_key_hex"]))]


def test_jcs_and_record_fingerprints():
    for c in PV["jcs_cases"]:
        assert branch_core.jcs(c["input"]) == c["jcs"].encode()
        assert branch_core.record_fingerprint(c["input"]).hex() == c["fingerprint_hex"]


def test_certificates_reissue_byte_identical():
    s = PV["stamp"]
    for n in (1, 2):
        k = s[f"key{n}"]
        token = branch_core.issue_stamp_key_certificate(
            kid=PV["authority"]["kid"],
            creator_stamp_id=s["creator_stamp_id"],
            key_number=n,
            public_key=bytes.fromhex(k["public_key_hex"]),
            not_before=k["not_before"],
            issued_at=k["not_before"],
            authority_seed=bytes.fromhex(PV["authority"]["seed_hex"]),
        )
        assert token == k["certificate"]
        assert branch_core.verify_stamp_key_certificate(token, AUTH)["key_number"] == n
    with pytest.raises(branch_core.BranchCoreError):
        branch_core.verify_stamp_key_certificate(s["key2"]["certificate"], [("auth-test-1", b"\x01" * 32)])


def test_fixtures_match_rust_and_branch_json_round_trips():
    for f in PV["fixtures"]:
        data = (FX / f["file"]).read_bytes()
        insp = branch_core.inspect_branch(data)
        assert bytes(insp["content_root"]).hex() == f["content_root_hex"]
        assert (len(insp["entries"]), len(insp["records"]), insp["story_count"]) == (
            f["entry_count"],
            f["record_count"],
            f["story_count"],
        )
        assert insp["residue"] == f["residue"]
        assert branch_core.verify_branch_file(data, AUTH)["status"] == f["status"]
        stripped = branch_core.strip_for_work_for_hire(data)
        assert branch_core.verify_branch_file(stripped, AUTH)["status"] == f["stripped_status"]
        for path, content in branch_files(data).items():
            if path.endswith(".json"):  # Branch's own serialisation, byte for byte
                assert branch_core.branch_canonical_json(content.decode()) == content, path


def test_signed_provenance_byte_identical():
    sp = PV["signed"]
    data = (FX / sp["source"]).read_bytes()
    insp = branch_core.inspect_branch(data)
    m = insp["manifest"]
    facts = {
        "app_id": "branch",
        "app_version": m["app_version"],
        "archive_hash": bytes(insp["content_root"]),
        "entry_count": len(insp["entries"]),
        "format_version": m["format_version"],
        "kind": m["kind"],
        "project_id": m["project_id"],
        "save_id": m["save_id"],
        "schema_version": m["schema_version"],
        "creator_stamp_id": PV["stamp"]["creator_stamp_id"],
        "stamp_key": sp["stamp_key"],
        "pen_name": sp["pen_name"],
        "signed_at": sp["signed_at"],
    }
    mb, sb = branch_core.sign_provenance(
        facts, bytes.fromhex(PV["stamp"]["key2"]["seed_hex"]), PV["stamp"]["key2"]["certificate"]
    )
    assert (mb.decode(), sb.decode()) == (sp["manifest"], sp["signature"])
    report = branch_core.verify_branch_file((FX / sp["file"]).read_bytes(), AUTH)
    assert report["status"] == "signed_valid" and report["facts"]["pen_name"] == sp["pen_name"]


def test_strip_plan_lists_exactly_the_author_fields():
    plan = branch_core.unsigned_strip_plan((FX / "story-schema11.branch").read_bytes())
    assert sorted(a.split(":")[0] for a in plan) == ["blank", "blank", "remove"]
    assert "remove:data/writer-profile.json" in plan
    assert all(a.endswith((".byline", ".contact_block")) for a in plan if a.startswith("blank:"))


def test_tree_classification():
    def h(b: int) -> bytes:
        return bytes([b]) * 32

    base = {"files": {"manifest.json": h(1), "manuscript/a.txt": h(1)}, "records": {"data/story.json#characters/c": h(1)}}
    ours = {"files": {"manifest.json": h(2), "manuscript/a.txt": h(2)}, "records": {"data/story.json#characters/c": h(1)}}
    theirs = {"files": {"manifest.json": h(3), "manuscript/a.txt": h(1)}, "records": {"data/story.json#characters/c": h(3)}}
    assert branch_core.classify_trees(base, ours, theirs)["result"] == "stale_base"
    theirs["files"]["manuscript/a.txt"] = h(9)
    r = branch_core.classify_trees(base, ours, theirs)
    assert r["result"] == "conflict" and [c["key"] for c in r["conflicts"]] == ["file:manuscript/a.txt"]
