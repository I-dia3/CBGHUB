"""Gateway operations behind ``/api/v1/ai/*`` (spec §2).

The server reads the vault and writes nothing to it: every output is a
guard-validated Proposal, Idea or Finding draft. Prompts, completions, queries
and excerpts are never logged or stored; logs carry ids, feature, alias,
token counts, latency and drop counts only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import contract, fairuse, indexer, prompts
from app.ai.canon import Canon, load_canon
from app.ai.guard import (
    Dropped,
    empty_wire,
    guard_commands,
    guard_findings,
    guard_findings_structural,
    guard_prose_edits,
    guard_ripple,
    guard_ripple_structural,
    guard_wire,
    parse_json,
)
from app.ai.retriever import Retrieval, retrieve
from app.ai.side import side_count, split_side
from app.ai.upstream import ChatResult, UpstreamUnavailable, estimate_tokens
from app.api.ai_schemas import AgentNamesIn, AssistIn, ChatIn, ConsultIn, RetrieveIn
from app.context import AppContext
from app.db.models import Project
from app.errors import ApiError
from app.services import sync

log = logging.getLogger("cbg.ai")

UNAVAILABLE = "Kanu is taking a break. Please try again in a few minutes."
REPAIR = "That reply was not one valid JSON object for the schema. Reply again with the JSON object only."
# After a reply cut off at max_tokens: ask again from the start, shorter (the cut-off text is not sent back)
SHORTER = ("Your previous reply was cut off before it ended. Answer again from the start, shorter: at most 4 items, "
           "each explanation in one sentence and each quote under 25 words. Reply with the JSON object only.")


def unavailable() -> ApiError:
    return ApiError(503, "ai_unavailable", UNAVAILABLE)


def unsupported(message: str) -> ApiError:
    return ApiError(400, "unsupported_request", message)


async def _project(session: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID) -> Project:
    p = await sync.get_project(session, user_id, project_id)  # another user's id → 404
    if not p.ai_index:
        raise ApiError(409, "ai_excluded", "This project isn't included in AI. Turn on “Include in AI” to use it.")
    return p


def _brief(body: Any, canon: Canon) -> dict[str, Any] | None:
    if body.send_brief is False:
        return None
    if body.writer_brief:
        return body.writer_brief
    return prompts.brief_from_profile(canon.profile)


async def _generate(
    ctx: AppContext, alias: str, messages: list[dict[str, str]], *, kind: str, meta: dict[str, Any],
    dropped: Dropped,
) -> tuple[Any, ChatResult]:
    """One generation with one repair attempt. Returns (parsed or None, usage)."""
    schema = _schema(kind)
    name = {"findings": "branch_findings", "ripple": "branch_ripple"}.get(kind, "branch_assistant_result")
    max_out = ctx.settings.cbg_ai_max_output_tokens
    first = await ctx.llm.chat(alias, messages, schema_name=name, schema=schema, max_tokens=max_out,
                               meta={**meta, "schema": kind})
    parsed = parse_json(first.content)
    used = ChatResult("", first.input_tokens, first.output_tokens)
    if parsed is None:
        if first.truncated:
            retry = [*messages, {"role": "user", "content": SHORTER}]
        else:
            retry = [*messages, {"role": "assistant", "content": first.content[:8000]}, {"role": "user", "content": REPAIR}]
        second = await ctx.llm.chat(alias, retry, schema_name=name, schema=schema, max_tokens=max_out,
                                    meta={**meta, "schema": kind, "repair": True, "shorter": first.truncated})
        parsed = parse_json(second.content)
        used = ChatResult("", used.input_tokens + second.input_tokens, used.output_tokens + second.output_tokens)
        if parsed is None:
            dropped.schema += 1
    return parsed, used


def _schema(kind: str) -> dict[str, Any]:
    if kind == "command":
        return contract.command_wire_schema()
    if kind == "ripple":
        return contract.ripple_schema()
    return contract.wire_schema() if kind == "wire" else contract.findings_schema()


async def _index_lag(session: AsyncSession, p: Project, model_id: str) -> int:
    st = await indexer.status(session, p, model_id)
    return max(0, st.head_revision - st.indexed_revision)


def _log(event: str, **fields: Any) -> None:
    log.info(event, extra={"cbg": fields})


# ------------------------------------------------------------------- assist --


async def assist(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: AssistIn, request_id: str) -> dict[str, Any]:
    spec = prompts.ROUTES.get((body.feature, body.intent))
    if spec is None:
        raise unsupported("This feature and intent are not supported by Kanu.")
    if body.intent == "prose_edit" and body.passage is None:
        raise unsupported("An edit needs the passage it is about. Attach a scene or a selection and ask again.")
    if body.intent == "ripple" and body.draft is None:
        raise unsupported("Fit & Ripple needs the draft. Open it in the Brainstorm Lab and run it again.")
    p = await _project(session, user_id, body.project_id)
    leased = await fairuse.admit(ctx, user_id, generation=True)
    started = time.monotonic()
    feature = f"assist:{spec.name}"
    dropped = Dropped()
    try:
        canon = await load_canon(ctx, session, p)
        try:
            result, found, used = await assist_core(ctx, session, spec, canon, body, _brief(body, canon), dropped)
        except UpstreamUnavailable:
            await fairuse.record_usage(ctx, user_id, feature, errors=1)
            raise unavailable() from None
        lag = await _index_lag(session, p, ctx.embedder.model_id)
        await session.rollback()  # read-only: never write to the vault
    finally:
        if leased:
            await fairuse.release(ctx, user_id)
    await fairuse.record_usage(ctx, user_id, feature, input_tokens=used.input_tokens,
                               output_tokens=used.output_tokens, dropped=dropped.total())
    _log("ai assist", user_id=str(user_id), feature=feature, model=spec.alias, input_tokens=used.input_tokens,
         output_tokens=used.output_tokens, dropped=dropped.as_dict(), latency_ms=int(1000 * (time.monotonic() - started)))
    return {
        "result": result, "sources": found.sources(ordered=spec is prompts.ARCHITECT), "dropped": dropped.as_dict(),
        "request_id": request_id, "model": spec.alias, "revision": canon.revision, "index_lag": lag,
    }


async def assist_core(
    ctx: AppContext, session: AsyncSession, spec: prompts.Specialist, canon: Canon, body: AssistIn,
    brief: dict[str, Any] | None, dropped: Dropped, *, background: bool = False,
) -> tuple[dict[str, Any], Retrieval, ChatResult]:
    """Retrieve → prompt → generate (one repair) → guard. Shared by live requests and background jobs.
    A background job (``background``) never returns commands or prose edits. Raises UpstreamUnavailable."""
    a = body.anchor
    anchor_records = [(a.entity_type, a.entity_id)] if a.entity_type and a.entity_id else []
    if a.plot_node_id:
        anchor_records.append(("plot_node", a.plot_node_id))
    scene_ids = list(a.scene_ids)
    if spec is prompts.ARCHITECT and a.plot_node_id:
        scene_ids += [s for s, r in ((s, canon.record("manuscript_scene", s)) for s in canon.scenes)
                      if r and r.data.get("plot_node_id") == a.plot_node_id and s not in scene_ids]
    names = [r.name for et, eid in anchor_records if (r := canon.record(et, eid))]
    if body.intent == "ripple":
        return await _ripple_core(ctx, session, spec, canon, body, brief, dropped, scene_ids)
    if body.intent == "ask" and body.writer_input:
        # Phase 13 Stage 1b: a question is searched by its own words, the record in focus and the writer's last
        # messages (a follow-up, "and her brother?", still finds its passages); the task wording would only blur it
        said = [t.text[:300] for t in (getattr(body, "thread_turns", None) or []) if t.role == "writer"]
        earlier = [t for t in said if t.strip() != body.writer_input.strip()][-2:]
        query = " ".join(x for x in [*names, *earlier, body.writer_input] if x)
    else:
        query = " ".join(x for x in [prompts.TASKS[body.intent], *names, body.writer_input or ""] if x)
    found = await retrieve(
        ctx, session, canon, ctx.embedder, query, k=spec.k, budget_tokens=spec.budget_tokens,
        anchor_records=anchor_records, anchor_scenes=scene_ids, full_anchor_scenes=spec.full_anchor_scenes,
    )
    messages = prompts.assist_messages(spec, canon, found, body, brief)
    _cap_input(ctx, messages)
    rejected = canon.rejected | set(body.recent_rejections)
    # Phase 13 Stage 3: Ask, prose edits and Story Sync answer with the command wire schema
    kind = "command" if body.intent in contract.COMMAND_INTENTS else "wire"
    parsed, used = await _generate(ctx, spec.alias, messages, kind=kind,
                                   meta={"specialist": spec.name, "feature": body.feature, "intent": body.intent},
                                   dropped=dropped)
    evidence = None
    if body.intent == "sync" and parsed is not None:
        evidence = {}
        for sid in scene_ids:
            if (text := await canon.prose(session, sid)) is not None:
                evidence[sid] = text
    result = guard_wire(parsed, canon, rejected, dropped, evidence=evidence) if parsed is not None else empty_wire()
    if kind == "command":
        raw = parsed if isinstance(parsed, dict) else {}
        commands = raw.get("commands") if isinstance(raw.get("commands"), list) else []
        edits = raw.get("prose_edits") if isinstance(raw.get("prose_edits"), list) else []
        # Commands run only from an explicit Ask, never from a background job or another feature
        if body.feature == "ask" and body.intent == "ask" and not background:
            result["commands"] = guard_commands(commands, canon, dropped)
        else:
            result["commands"] = []
            dropped.schema += len(commands)
        # Prose comes back only as an edit of the attached passage; every other intent keeps the refusal guard
        if body.intent == "prose_edit" and not background:
            result["prose_edits"] = guard_prose_edits(edits, getattr(body, "passage", None), dropped)
        else:
            result["prose_edits"] = []
            dropped.prose += len(edits)
    return result, found, used


async def consult_core(
    ctx: AppContext, session: AsyncSession, canon: Canon, lenses: list[str], subjects: list[tuple[str, str]],
    brief: dict[str, Any] | None, writer_input: str | None, dropped: Dropped,
    agent_names: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Continuity Showrunner over every book: (findings, sources, input tokens, output tokens).
    Shared by live requests and background jobs. Raises UpstreamUnavailable."""
    spec = prompts.SHOWRUNNER
    names = [r.name for et, eid in subjects if (r := canon.record(et, eid))]
    taken: set[str] = set()
    findings: list[dict[str, Any]] = []
    sources: dict[tuple[Any, ...], dict[str, Any]] = {}
    tokens_in = tokens_out = 0

    async def prose_of(scene_id: str) -> str | None:
        return await canon.prose(session, scene_id)

    # Retrieval and the guard use the session, so they stay one at a time; the upstream calls run at once
    # (a five-lens review took 214 s one after another, past nginx's 200 s).
    prepared: list[tuple[str, list[dict[str, str]]]] = []
    for lens in lenses:
        query = " ".join([prompts.LENS_LOOKS_FOR[lens], *names, writer_input or ""])
        found = await retrieve(
            ctx, session, canon, ctx.embedder, query, k=spec.k, budget_tokens=spec.budget_tokens,
            anchor_records=subjects,
        )
        for src in found.sources(ordered=True):
            sources.setdefault((src["kind"], src.get("scene_id"), src.get("char_start"), src.get("ref")), src)
        messages = prompts.consult_messages(canon, found, lens, brief, writer_input, agent_names)
        _cap_input(ctx, messages)
        prepared.append((lens, messages))
    gate = asyncio.Semaphore(max(1, ctx.settings.cbg_consult_parallel))

    async def generate(lens: str, messages: list[dict[str, str]]) -> tuple[Any, ChatResult]:
        async with gate:
            return await _generate(ctx, spec.alias, messages, kind="findings",
                                   meta={"specialist": spec.name, "lens": lens}, dropped=dropped)

    results = await asyncio.gather(*(generate(lens, m) for lens, m in prepared))
    for (lens, _), (parsed, used) in zip(prepared, results, strict=True):
        tokens_in += used.input_tokens
        tokens_out += used.output_tokens
        if parsed is not None:
            findings += await guard_findings(parsed, canon, lens, prose_of, dropped, taken=taken)
    return findings, list(sources.values()), tokens_in, tokens_out


