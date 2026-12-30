"""Branch's Phase 10/11/13 AI contract (Branch ``c0c8aaf``; Phase 13 Stage 3 added the command
wire schema; Stage 3b, ``950948f``, the command extra fields and rules; the tool-calling chat its tools and rules;
Stage 4, Fit & Ripple's schema and task; Phase 14 Stage 1, the Co-Writing Canvas's tools and rules; Stage 1A, the
Writers' Room: persona v3, the Lead's persona and Desk rules, the side tools, recall and their caps; Stage 1C, Send to
Kanu's stage_passage: placement only; Phase 16 Stage B, the names a writer may choose for each agent),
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
import re
from functools import cache
from pathlib import Path
from typing import Any

import branch_core

CONTRACT_PATH = Path(__file__).with_name("branch_contract.json")

# sha256(JCS(part)) for the versions this gateway supports.
PINNED: dict[str, str] = {
    # Persona v4 (Phase 16 Stage B): v3 (Kanu, the canon showrunner, with the Lead as its colleague) and how it talks
    "persona": "da3af9077471f65a72aac1bb71a5aec286ed6e2ff047a0f270219d3ccbcb6a9e",
    # Phase 16 Stage B: added last to a chat whose reply the writer will hear
    "spoken_system": "538a39b2aec74431b1f3352c646dec37e9150b3bb43668be20cbf47212babdf8",
    "wire_schema": "6d101c929e2b0d0aae1574428fb2576a39b5626447228b5b4361ac9144cd38ca",
    "findings_schema": "2583fcb1e000dd7b104fc63e565ef511fdc14abdcc1e8dc10b2de67b7ea04b4c",
    # Phase 13 Stage 3: WIRE_SCHEMA plus commands, prose_edits and proposal evidence (Branch COMMAND_WIRE_SCHEMA)
    "command_wire_schema": "bf357687977855200653c22d10a69825c96086f0ce8fda994abef10ddce13cc2",
    # The tool-calling chat (/ai/chat): Branch CHAT_TOOLS (the only tools forwarded, exactly) and CHAT_SYSTEM
    # Phase 14 Stage 4: re-pinned for Kanu's wiki tools (update_wiki_article, add_canon_note, add_progression_stage,
    # record_custody) and the wiki rule; Kanu in Ask only (never a canvas, never the Lead's)
    "chat_tools": "6b61712233e1fbc55895b4dca24bf37ef688da643995a5562c5045412b918f26",
    "chat_system": "28ed6b6f55809e78de864e0e9f7c689e1872cb541e670edc701fc4c0ffb3b559",
    # Phase 13 Stage 4: Fit & Ripple (Branch RIPPLE_SCHEMA and RIPPLE_TASK, word for word)
    "ripple_schema": "f7de5394f83057a62109e838731a1d16095828f1acb125d23fe3bd1a9236d613",
    "ripple_task": "a4904a4ce9b5c528dd3b9f6ac539410043dd5a6ff051e6f2f26c6c841d392e0d",
    # Phase 14 Stage 1: the Co-Writing Canvas (/ai/chat mode "canvas"): Branch CANVAS_TOOLS (the reads + write_canvas,
    # the only tools forwarded there, exactly) and CANVAS_SYSTEM
    "canvas_tools": "7488d63bfe80a04082db87330059a3c4a224ec295f697e0fc332917ffa45f4f5",
    "canvas_system": "3a5004fe35e432a955534d16e852fba0ca56346ef516aef65f01280219072cd9",
    # Phase 14 Stage 1A: the Writers' Room. The agents' names (no agent is named in platform code), the Lead's
    # persona v1 and Desk rules, each agent's side rules, the side tools and the ones only the Lead has, recall_memory,
    # the Lead's own tools (the reads, recall, write_canvas: never a canon tool), and the side and memory caps
    "agent_names": "6870a488267da7df3e1b3d4f39bb5b2d6c520618cd3f13fd4cd7ff75186c94c5",
    # Phase 16 Stage B (P1): the names a writer may choose for each agent, the default first
    "agent_choices": "76c752795562a17717c0dde46dc4b0f3bb2fd4d562fd6872eda515ec82e16982",
    "lead_persona": "54fa3e0d0033c98034b676cf5e1d6306388f267350fb1d0744efe9275249596c",
    "lead_system": "8a9db58799b48604dbbace53e7f0865b08d78e19fae5bae3b84b94219cac059e",
    "side_system": "b7517a15074cbd219d07e6e3c52c411bfc98e066721c1a0633e613cfb625a686",
    "side_tools": "73a8db41e9f27589e934ed7c8c764505b6c6fcc4b56c0e051f3f53e3970319ae",
    "lead_only_side": "fb3d65b154f0ed7c4c26e16db64d37555a901512f0b21569fa442021615e0d19",
    "recall_tool": "7679797a71ae0b36285043c38495b17af5cd49d6d7921b66c89859723d45302c",
    "lead_tools": "03e373d4fe4d4703709bda3753bac120d6ec401f8cf0ccf63f882067e1d00219",
    "side_caps": "6f9cccd3a5bb761ca306fd8aa2ab694c280ad078727a47c9d890bb42a31f5c85",
    "memory_caps": "4dedca56655e9390fec2129dce3dd91d127235b4747a4fbcdf884b29a42c97af",
    # Phase 14 Stage 1D: canvas_system and lead_system re-pinned for the passage rule (story prose in passage blocks; the
    # canvas is pure prose, never questions or notes)
    # Phase 14 Stage 1B: Notebooks & Writing Clusters. lead_tools above now ends with the notebook tools; the two
    # that draft get the canvas's output ceiling, and Branch's caps on them
    "page_draft_tools": "8c177e69c3b426aad317e4b9473257d90afeb37ab91386a319c22de2317c725e",
    "page_caps": "2f0c8ccf480fd4200f5001cb407da2353f6aa2e63b31943374662cdbf29097de",
    # Phase 14 Stage 1C: Send to Kanu. stage_passage (Branch STAGE_TOOL) asks only for placement metadata (scene_id,
    # position, anchor_quote, reason), never the passage; Kanu's in Ask, never a canvas, never the Lead's
    "stage_tool": "16fc57f7fb692948d55a933b5ad0bc0a1316027142cf8c5d2bee03b4a933d822",
}

AGENTS = ("kanu", "lead")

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
    # Persona v4 and the Lead's persona v2 (Phase 16 Stage B: warmer; every earlier rule word for word)
    if data.get("persona_version") != 4:
        raise ContractDrift("unsupported Branch PERSONA version")
    if data.get("lead_persona_version") != 2:
        raise ContractDrift("unsupported Branch LEAD_PERSONA version")
    for part, pin in PINNED.items():
        if canonical_hash(data[part]) != pin:
            raise ContractDrift(f"Branch contract drift in {part}: regenerate and re-pin deliberately")
    return data


def persona() -> str:
    return contract()["persona"]


def spoken_system() -> str:
    """Phase 16 Stage B: added last to a chat request whose reply the writer will hear."""
    return str(contract()["spoken_system"])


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


# ------------------------------------------------- Phase 14 Stage 1A: Writers' Room --


def agent_name(agent: str) -> str:
    """The name the writer knows an agent by (Branch's own words; the platform never names one itself)."""
    return str(contract()["agent_names"][agent])


def names_supported(names: dict[str, str]) -> bool:
    """Phase 16 Stage B: every name is one Branch lets the writer choose for that agent."""
    choices = contract()["agent_choices"]
    return all(name in choices[agent] for agent, name in names.items())


def in_names(text: str, names: dict[str, str] | None) -> str:
    """Branch's (or the platform's) own words with the names the writer chose for Kanu and the Lead (Branch
    ``inNames``). Only ever given prompt text, never the writer's canon, words or memory: a character may be called
    Kanu too."""
    swap = {agent_name(a): n for a, n in (names or {}).items() if n != agent_name(a)}
    if not swap:
        return text
    return re.sub(r"\b(?:" + "|".join(map(re.escape, swap)) + r")\b", lambda m: swap[m[0]], text)


def tool_in_names(tool: dict[str, Any], names: dict[str, str] | None) -> dict[str, Any]:
    """An offered tool with its description in the chosen names (only the model reads it; Branch sends the pinned one)."""
    fn = tool["function"]
    return {**tool, "function": {**fn, "description": in_names(fn["description"], names)}}


def lead_persona() -> str:
    return str(contract()["lead_persona"])


def lead_system() -> str:
    """The Lead's rules in the Brainstorm Desk, after its persona."""
    return str(contract()["lead_system"])


def side_system(agent: str) -> str:
    """The side-note rules an agent receives after its own rules."""
    return str(contract()["side_system"][agent])


@cache
def side_tools(agent: str) -> dict[str, dict[str, Any]]:
    """The side tools an agent may call, by name: Kanu has post_desk_note and mark_turn; the Lead also
    note_thought and ask_boss."""
    c = contract()
    lead_only = set(c["lead_only_side"])
    return {t["function"]["name"]: t for t in c["side_tools"] if agent == "lead" or t["function"]["name"] not in lead_only}


def all_side_names() -> frozenset[str]:
    return frozenset(t["function"]["name"] for t in contract()["side_tools"])


def recall_tool() -> dict[str, Any]:
    return contract()["recall_tool"]


@cache
def lead_tools() -> dict[str, dict[str, Any]]:
    """The Lead's own tools by name, as pinned: Ask's three reads, recall_memory, write_canvas and (Stage 1B) the
    notebook tools. No canon tool."""
    return {t["function"]["name"]: t for t in contract()["lead_tools"]}


def stage_tool() -> dict[str, Any]:
    """Phase 14 Stage 1C: stage_passage, Kanu's placement call for Send to Kanu (metadata only, never prose)."""
    return contract()["stage_tool"]


@cache
def offered_tools(agent: str, mode: str) -> dict[str, dict[str, Any]]:
    """Every tool an agent may be offered in a mode, by name: its own (Ask's chat tools for Kanu, the canvas tools in
    a canvas, the Lead's tools in the Desk), recall_memory, and its side tools. The Lead never has a canon tool, and
    write_canvas exists only in a canvas or the Lead's Desk. Stage 1C: stage_passage is Kanu's, outside a canvas."""
    recall = recall_tool()
    if agent == "lead":
        own = canvas_tools() if mode == "canvas" else lead_tools()
    elif mode == "canvas":
        own = canvas_tools()
    else:
        stage = stage_tool()
        own = {**chat_tools(), stage["function"]["name"]: stage}
    return {**own, recall["function"]["name"]: recall, **side_tools(agent)}


@cache
def offered_tool_hashes(agent: str, mode: str) -> dict[str, str]:
    return {name: canonical_hash(t) for name, t in offered_tools(agent, mode).items()}


def page_draft_tools() -> frozenset[str]:
    """Phase 14 Stage 1B: the Lead's notebook tools that write a page (a turn offering one may draft at length)."""
    return frozenset(contract()["page_draft_tools"])


def page_caps() -> dict[str, int]:
    return contract()["page_caps"]


def side_caps() -> dict[str, int]:
    return contract()["side_caps"]


def memory_caps() -> dict[str, int]:
    return contract()["memory_caps"]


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
