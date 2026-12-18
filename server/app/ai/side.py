"""Phase 14 Stage 1A: the side channel of /ai/chat (Branch spec 4.10), word for word Branch's ``sideCheck.ts``.

Side tools (post_desk_note, mark_turn and, for the Lead only, note_thought and ask_boss) ride in the same
model response as the reply. Each call is checked against the pinned caps (schema, lengths, the prose check), taken
out of the tool calls and returned on the side; over the caps (4 a response, 2 questions) or invalid, it is dropped
and counted, never retried. A response whose only calls are side calls ends the turn: Branch sends no continuation
round, so it costs nothing more. Side texts are material for Branch to store on the writer's device: the platform
never stores or logs them (the log keeps counts).

Parity with Branch is checked against vectors generated from Branch's TypeScript (``branch-side.json``).
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.ai import contract

# JavaScript's String.prototype.trim() whitespace (ECMAScript WhiteSpace + LineTerminator)
_JS_SPACE = " \t\n\r\x0b\x0c\xa0                　﻿"

_META = re.compile(
    r"\b(?:you|your|yours|chapter|scene|scenes|timeline|event|events|canon|manuscript|draft|story sync|record|location"
    r"|locations|world|title|label|renamed?|outline|beat|beats|boss|kanu|idea|ideas)\b",
    re.IGNORECASE | re.ASCII,
)
_SPEECH = re.compile(
    r"[”\"]\s*,?\s*(?:he|she|they|I|[A-Z][a-z]+)\s+(?:said|asked|whispered|shouted|muttered|called|replied|cried|snapped"
    r"|breathed|murmured)\b|\b(?:said|asked|whispered|shouted|muttered|replied)\s*,?\s*[“\"]",
    re.ASCII,
)
_NARRATIVE = re.compile(r"\b(?:he|she|they|I)\s+\w+ed\b", re.IGNORECASE | re.ASCII)

_BAD = object()  # an invalid value (``null`` in Branch); ``None`` is an absent one (``undefined``)


def js_len(text: str) -> int:
    """A JavaScript string's length (UTF-16 code units), which Branch's caps count."""
    return len(text.encode("utf-16-le")) // 2


def side_looks_like_prose(text: str) -> bool:
    """Manuscript prose riding in a side note: dialogue, or narration with no talk about the story (Branch
    ``sideLooksLikeProse``, the platform's looks_like_prose tuned for short side texts)."""
    t = text.strip(_JS_SPACE)
    if js_len(t) < 200 or "?" in t:
        return False
    if len(_SPEECH.findall(t)) >= 2:
        return True
    return len(_NARRATIVE.findall(t)) >= 4 and len(_META.findall(t)) < 2


def _s(v: Any, cap: int) -> Any:
    if not isinstance(v, str):
        return _BAD
    t = v.strip(_JS_SPACE)
    return t if t and js_len(t) <= cap else _BAD


def _opt(v: Any, cap: int) -> Any:
    return None if v is None or v == "" else _s(v, cap)


def _str_list(v: Any, items: int, item: int) -> Any:
    if v is None:
        return None
    if not isinstance(v, list) or len(v) > items:
        return _BAD
    out = [_s(x, item) for x in v]
    return _BAD if any(x is _BAD for x in out) else out


def _links(v: Any, cap: int) -> Any:
    if v is None:
        return None
    if not isinstance(v, list) or len(v) > cap:
        return _BAD
    out = []
    for r in v:
        if not isinstance(r, dict):
            return _BAD
        et, eid = _s(r.get("entity_type"), 40), _s(r.get("entity_id"), 200)
        if et is _BAD or eid is _BAD:
            return _BAD
        out.append({"entity_type": et, "entity_id": eid})
    return out


def _bad(*vs: Any) -> bool:
    return any(v is _BAD for v in vs)


def empty_side() -> dict[str, Any]:
    return {"desk_notes": [], "markers": [], "thoughts": [], "questions": [], "dropped": 0}


def _take(side: dict[str, Any], name: str, a: dict[str, Any]) -> bool:
    caps = contract.side_caps()
    if name == "post_desk_note":
        text, links, sup = _s(a.get("text"), caps["note_text"]), _links(a.get("links"), caps["links"]), _opt(a.get("supersedes_id"), 200)
        if text is _BAD or _bad(links, sup) or side_looks_like_prose(text):
            return False
        side["desk_notes"].append({"text": text, **({"links": links} if links else {}), **({"supersedes_id": sup} if sup else {})})
        return True
    if name == "mark_turn":
        if side["markers"]:
            return False
        gist = _s(a.get("gist"), caps["gist"])
        decisions = _str_list(a.get("decisions"), caps["list_items"], caps["list_item"])
        rejections = _str_list(a.get("rejections"), caps["list_items"], caps["list_item"])
        remember = _str_list(a.get("remember"), caps["remember_items"], caps["remember_item"])
        if gist is _BAD or _bad(decisions, rejections, remember):
            return False
        side["markers"].append({"gist": gist, **({"decisions": decisions} if decisions else {}),
                                **({"rejections": rejections} if rejections else {}), **({"remember": remember} if remember else {})})
        return True
    if name == "note_thought":
        text = _s(a.get("text"), caps["thought_text"])
        kind = a.get("kind") if a.get("kind") in ("observation", "risk", "ripple") else None
        links = _links(a.get("links"), caps["links"])
        if text is _BAD or kind is None or _bad(links) or side_looks_like_prose(text):
            return False
        side["thoughts"].append({"text": text, "kind": kind, **({"links": links} if links else {})})
        return True
    if name == "ask_boss":
        question = _s(a.get("question"), caps["question"])
        options = _str_list(a.get("options"), caps["options"], caps["option"])
        why = _opt(a.get("why"), caps["why"])
        if question is _BAD or _bad(options, why):
            return False
        side["questions"].append({"question": question, **({"options": options} if options else {}), **({"why": why} if why else {})})
        return True
    return False


def split_side(calls: list[dict[str, Any]], agent: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Split one response's calls (Branch ``splitSide``): the side calls this agent may make, checked, go on the side;
    the rest stay tool calls. Invalid, not this agent's, or over the per-response caps: dropped and counted."""
    caps = contract.side_caps()
    side_names = contract.all_side_names()
    allowed = set(contract.side_tools(agent))
    side = empty_side()
    rest: list[dict[str, Any]] = []
    taken = asks = 0
    for c in calls:
        name = c["function"]["name"]
        if name not in side_names:
            rest.append(c)
            continue
        try:
            a = json.loads(c["function"].get("arguments") or "{}")
        except (TypeError, ValueError):
            a = None
        if not isinstance(a, dict):
            side["dropped"] += 1
            continue
        if name not in allowed or taken >= caps["per_response"] or (name == "ask_boss" and asks >= caps["ask_boss_per_response"]):
            side["dropped"] += 1
            continue
        if not _take(side, name, a):
            side["dropped"] += 1
            continue
        taken += 1
        if name == "ask_boss":
            asks += 1
    return side, rest


def side_count(side: dict[str, Any]) -> int:
    return len(side["desk_notes"]) + len(side["markers"]) + len(side["thoughts"]) + len(side["questions"])