async def _ripple_core(
    ctx: AppContext, session: AsyncSession, spec: prompts.Specialist, canon: Canon, body: AssistIn,
    brief: dict[str, Any] | None, dropped: Dropped, scene_ids: list[str],
) -> tuple[dict[str, Any], Retrieval, ChatResult]:
    """Phase 13 Stage 4: Fit & Ripple, one call. Retrieval is searched by the draft's own words and reads the
    anchored scenes (the target's current version and the scenes after it) in full; the answer is guarded against
    the draft and the head prose. The draft is material for this request only: never stored, logged or indexed."""
    draft = body.draft
    if draft is None:  # assist() refuses this first
        raise unsupported("Fit & Ripple needs the draft.")
    query = " ".join([draft.title, draft.text[:1500]])
    found = await retrieve(
        ctx, session, canon, ctx.embedder, query, k=spec.k, budget_tokens=spec.budget_tokens,
        anchor_records=[], anchor_scenes=scene_ids, full_anchor_scenes=spec.full_anchor_scenes,
    )
    messages = prompts.ripple_messages(canon, found, body, brief)
    _cap_input(ctx, messages)
    parsed, used = await _generate(ctx, spec.alias, messages, kind="ripple",
                                   meta={"specialist": spec.name, "feature": body.feature, "intent": body.intent},
                                   dropped=dropped)

    async def prose_of(scene_id: str) -> str | None:
        return await canon.prose(session, scene_id)

    shown = draft.text[: prompts.DRAFT_CHARS]
    result = await guard_ripple(parsed, canon, shown, prose_of, dropped) if parsed is not None \
        else {"message": None, "fit": [], "ripple": []}
    return result, found, used


