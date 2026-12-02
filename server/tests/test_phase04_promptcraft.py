"""Branch-generated image prompt vectors through the Python port (Branch c0c8aaf)."""

from __future__ import annotations

import json

from app.ai import promptcraft
from tests.conftest import REPO_DIR

V = json.loads((REPO_DIR / "crates" / "branch_core" / "test-vectors" / "branch-images.json").read_text(encoding="utf-8"))


def test_styles_and_helpers():
    assert promptcraft.STYLES == V["styles"]
    for c in V["first_sentence"]:
        assert promptcraft.first_sentence(c["input"]) == c["first"], c
    for c in V["trim_end"]:
        assert promptcraft.trim_end(c["input"]) == c["trimmed"], c
    for c in V["default_style"]:
        assert promptcraft.default_style(c["slot"], c["preferred"]) == c["style"], c
    for c in V["aspect"]:
        assert promptcraft.aspect_of(c["slot"]) == c["aspect"]


def test_craft_prompt_vectors():
    for c in V["prompts"]:
        i = c["input"]
        got = promptcraft.craft_prompt(
            i["slot"], i["record"], i["name"], i["style"], setting=i.get("setting"), mood=i.get("mood"),
            visual_style=i.get("visualStyle"), places=i.get("places"),
        )
        assert got == c["prompt"], i
