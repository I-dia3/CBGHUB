"""Branch's Phase 10/11 AI contract (Branch ``c0c8aaf``), generated from Branch's
own TypeScript into ``branch_contract.json`` (see
``crates/branch_core/test-vectors/fixtures/generate/branch-ai-vectors.test.ts``).

CBG pins the canonical (RFC 8785) SHA-256 of each versioned part it supports.
A regenerated contract whose persona or schemas drifted fails to load, so a
Branch-side change can never silently change what the gateway enforces.
"""

from __future__ import annotations

import hashlib
import json
from functools import cache
from pathlib import Path
from typing import Any

import branch_core

CONTRACT_PATH = Path(__file__).with_name("branch_contract.json")

# sha256(JCS(part)) for the versions this gateway supports.
PINNED: dict[str, str] = {
    "persona": "bb793c3c69aa75efe89dad017c78c372fd7e241f089d5635ff27d0b281cf85f5",
    "wire_schema": "6d101c929e2b0d0aae1574428fb2576a39b5626447228b5b4361ac9144cd38ca",
    "findings_schema": "2583fcb1e000dd7b104fc63e565ef511fdc14abdcc1e8dc10b2de67b7ea04b4c",
}

LENSES = ("contradiction", "gap", "logic", "world", "relationship")
MODEL_RULES = ("world-principle-broken", "world-conflict-ignored")


def canonical_hash(value: Any) -> str:
    """SHA-256 hex of the RFC 8785 canonical JSON of ``value``."""
    return hashlib.sha256(bytes(branch_core.jcs(json.dumps(value)))).hexdigest()


class ContractDrift(RuntimeError):
    pass


@cache
def contract() -> dict[str, Any]:
    data = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    if data.get("persona_version") != 1:
        raise ContractDrift("unsupported Branch PERSONA version")
    for part, pin in PINNED.items():
        if canonical_hash(data[part]) != pin:
            raise ContractDrift(f"Branch contract drift in {part}: regenerate and re-pin deliberately")
    return data


def persona() -> str:
    return contract()["persona"]


def directness_note(level: str | None) -> str:
    notes = contract()["directness_note"]
    return notes.get(level or "balanced", notes["balanced"])


def limits() -> dict[str, int]:
    return contract()["limits"]


def wire_schema() -> dict[str, Any]:
    return contract()["wire_schema"]


def findings_schema() -> dict[str, Any]:
    return contract()["findings_schema"]


def schema_kind(schema: Any) -> str | None:
    """'wire' / 'findings' when ``schema`` is exactly one of Branch's contract schemas."""
    try:
        h = canonical_hash(schema)
    except (TypeError, ValueError, branch_core.BranchCoreError):
        return None
    if h == PINNED["wire_schema"]:
        return "wire"
    if h == PINNED["findings_schema"]:
        return "findings"
    return None


@cache
def table_entity_types() -> dict[str, str]:
    """Branch table name → entity type (story and universe tables)."""
    c = contract()
    out = {table: etype for etype, table in c["story_table_of"].items()}
    out.update({table: etype for etype, table in c["shared_table_of"].items()})
    out.update({"manuscript_scenes": "manuscript_scene", "manuscript_chapters": "manuscript_chapter"})
    return out


def entity_noun(entity_type: str) -> str:
    return contract()["entity_noun"].get(entity_type, entity_type.replace("_", " ").title())