def _cap_input(ctx: AppContext, messages: list[dict[str, str]]) -> None:
    """Retrieval budgets keep prompts far below the cap; refuse rather than truncate if not."""
    if sum(estimate_tokens(m["content"]) for m in messages) > ctx.settings.cbg_ai_max_input_tokens:
        raise ApiError(413, "request_too_large", "That request is too large for Kanu. Try a smaller selection.")


# ------------------------------------------------------------- tool chat --

# At most this many tool calls are forwarded from one round
MAX_TOOL_CALLS = 8
OLD_TOOLS = "Only Branch’s own tools are accepted here. Update Branch and try again."
# Phase 14 Stage 1: the canvas takes only its own tools; write_canvas exists nowhere else
CANVAS_ONLY = "In a canvas Kanu can read the story and write in the canvas, nothing else. Update Branch and try again."
NOT_A_CANVAS = "Writing in a canvas works only in the Brainstorm Lab’s canvas."
# A tool call's arguments over this many characters are dropped (a canvas turn may write about 6,000 words)
MAX_ARGUMENTS = 20_000
MAX_CANVAS_ARGUMENTS = 60_000


# Phase 14 Stage 1A: the Lead works only in the Brainstorm Desk and canvases, and is never offered a canon tool. The
# agents' names come from Branch's contract: the platform names no agent itself.


