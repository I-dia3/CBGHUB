"""Phase 04 dialogue vectors through the Python binding (identical to cargo test and WASM)."""

from __future__ import annotations

import json

import branch_core

from tests.conftest import REPO_DIR

V = json.loads((REPO_DIR / "crates" / "branch_core" / "test-vectors" / "dialogue.json").read_text(encoding="utf-8"))


def test_dialogue_vectors():
    for c in V["cases"]:
        got = [list(s) for s in branch_core.dialogue_script(c["text"], V["cast"])]
        assert got == c["segments"], c["name"]
        for _, start, end, _ in got:
            piece = branch_core.utf16_slice(c["text"], start, end)
            assert piece == piece.strip()
