"""Phase 03 shared vectors through the Python binding: Branch's own TypeScript
output (normalize / hash / fingerprints / verbatim) and the chunker offsets,
identical to the pure-Rust lib (cargo test) and the WASM build (smoke.mjs)."""

from __future__ import annotations

import json

import branch_core

from tests.conftest import REPO_DIR

VECTORS = REPO_DIR / "crates" / "branch_core" / "test-vectors"
AI = json.loads((VECTORS / "branch-ai.json").read_text(encoding="utf-8"))
RAG = json.loads((VECTORS / "rag-chunks.json").read_text(encoding="utf-8"))


def _js(v):
    """`{"undefined": true}` encodes JavaScript `undefined` → `None`."""
    return None if v == {"undefined": True} else json.dumps(v)


def test_normalize_and_hash():
    for c in AI["normalize"]:
        assert branch_core.branch_normalize(_js(c["input"])) == c["normalized"], c
    for c in AI["hash"]:
        assert branch_core.branch_hash(c["input"]) == c["hash"], c


def test_fingerprints():
    for c in AI["fingerprints"]:
        if c["kind"] == "field":
            got = branch_core.field_fingerprint(c["type"], c["id"], c["field"], _js(c["value"]))
        elif c["kind"] == "create":
            got = branch_core.create_fingerprint(c["type"], c["name"])
        else:
            got = branch_core.idea_fingerprint(c["text"])
        assert got == c["fingerprint"], c


def test_verbatim_quotes():
    for c in AI["verbatim"]:
        assert branch_core.contains_verbatim(c["prose"], c["quote"]) is c["verbatim"], c


def test_chunk_vectors_and_utf16_offsets():
    assert (branch_core.CHUNK_TARGET, branch_core.CHUNK_MIN, branch_core.CHUNK_MAX) == (
        RAG["target"],
        RAG["min"],
        RAG["max"],
    )
    for c in RAG["cases"]:
        chunks = branch_core.chunk_scene(c["text"])
        assert [list(k) for k in chunks] == c["chunks"], c["name"]
        units = c["text"].encode("utf-16-le")
        for _, start, end in chunks:
            piece = units[start * 2 : end * 2].decode("utf-16-le")
            assert branch_core.utf16_slice(c["text"], start, end) == piece
            assert piece == piece.strip()
        assert branch_core.utf16_len(c["text"]) == len(units) // 2