def _lead_only() -> str:
    return f"{contract.agent_name('lead')} works in the Brainstorm Desk and its canvases. Update Branch and try again."


def _lead_no_canon() -> str:
    return (f"{contract.agent_name('lead')} has no canon tools: canon changes are made with "
            f"{contract.agent_name('kanu')}. Update Branch and try again.")


def _desk_is_leads() -> str:
    return f"The Brainstorm Desk’s chat is {contract.agent_name('lead')}’s. Update Branch and try again."


def _chat_tools(body: ChatIn) -> list[str]:
    """The offered tools: each exactly one of Branch's pinned chat tools, once; the prose edit only with a passage.
    Phase 14 Stage 1: in canvas mode, each exactly one of the pinned canvas tools (the reads and write_canvas), and the
    canvas is required; write_canvas in any other mode is refused.
    Phase 14 Stage 1A: plus recall_memory and the agent's side tools, as pinned. The Lead answers only in the
    Desk (mode "desk": the reads, recall and write_canvas) or a canvas, and any canon tool offered to it is refused;
    the Desk is never Kanu's."""
    lead = body.agent == "lead"
    canvas = body.mode == "canvas"
    if lead and body.mode not in ("desk", "canvas"):
        raise unsupported(_lead_only())
    if not lead and body.mode == "desk":
        raise unsupported(_desk_is_leads())
    if canvas and body.canvas is None:
        raise unsupported("A canvas chat needs the canvas. Open it in the Brainstorm Lab and ask again.")
    if not canvas and body.canvas is not None:
        raise unsupported(NOT_A_CANVAS)
    if (canvas or lead) and body.passage is not None:
        raise unsupported(CANVAS_ONLY if canvas else _lead_no_canon())
    pinned = contract.offered_tool_hashes(body.agent, body.mode)
    names: list[str] = []
    for t in body.tools:
        d = t.model_dump()
        name = d["function"]["name"]
        if name == contract.canvas_tool() and name not in pinned:
            raise unsupported(NOT_A_CANVAS)
        if name not in pinned or contract.canonical_hash(d) != pinned[name] or name in names:
            raise unsupported(_lead_no_canon() if lead else CANVAS_ONLY if canvas else OLD_TOOLS)
        names.append(name)
    if contract.chat_prose_tool() in names and body.passage is None:
        raise unsupported("An edit needs the passage it is about. Attach a scene or a selection and ask again.")
    return names


