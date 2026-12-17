"""Branch's Phase 10/11/13 AI contract (Branch ``c0c8aaf``; Phase 13 Stage 3 added the command
wire schema; Stage 3b, ``950948f``, the command extra fields and rules; the tool-calling chat its tools and rules;
Stage 4, Fit & Ripple's schema and task; Phase 14 Stage 1, the Co-Writing Canvas's tools and rules),
generated from Branch's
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
    # Persona v2 (Phase 13): the assistant is named Kanu
    "persona": "ed09e0cb892b8c75f6ec28741880ad4492270c2b5d2877e9b4def3032254ff69",
    "wire_schema": "6d101c929e2b0d0aae1574428fb2576a39b5626447228b5b4361ac9144cd38ca",
    "findings_schema": "2583fcb1e000dd7b104fc63e565ef511fdc14abdcc1e8dc10b2de67b7ea04b4c",
    # Phase 13 Stage 3: WIRE_SCHEMA plus commands, prose_edits and proposal evidence (Branch COMMAND_WIRE_SCHEMA)
    "command_wire_schema": "bf357687977855200653c22d10a69825c96086f0ce8fda994abef10ddce13cc2",
    # The tool-calling chat (/ai/chat): Branch CHAT_TOOLS (the only tools forwarded, exactly) and CHAT_SYSTEM
    "chat_tools": "4ad00988a135525026c08ba29d8e8f0fbd511549fdf991499ae7b241a7464199",
    "chat_system": "1dd4ce48d6ac87121e4408c051d2cdb3ca2c157a692c3dae6c987860774e48b5",
    # Phase 13 Stage 4: Fit & Ripple (Branch RIPPLE_SCHEMA and RIPPLE_TASK, word for word)
    "ripple_schema": "f7de5394f83057a62109e838731a1d16095828f1acb125d23fe3bd1a9236d613",
    "ripple_task": "a4904a4ce9b5c528dd3b9f6ac539410043dd5a6ff051e6f2f26c6c841d392e0d",
    # Phase 14 Stage 1: the Co-Writing Canvas (/ai/chat mode "canvas"): Branch CANVAS_TOOLS (the reads + write_canvas,
    # the only tools forwarded there, exactly) and CANVAS_SYSTEM
    "canvas_tools": "7488d63bfe80a04082db87330059a3c4a224ec295f697e0fc332917ffa45f4f5",
    "canvas_system": "948ed646008e1f40e71aab9eb78f60305293a7910e7bf074aaacf78641c3539f",
}

# Branch intents answered with the command wire schema (Branch ``COMMAND_INTENTS``)
COMMAND_INTENTS = frozenset({"ask", "prose_edit", "sync"})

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
    # Persona v2 (Phase 13): the assistant is named Kanu
    if data.get("persona_version") != 2:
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


def command_wire_schema() -> dict[str, Any]:
    return contract()["command_wire_schema"]


def ripple_schema() -> dict[str, Any]:
    return contract()["ripple_schema"]


def ripple_task() -> str:
    """Fit & Ripple's task, Branch's own wording (both engines ask the same thing)."""
    return str(contract()["ripple_task"])


def command_tools() -> dict[str, str]:
    """Branch command tool → the entity type it acts on (read_scene and search_story act on none)."""
    c = contract()
    return {t: c["command_tool_type"].get(t, "") for t in c["command_tools"]}


@cache
def chat_tools() -> dict[str, dict[str, Any]]:
    """Branch's chat tools by name, as pinned (OpenAI function format). Nothing to delete, nothing Editorial."""
    return {t["function"]["name"]: t for t in contract()["chat_tools"]}


@cache
def chat_tool_hashes() -> dict[str, str]:
    return {name: canonical_hash(t) for name, t in chat_tools().items()}


def chat_prose_tool() -> str:
    """The one chat tool offered only with an attached passage (propose_prose_edit)."""
    return str(contract()["chat_prose_tool"])


def chat_system() -> str:
    return contract()["chat_system"]


@cache
def canvas_tools() -> dict[str, dict[str, Any]]:
    """Phase 14 Stage 1: the canvas's tools by name, as pinned: Ask's three reads and write_canvas, nothing else."""
    return {t["function"]["name"]: t for t in contract()["canvas_tools"]}


@cache
def canvas_tool_hashes() -> dict[str, str]:
    return {name: canonical_hash(t) for name, t in canvas_tools().items()}


def canvas_tool() -> str:
    """The tool that exists only in a canvas (write_canvas): refused anywhere else."""
    return str(contract()["canvas_tool"])


def canvas_system() -> str:
    return contract()["canvas_system"]


def canvas_max_words() -> int:
    return int(contract()["canvas_max_words"])


def max_tool_steps() -> int:
    """The most rounds of tool calls answering one writer turn; the next call must reply in words."""
    return int(contract()["max_tool_steps"])


def max_commands() -> int:
    return int(contract()["max_commands"])


def schema_kind(schema: Any) -> str | None:
    """'wire' / 'findings' / 'command' / 'ripple' when ``schema`` is exactly one of Branch's contract schemas."""
    try:
        h = canonical_hash(schema)
    except (TypeError, ValueError, branch_core.BranchCoreError):
        return None
    if h == PINNED["wire_schema"]:
        return "wire"
    if h == PINNED["findings_schema"]:
        return "findings"
    if h == PINNED["command_wire_schema"]:
        return "command"
    if h == PINNED["ripple_schema"]:
        return "ripple"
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