def _chat_messages(body: ChatIn) -> tuple[list[dict[str, Any]], int]:
    """The conversation in the OpenAI shape, checked: it starts with the writer, every tool call is answered once by
    a tool result before anything else, tool calls name only Branch's tools, and it ends with the writer's message or
    tool results. Returns (messages, rounds of tool calls since the writer's last message)."""
    # Phase 14 Stage 1A: side calls are never replayed (Branch keeps their effect in the digest and the dossier)
    side = contract.all_side_names()
    known = {n: t for n, t in contract.offered_tools(body.agent, body.mode).items() if n not in side}
    raw = body.messages
    if raw[0].role != "user":
        raise unsupported("A chat starts with the writer’s message.")
    if raw[-1].role not in ("user", "tool"):
        raise unsupported("A chat ends with the writer’s message or tool results.")
    out: list[dict[str, Any]] = []
    waiting: set[str] = set()
    rounds = 0
    for m in raw:
        if m.role != "tool" and waiting:
            raise unsupported("Every tool call needs its result before the chat goes on.")
        if m.role == "user":
            if not (m.content or "").strip() or m.tool_calls or m.tool_call_id:
                raise unsupported("A writer’s message needs words, and only words.")
            out.append({"role": "user", "content": m.content})
            rounds = 0
        elif m.role == "assistant":
            if m.tool_call_id:
                raise unsupported("Only tool results answer a tool call.")
            if m.tool_calls:
                ids = [c.id for c in m.tool_calls]
                if len(set(ids)) != len(ids) or any(c.function.name not in known for c in m.tool_calls):
                    raise unsupported(OLD_TOOLS)
                waiting = set(ids)
                rounds += 1
                out.append({"role": "assistant", "content": m.content or None, "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for c in m.tool_calls]})
            elif (m.content or "").strip():
                out.append({"role": "assistant", "content": m.content})
            else:
                raise unsupported("An answer in the chat needs words or tool calls.")
        else:
            if m.tool_call_id not in waiting or m.tool_calls:
                raise unsupported("A tool result must answer a tool call just made.")
            waiting.discard(m.tool_call_id)
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content or ""})
    if waiting:
        raise unsupported("Every tool call needs its result before the chat goes on.")
    return out, rounds


def _chat_size(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(str(m.get("content") or "") + json.dumps(m.get("tool_calls") or [])) for m in messages)


def _input_cap(ctx: AppContext, canvas: bool) -> int:
    """The largest prompt: in a canvas (or a Desk turn that may draft), small enough that it and the 8,192-token answer
    fit the model's window."""
    cap = ctx.settings.cbg_ai_max_input_tokens
    return cap - ctx.settings.cbg_ai_canvas_max_output_tokens if canvas else cap


def _cap_chat(ctx: AppContext, messages: list[dict[str, Any]], canvas: bool = False) -> None:
    if _chat_size(messages) > _input_cap(ctx, canvas):
        if canvas:
            raise ApiError(413, "request_too_large", "This canvas and its chat are too long for Kanu. Split the canvas, or start a new canvas from it.")
        raise ApiError(413, "request_too_large", "This chat has grown too long for Kanu. Start a new chat.")


async def chat(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: ChatIn, request_id: str) -> dict[str, Any]:
    """One round of the tool-calling chat (Ask). Stateless: Branch sends the conversation with its tool calls and
    results, and runs the tools itself. Only Branch's pinned tools are forwarded, the prose edit only with a passage,
    and after ``max_tool_steps`` rounds the model must answer in words. A writer's message costs one bucket token; a
    continuation round (tool results going back) costs ``cbg_ai_chat_step_cost`` and is not a daily generation.
    Phase 14 Stage 1: ``mode`` "canvas" is the Co-Writing Canvas: the canvas tools only, the canvas system
    prompt, up to ``cbg_ai_canvas_max_output_tokens`` of output at the same rates. The canvas text is material for
    this round only: it is never stored, logged or indexed (the log keeps counts).
    Phase 14 Stage 1A: ``agent`` "lead" is the Lead, in the Desk (mode "desk") or a canvas, never with a canon
    tool, priced as Ask ("chat:lead", "chat:lead:step"). The agent's ``memory`` and the ``desk`` digest are material
    for this round only, carved from the retrieval budget. Side calls are checked and returned on ``side``, never as
    tool calls: a response with only side calls ends the turn, so it costs no continuation round."""
    names = _chat_tools(body)
    client_messages, rounds = _chat_messages(body)
    lead = body.agent == "lead"
    canvas = body.mode == "canvas"
    desk = body.mode == "desk"
    # A turn that may write a draft gets the canvas's output ceiling (the Lead's Desk offers write_canvas too, and in
    # Stage 1B the notebook tools that write a page)
    drafting = canvas or (desk and (contract.canvas_tool() in names or not contract.page_draft_tools().isdisjoint(names)))
    side_names = contract.all_side_names()
    has_side = any(n in side_names for n in names)
    p = await _project(session, user_id, body.project_id) if body.project_id else None
    if p is None and body.context is None:
        raise unsupported("A chat needs a project in the cloud, or Branch’s context for one that isn’t.")
    step = body.messages[-1].role == "tool"
    # Phase 14 Stage 1: a canvas turn is priced as Ask's (1, then 0.25 a continuation round) and logged on its own;
    # Stage 1A: so is a Lead turn, in the Desk or a canvas
    feature = ("chat:lead" if lead else "chat:canvas" if canvas else "chat") + (":step" if step else "")
    spec = prompts.CO_WRITER if canvas else prompts.SANDBOX_LEAD if desk else prompts.CONVERSATION
    leased = await fairuse.admit(ctx, user_id, generation=True, cost=ctx.settings.cbg_ai_chat_step_cost if step else 1.0)
    started = time.monotonic()
    dropped = Dropped()
    canon: Canon | None = None
    found: Retrieval | None = None
    lag = 0
    room = prompts.room_tokens(body)
    try:
        if p is not None:
            canon = await load_canon(ctx, session, p)
            a = body.anchor
            anchor_records = [(a.entity_type, a.entity_id)] if a.entity_type and a.entity_id else []
            said = [m["content"] for m in client_messages if m["role"] == "user"][-3:]
            names_of = [r.name for et, eid in anchor_records if (r := canon.record(et, eid))]
            # Stage 1A: the agent's memory and the desk digest come out of the retrieval budget
            budget = max(1000, spec.budget_tokens - room)
            if canvas:
                # What the writer is writing about: the Brief, the attached passage, then their words
                c = body.canvas
                names_of = [x for x in [c.title, c.brief, c.selection.text if c.selection else ""] if x]
                # The canon fits beside the canvas: retrieval gets what the canvas and chat leave, at most its budget
                used = _chat_size(client_messages) + estimate_tokens(c.text) + estimate_tokens(c.brief) + room + 3000
                budget = max(1000, min(spec.budget_tokens, _input_cap(ctx, True) - used))
            query = " ".join(x[:600] for x in [*names_of, *said] if x)
            found = await retrieve(ctx, session, canon, ctx.embedder, query, k=spec.k, budget_tokens=budget,
                                   anchor_records=anchor_records, anchor_scenes=list(a.scene_ids),
                                   full_anchor_scenes=spec.full_anchor_scenes)
            brief = _brief(body, canon)
        else:
            brief = None if body.send_brief is False else body.writer_brief
        if canvas:
            system = prompts.canvas_system(canon, found, body, brief, side=has_side)
        elif desk:
            system = prompts.desk_system(canon, found, body, brief, side=has_side)
        else:
            system = prompts.chat_system(canon, found, body, brief, side=has_side)
        messages = [{"role": "system", "content": system}, *client_messages]
        _cap_chat(ctx, messages, drafting)
        offered = contract.offered_tools(body.agent, body.mode)
        # Checked against the pins as Branch sent them; the model reads them with the names the writer chose
        tools = [contract.tool_in_names(offered[n], prompts.names_of(body)) for n in names]
        final = rounds >= contract.max_tool_steps() or body.tool_choice == "none" or not tools
        try:
            res = await ctx.llm.chat_tools(spec.alias, messages, tools, tool_choice="none" if final else "auto",
                                           max_tokens=ctx.settings.cbg_ai_canvas_max_output_tokens if drafting
                                           else ctx.settings.cbg_ai_max_output_tokens,
                                           meta={"specialist": "canvas" if canvas else "desk" if desk else "chat",
                                                 "agent": body.agent, "drafting": drafting, "round": rounds})
        except UpstreamUnavailable:
            await fairuse.record_usage(ctx, user_id, feature, errors=1)
            raise unavailable() from None
        raw_calls = [] if final else res.tool_calls
        # Stage 1A: side calls this turn didn't offer are dropped like any other; the rest are checked and split out
        offered_side = [c for c in raw_calls if c["function"]["name"] not in side_names or c["function"]["name"] in names]
        dropped.schema += len(raw_calls) - len(offered_side)
        side, rest = split_side(offered_side, body.agent)
        calls: list[dict[str, Any]] = []
        for c in rest:
            name = c["function"]["name"]
            limit = MAX_CANVAS_ARGUMENTS if drafting else MAX_ARGUMENTS
            if name not in names or len(calls) >= MAX_TOOL_CALLS or len(c["function"]["arguments"]) > limit:
                dropped.schema += 1  # a tool this turn doesn't offer (a delete, an edit with nothing attached)
                continue
            calls.append({"id": c["id"] if c["id"] and len(c["id"]) <= 200 else f"call_{uuid.uuid4().hex[:16]}",
                          "type": "function", "function": {"name": name, "arguments": c["function"]["arguments"]}})
        if final:
            dropped.schema += len(res.tool_calls)
        if p is not None:
            lag = await _index_lag(session, p, ctx.embedder.model_id)
        await session.rollback()  # read-only: never write to the vault
    finally:
        if leased:
            await fairuse.release(ctx, user_id)
    await fairuse.record_usage(ctx, user_id, feature, input_tokens=res.input_tokens, output_tokens=res.output_tokens,
                               dropped=dropped.total() + side["dropped"])
    # Counts only: never the memory, the digest, the canvas or anything posted on the side
    _log("ai chat", user_id=str(user_id), feature=feature, model=spec.alias, rounds=rounds, tool_calls=len(calls),
         side=side_count(side), side_dropped=side["dropped"], memory_lines=len(body.memory.dossier) if body.memory else 0,
         desk_notes=len(body.desk.notes) if body.desk else 0,
         input_tokens=res.input_tokens, output_tokens=res.output_tokens, dropped=dropped.as_dict(),
         latency_ms=int(1000 * (time.monotonic() - started)))
    return {
        "message": res.content, "tool_calls": calls, "sources": found.sources() if found is not None else [],
        "dropped": dropped.as_dict(), "request_id": request_id, "model": spec.alias,
        "revision": canon.revision if canon is not None else None, "index_lag": lag, "rounds": rounds,
        "side": side if side_count(side) or side["dropped"] else None,
    }


# ------------------------------------------------------------------ consult --


async def consult(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: ConsultIn, request_id: str) -> dict[str, Any]:
    p = await _project(session, user_id, body.project_id)
    leased = await fairuse.admit(ctx, user_id, generation=True, consult=True)
    spec = prompts.SHOWRUNNER
    feature = f"consult:{spec.name}"
    lenses = list(contract.LENSES) if body.lens == "all" else [body.lens]
    dropped = Dropped()
    started = time.monotonic()
    try:
        canon = await load_canon(ctx, session, p)
        subjects = [(s.entity_type, s.entity_id) for s in body.subjects if canon.in_scope(s.entity_type, s.entity_id)]
        try:
            findings, sources, tokens_in, tokens_out = await consult_core(
                ctx, session, canon, lenses, subjects, _brief(body, canon), body.writer_input, dropped,
                prompts.names_of(body))
        except UpstreamUnavailable:
            await fairuse.record_usage(ctx, user_id, feature, errors=1)
            raise unavailable() from None
        lag = await _index_lag(session, p, ctx.embedder.model_id)
        await session.rollback()
    finally:
        if leased:
            await fairuse.release(ctx, user_id)
    await fairuse.record_usage(ctx, user_id, feature, input_tokens=tokens_in, output_tokens=tokens_out,
                               dropped=dropped.total())
    _log("ai consult", user_id=str(user_id), feature=feature, model=spec.alias, lenses=len(lenses),
         findings=len(findings), input_tokens=tokens_in, output_tokens=tokens_out, dropped=dropped.as_dict(),
         latency_ms=int(1000 * (time.monotonic() - started)))
    return {
        "findings": findings, "sources": sources, "dropped": dropped.as_dict(),
        "request_id": request_id, "model": spec.alias, "revision": canon.revision, "index_lag": lag,
    }


# ----------------------------------------------------------------- retrieve --


async def retrieve_sources(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: RetrieveIn) -> dict[str, Any]:
    p = await _project(session, user_id, body.project_id)
    await fairuse.admit(ctx, user_id, generation=False)
    canon = await load_canon(ctx, session, p)
    found = await retrieve(ctx, session, canon, ctx.embedder, body.query, k=body.k, budget_tokens=12_000,
                           kinds=tuple("passage" if k == "passage" else "record" for k in body.kinds))
    lag = await _index_lag(session, p, ctx.embedder.model_id)
    await session.rollback()
    await fairuse.record_usage(ctx, user_id, "retrieve")
    srcs = found.sources()
    srcs.sort(key=lambda s: -(s.get("score") or 0))
    return {"sources": srcs, "revision": canon.revision, "index_lag": lag}


async def index_status(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID) -> dict[str, Any]:
    p = await sync.get_project(session, user_id, project_id)
    st = await indexer.status(session, p, ctx.embedder.model_id)
    await session.rollback()
    return {"indexed_revision": st.indexed_revision, "head_revision": st.head_revision, "state": st.state,
            "sources": st.sources, "chunks": st.chunks}


# --------------------------------------------------------- OpenAI-compatible --


def _validate_openai(ctx: AppContext, body: Any) -> tuple[str, str, list[dict[str, str]], int, dict[str, str]]:
    if not isinstance(body, dict):
        raise unsupported("The request must be a JSON object.")
    alias = body.get("model")
    if alias not in ctx.settings.llm_models:
        raise unsupported("Unknown model. Use cbg-standard, cbg-fast or cbg-review.")
    rf = body.get("response_format")
    js = rf.get("json_schema") if isinstance(rf, dict) and rf.get("type") == "json_schema" else None
    schema = js.get("schema") if isinstance(js, dict) else None
    kind = contract.schema_kind(schema) if schema is not None else None
    if kind is None:
        raise unsupported("Only Branch's structured-output contract schemas are accepted on this endpoint.")
    raw = body.get("messages")
    if not isinstance(raw, list) or not raw or len(raw) > 64:
        raise unsupported("messages must be a non-empty list.")
    messages: list[dict[str, str]] = []
    for m in raw:
        if not (isinstance(m, dict) and m.get("role") in ("system", "user", "assistant") and isinstance(m.get("content"), str)):
            raise unsupported("Only text messages with system, user or assistant roles are accepted.")
        messages.append({"role": m["role"], "content": m["content"]})
    mt = body.get("max_tokens") or body.get("max_completion_tokens") or ctx.settings.cbg_ai_max_output_tokens
    max_tokens = min(int(mt) if isinstance(mt, int) and mt > 0 else ctx.settings.cbg_ai_max_output_tokens,
                     ctx.settings.cbg_ai_max_output_tokens)
    # Phase 16 Stage B: Branch's extension of the OpenAI body, the names the writer chose for the agents
    names = body.get("names")
    if names is not None:
        try:
            names = AgentNamesIn.model_validate(names).model_dump(exclude_none=True)
        except ValidationError:
            raise unsupported("Unknown names for the Assistant. Update Branch and try again.") from None
    return alias, kind, messages, max_tokens, names or {}


async def openai_chat(ctx: AppContext, user_id: uuid.UUID, body: Any) -> tuple[dict[str, Any], Dropped, str]:
    """Contract-bound drop-in (D3-6). Returns (completion, dropped, content)."""
    alias, kind, client_messages, max_tokens, names = _validate_openai(ctx, body)
    messages = [{"role": "system", "content": prompts.gateway_preamble(kind, names)}, *client_messages]
    _cap_input(ctx, messages)
    leased = await fairuse.admit(ctx, user_id, generation=True)
    feature = f"openai:{kind}"
    dropped = Dropped()
    started = time.monotonic()
    try:
        schema = _schema(kind)
        try:
            res = await ctx.llm.chat(alias, messages, schema_name="branch_contract", schema=schema,
                                     max_tokens=max_tokens, meta={"specialist": "openai", "schema": kind})
        except UpstreamUnavailable:
            await fairuse.record_usage(ctx, user_id, feature, errors=1)
            raise unavailable() from None
        parsed = parse_json(res.content)
        if parsed is None:
            dropped.schema += 1
        if kind == "wire":
            clean: Any = guard_wire(parsed, None, set(), dropped) if parsed is not None else empty_wire()
        elif kind == "command":
            # Phase 13 Stage 3: no project context and no attached range here, so no prose edits ever come back;
            # commands keep their shape (Branch's own validator checks ids against the writer's data)
            clean = guard_wire(parsed, None, set(), dropped) if parsed is not None else empty_wire()
            raw = parsed if isinstance(parsed, dict) else {}
            clean["commands"] = guard_commands(raw.get("commands"), None, dropped)
            edits = raw.get("prose_edits")
            clean["prose_edits"] = []
            dropped.prose += len(edits) if isinstance(edits, list) else 0
        elif kind == "ripple":
            # Phase 13 Stage 4: Fit & Ripple from Branch's own prompt (a project outside the cloud); Branch checks
            # every quote against its draft and scenes
            clean = guard_ripple_structural(parsed, dropped) if parsed is not None \
                else {"message": None, "fit": [], "ripple": []}
        else:
            clean = guard_findings_structural(parsed, dropped) if parsed is not None else {"findings": []}
    finally:
        if leased:
            await fairuse.release(ctx, user_id)
    await fairuse.record_usage(ctx, user_id, feature, input_tokens=res.input_tokens, output_tokens=res.output_tokens,
                               dropped=dropped.total())
    _log("ai openai", user_id=str(user_id), feature=feature, model=alias, input_tokens=res.input_tokens,
         output_tokens=res.output_tokens, dropped=dropped.as_dict(), latency_ms=int(1000 * (time.monotonic() - started)))
    content = json.dumps(clean, ensure_ascii=False)
    completion = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(ctx.clock.now().timestamp()),
        "model": alias,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }
    return completion, dropped, content


def sse_chunks(completion: dict[str, Any], content: str, *, size: int = 256) -> list[str]:
    """The guarded completion as OpenAI ``chat.completion.chunk`` SSE events (buffered after the guard)."""
    base = {"id": completion["id"], "object": "chat.completion.chunk", "created": completion["created"],
            "model": completion["model"]}

    def ev(delta: dict[str, Any], finish: str | None = None) -> str:
        payload = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    out = [ev({"role": "assistant", "content": ""})]
    out += [ev({"content": content[i : i + size]}) for i in range(0, len(content), size)]
    out += [ev({}, "stop"), "data: [DONE]\n\n"]
    return out
