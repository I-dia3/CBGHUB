"""Output guard (spec §5): server pre-validation of EVERY generation, both tiers.

1. schema & Branch LIMITS (closed objects; out-of-shape items dropped)
2. scope: every id, cite and subject exists in the project at head
3. verbatim quotes (Branch's rule: trimmed, ≥ 8 UTF-16 units, exact substring
   of the named scene's head prose); a Finding resting on a failed quote is dropped
4. certainty: model Findings are ``check`` or ``gap`` only (D3-12)
5. no ghostwriting: no proposal targets manuscript text; a prose-dump message is replaced
6. memory: Branch rejection fingerprints, intentional and dismissed marks
7. Phase 13 Stage 3: commands only on an explicit Ask (feature ask, intent ask), never in a background job;
   prose only in ``prose_edits`` of the ``prose_edit`` intent, inside the attached passage; sync evidence verbatim
8. Phase 13 Stage 4: Fit & Ripple items only with quotes verbatim in the draft or the scene they name (Branch
   ``verbatimIn``), records only from the project, changes only to allowlisted fields

Branch's own ``OutputValidator`` stays the final gate; this guard only makes
sure bad output never leaves the server.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

import branch_core

from app.ai import contract
from app.ai.canon import Canon

REFUSAL = (
    "I can help you plan, question and shape this, but the prose is yours to write. "
    "Want me to ask a few questions about the scene instead?"
)
PROSE_FIELDS = {"text", "prose", "content", "body", "manuscript", "draft", "scene_text", "words"}
EFFECTS = {"dies", "incapacitated", "leaves", "returns"}

ProseOf = Callable[[str], Awaitable[str | None]]


@dataclass
class Dropped:
    quotes: int = 0
    out_of_scope: int = 0
    rejected: int = 0
    prose: int = 0
    schema: int = 0

    def total(self) -> int:
        return self.quotes + self.out_of_scope + self.rejected + self.prose + self.schema

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    def header(self) -> str:
        return ",".join(f"{k}={v}" for k, v in asdict(self).items())


def empty_wire() -> dict[str, Any]:
    return {"message": None, "questions": [], "ideas": [], "proposals": []}


def parse_json(text: str) -> Any:
    """Like Branch's ``toResult``: the outermost ``{…}`` of the reply, else None."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except ValueError:
        return None


# Phase 13 Stage 3b: talk about the story (to the writer, about its records) is never ghostwritten prose
_META = re.compile(
    r"\b(?:you|your|yours|chapter|scene|scenes|timeline|event|events|canon|manuscript|draft|story sync|record|"
    r"location|locations|world|title|label|renamed?|outline|beat|beats)\b",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"[“\"]([^”\"]*)[”\"]")
_SPEECH = re.compile(
    r"[”\"]\s*,?\s*(?:he|she|they|I|[A-Z][a-z]+)\s+(?:said|asked|whispered|shouted|muttered|called|replied|cried|"
    r"snapped|breathed|murmured)\b|\b(?:said|asked|whispered|shouted|muttered|replied)\s*,?\s*[“\"]"
)


def looks_like_prose(message: str) -> bool:
    """Ghostwritten narrative: long, no question, no list structure, and real dialogue or several narrative
    paragraphs (spec §5.5 heuristic). Stage 3b: a quoted title ("Odd Things 1"), a brief beat ("the sedan idles
    outside") or a reply that talks to the writer about their story's records is conversation, never prose."""
    m = message.strip()
    if len(m) < 600 or "?" in m:
        return False
    if re.search(r"(?m)^\s*(?:[-*•]|\d+[.)])\s", m):
        return False
    outside = _QUOTED.sub(" ", m)
    if len(_META.findall(outside)) >= 3:
        return False
    # Dialogue: spoken lines (speech tags, or several quoted sentences), not quoted names or titles
    spoken = [q for q in _QUOTED.findall(m) if len(q.split()) >= 2 and re.search(r"[,.!…—–]\s*$", q)]
    dialogue = len(_SPEECH.findall(m)) >= 2 or len(spoken) >= 4
    paragraphs = [p for p in re.split(r"\n\s*\n", m) if p.strip()]
    narrative = len(re.findall(r"\b(?:he|she|they|I)\s+\w+ed\b", outside, re.IGNORECASE))
    return dialogue or (len(paragraphs) >= 3 and narrative >= 3)


# ------------------------------------------------------------------ scope ---


class Scope:
    """The project's ids at head (Branch ``scopeOf``), plus refs created in the same proposal."""

    def __init__(self, canon: Canon | None) -> None:
        self.canon = canon

    def has(self, entity_type: str, entity_id: Any) -> bool:
        if self.canon is None:
            return isinstance(entity_id, str) and bool(entity_id)  # no project context (OpenAI tier)
        return isinstance(entity_id, str) and self.canon.in_scope(entity_type, entity_id)

    def any(self, entity_id: Any) -> bool:
        if self.canon is None:
            return isinstance(entity_id, str) and bool(entity_id)
        return isinstance(entity_id, str) and self.canon.any_scope(entity_id)


def _cites(raw: Any, scope: Scope) -> list[dict[str, str]] | None:
    if not isinstance(raw, list):
        return None
    out = []
    for c in raw:
        if not (isinstance(c, dict) and isinstance(c.get("entity_type"), str) and scope.has(c["entity_type"], c.get("entity_id"))):
            return None
        out.append({"entity_type": c["entity_type"], "entity_id": c["entity_id"]})
    return out


# ------------------------------------------------------------- field values --

_Missing = object()


def _wire_value(f: dict[str, Any]) -> Any:
    """Branch ``toFields``: a non-empty ``values`` wins, else a string ``value``."""
    if isinstance(f.get("values"), list) and f["values"]:
        return f["values"]
    if isinstance(f.get("value"), str):
        return f["value"]
    return _Missing


def _clean(spec: dict[str, Any], v: Any, scope: Scope, group: set[str]) -> Any:
    """Branch ``cleanValue`` (OutputValidator.ts), over wire values. ``_Missing`` = invalid."""
    limits = contract.limits()

    def in_scope(x: Any) -> bool:
        if not isinstance(x, str):
            return False
        if x in group:
            return True
        return scope.has(spec["ref"], x) if spec.get("ref") else scope.any(x)

    kind = spec.get("kind")
    if kind == "text":
        if not isinstance(v, str):
            return _Missing
        t = v.strip()
        return t if t and len(t) <= limits["text"] else _Missing
    if kind == "id":
        return v if in_scope(v) else _Missing
    if kind == "ids":
        vals = v if isinstance(v, list) else None
        if vals is None or len(vals) > 100 or not all(in_scope(x) for x in vals):
            return _Missing
        return list(dict.fromkeys(vals))
    if kind == "enum":
        if isinstance(v, list) and len(v) == 1:
            v = v[0]
        values = spec.get("values") or []
        if not isinstance(v, str) or v not in values:
            return _Missing
        return (v == "true") if set(values) == {"true", "false"} else v
    if kind == "position":
        try:
            n = int(v) if isinstance(v, str) and v.strip().lstrip("-").isdigit() else None
        except ValueError:
            n = None
        return n if n is not None and 1 <= n <= 100_000 else _Missing
    if kind == "tags":
        if not isinstance(v, list) or len(v) > 30 or not all(isinstance(x, str) and x.strip() and len(x) <= 80 for x in v):
            return _Missing
        return [x.strip() for x in v]
    if kind == "effects":
        try:
            items = json.loads(v) if isinstance(v, str) else None
        except ValueError:
            return _Missing
        if not isinstance(items, list) or len(items) > 50:
            return _Missing
        ok = all(isinstance(x, dict) and scope.has("character", x.get("character_id")) and x.get("effect") in EFFECTS
                 for x in items)
        return [{"character_id": x["character_id"], "effect": x["effect"]} for x in items] if ok else _Missing
    return _Missing


def _fp_value(clean: Any) -> str:
    return json.dumps(clean, ensure_ascii=False, separators=(",", ":"))


def record_name(record: dict[str, Any]) -> str:
    """Branch ``recordName``."""
    n = record.get("name", record.get("title"))
    if isinstance(n, str) and n.strip():
        return n.strip()
    t = record.get("text")
    if isinstance(t, str):
        return t[:47] + "…" if len(t) > 48 else t
    return ""


def create_key(entity_type: str, record: dict[str, Any]) -> str:
    if entity_type == "relationship":
        return f"{record.get('subject_id')}>{record.get('object_id')}"
    return record_name(record)


# ------------------------------------------------------------- wire result --


def guard_wire(
    obj: Any, canon: Canon | None, rejected: set[str], dropped: Dropped, *, evidence: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The Phase 10 wire. ``evidence`` (scene id → prose, Story Sync): keep verbatim evidence on proposals."""
    c = contract.contract()
    limits = c["limits"]
    allow: dict[str, dict[str, Any]] = c["field_allowlist"]
    creatable = set(c["creatable"])
    create_fields: dict[str, list[str]] = c["create_fields"]
    scope = Scope(canon)
    out = empty_wire()
    if not isinstance(obj, dict):
        dropped.schema += 1
        return out

    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip():
        msg = msg.strip()[: limits["message"]]
        if looks_like_prose(msg):
            dropped.prose += 1
            msg = REFUSAL
        out["message"] = msg

    qs = obj.get("questions") if isinstance(obj.get("questions"), list) else []
    for q in qs[: limits["questions"]]:
        t = q.get("text") if isinstance(q, dict) else None
        if isinstance(t, str) and t.strip() and len(t) <= limits["text"]:
            out["questions"].append({"text": t.strip()})
        else:
            dropped.schema += 1
    dropped.schema += max(0, len(qs) - limits["questions"])

    ideas = obj.get("ideas") if isinstance(obj.get("ideas"), list) else []
    for i in ideas[: limits["ideas"]]:
        if not isinstance(i, dict) or not isinstance(i.get("text"), str) or not i["text"].strip() \
                or len(i["text"].strip()) > limits["ideaText"] or not isinstance(i.get("idea_type"), str):
            dropped.schema += 1
            continue
        cites = _cites(i.get("cites", []), scope)
        if cites is None:
            dropped.out_of_scope += 1
            continue
        text = i["text"].strip()
        if branch_core.idea_fingerprint(text) in rejected:
            dropped.rejected += 1
            continue
        out["ideas"].append({"text": text, "idea_type": i["idea_type"], "cites": cites})
    dropped.schema += max(0, len(ideas) - limits["ideas"])

    props = obj.get("proposals") if isinstance(obj.get("proposals"), list) else []
    for p in props[: limits["proposals"]]:
        kept = _guard_proposal(p, scope, rejected, dropped, allow, creatable, create_fields, limits)
        if kept is not None:
            if evidence is not None:
                kept["evidence"] = _evidence(p, evidence)
            out["proposals"].append(kept)
    dropped.schema += max(0, len(props) - limits["proposals"])
    return out


def _base(p: dict[str, Any], limits: dict[str, int]) -> dict[str, Any]:
    r = p.get("rationale")
    return {
        "kind": p["kind"], "entity_type": p.get("entity_type"), "entity_id": None, "fields": [], "records": [],
        "idea_text": None, "idea_type": None,
        "rationale": r.strip()[: limits["rationale"]] if isinstance(r, str) and r.strip() else None,
        "cites": [],
    }


def _targets_prose(entity_type: Any, field: Any) -> bool:
    # Phase 14 Stage 4: a wiki lore section's body is lore about a record, not manuscript prose (as a note's text is)
    return entity_type in ("manuscript", "manuscript_scene", "manuscript_chapter") or (
        isinstance(field, str) and field.lower() in PROSE_FIELDS and entity_type not in ("canon_note", "lore_section")
    )


def _guard_proposal(
    p: Any, scope: Scope, rejected: set[str], dropped: Dropped, allow: dict[str, dict[str, Any]],
    creatable: set[str], create_fields: dict[str, list[str]], limits: dict[str, int],
) -> dict[str, Any] | None:
    if not isinstance(p, dict) or p.get("kind") not in ("update", "create", "idea"):
        dropped.schema += 1
        return None
    cites = _cites(p.get("cites", []), scope)
    if cites is None:
        dropped.out_of_scope += 1
        return None
    out = _base(p, limits)
    out["cites"] = cites
    kind, et = p["kind"], p.get("entity_type")

    if kind == "idea":
        t = p.get("idea_text")
        if not isinstance(t, str) or not t.strip() or len(t.strip()) > limits["ideaText"]:
            dropped.schema += 1
            return None
        if branch_core.idea_fingerprint(t.strip()) in rejected:
            dropped.rejected += 1
            return None
        out.update(entity_type="idea", idea_text=t.strip(),
                   idea_type=p.get("idea_type") if isinstance(p.get("idea_type"), str) else None)
        return out

    if kind == "update":
        fields = p.get("fields") if isinstance(p.get("fields"), list) else []
        spec = allow.get(et) if isinstance(et, str) else None
        if spec is None:
            if any(isinstance(f, dict) and _targets_prose(et, f.get("field")) for f in fields) or _targets_prose(et, None):
                dropped.prose += 1
            else:
                dropped.schema += 1
            return None
        eid = p.get("entity_id")
        if not scope.has(et, eid):
            dropped.out_of_scope += 1
            return None
        out["entity_id"] = eid
        for f in fields:
            name = f.get("field") if isinstance(f, dict) else None
            fspec = spec.get(name) if isinstance(name, str) else None
            if fspec is None:
                if _targets_prose(et, name):
                    dropped.prose += 1
                else:
                    dropped.schema += 1
                continue
            raw = _wire_value(f)
            clean = _Missing if raw is _Missing else _clean(fspec, raw, scope, set())
            if clean is _Missing:
                if fspec.get("kind") in ("id", "ids", "effects"):
                    dropped.out_of_scope += 1
                else:
                    dropped.schema += 1
                continue
            if branch_core.field_fingerprint(et, eid, name, _fp_value(clean)) in rejected:
                dropped.rejected += 1
                continue
            out["fields"].append({"field": name, "value": f.get("value") if isinstance(f.get("value"), str) else None,
                                  "values": f.get("values") if isinstance(f.get("values"), list) else None})
        return out if out["fields"] else None

    # create
    records = p.get("records") if isinstance(p.get("records"), list) else []
    group = {r["ref"] for r in records if isinstance(r, dict) and isinstance(r.get("ref"), str)}
    for r in records[: limits["records"]]:
        ret = r.get("entity_type") if isinstance(r, dict) else None
        if ret not in creatable or not isinstance(r.get("ref"), str):
            if isinstance(r, dict) and any(isinstance(f, dict) and _targets_prose(ret, f.get("field"))
                                           for f in r.get("fields") or []):
                dropped.prose += 1
            else:
                dropped.schema += 1
            continue
        spec = {**{k: {"kind": "text"} for k in create_fields.get(ret, [])}, **allow.get(ret, {})}
        for k in ("parent_id", "world_id", "subject_id", "object_id", "entity_id"):
            if k in spec and spec[k].get("kind") == "text":
                spec[k] = {"kind": "id"}
        if "is_major_event" in spec or "is_key_scene" in spec:
            for k in ("is_major_event", "is_key_scene"):
                if k in spec:
                    spec[k] = {"kind": "enum", "values": ["true", "false"]}
        record: dict[str, Any] = {}
        fields_out = []
        bad = False
        for f in r.get("fields") or []:
            name = f.get("field") if isinstance(f, dict) else None
            fspec = spec.get(name) if isinstance(name, str) else None
            if fspec is None:
                if _targets_prose(ret, name):
                    dropped.prose += 1
                    bad = True
                continue
            raw = _wire_value(f)
            clean = _Missing if raw is _Missing else _clean(fspec, raw, scope, group)
            if clean is _Missing:
                continue
            if name in ("name", "title") and isinstance(clean, str) and len(clean) > limits["name"]:
                continue
            record[name] = clean
            fields_out.append({"field": name, "value": f.get("value") if isinstance(f.get("value"), str) else None,
                               "values": f.get("values") if isinstance(f.get("values"), list) else None})
        if bad or not fields_out:
            dropped.schema += 0 if bad else 1
            continue
        if branch_core.create_fingerprint(ret, create_key(ret, record)) in rejected:
            dropped.rejected += 1
            continue
        out["records"].append({"ref": r["ref"], "entity_type": ret, "fields": fields_out})
    dropped.schema += max(0, len(records) - limits["records"])
    if not out["records"]:
        return None
    out["entity_type"] = et if isinstance(et, str) else out["records"][0]["entity_type"]
    return out


# ------------------------------------------------- Phase 13 Stage 3: commands --

PLACEMENTS = (None, "before", "after")


def _command_field_names(entity_type: str) -> set[str] | None:
    """Branch ``commandFields``: the allowlist plus what a create may carry, plus (Stage 3b) the names a command may
    give instead of an id (an Event's ``location``, a Location's ``world``). Never Editorial's answers."""
    if entity_type in ("story", "editorial"):
        return None
    if entity_type == "idea":
        return {"text", "idea_type"}
    c = contract.contract()
    names = (set(c["field_allowlist"].get(entity_type, {})) | set(c["create_fields"].get(entity_type, []))
             | set(c.get("command_extra_fields", {}).get(entity_type, [])))
    return names or None


_TITLED = {"event", "plot_node"}
_NAMED = {"character", "location", "world"}
_PLACE_ALIASES = ("place", "location_name", "setting")


def _alias(entity_type: str | None, name: Any) -> Any:
    """Branch ``commandAliases``: a model's near-miss field name put right (an Event's "name" is its title)."""
    if not isinstance(name, str):
        return name
    if entity_type in _TITLED and name == "name":
        return "title"
    if entity_type in _NAMED and name == "title":
        return "name"
    if entity_type == "event" and name in _PLACE_ALIASES:
        return "location"
    return name


def guard_commands(raw: Any, canon: Canon | None, dropped: Dropped) -> list[dict[str, Any]]:
    """Explicit commands (Lane 1), already limited to an Ask by the caller. Known tools only, fields within
    Branch's command fields, ids in scope, never prose. Branch's ``runCommands`` stays the final gate (more than
    ``max_commands`` become pending proposals there, so they are passed on up to the proposal limit)."""
    tools = contract.command_tools()
    cap = contract.limits()["proposals"]
    scope = Scope(canon)
    items = raw if isinstance(raw, list) else []
    out: list[dict[str, Any]] = []
    for c in items[:cap]:
        tool = c.get("tool") if isinstance(c, dict) else None
        if tool not in tools:
            dropped.schema += 1
            continue
        et = tools[tool] or None
        given = c.get("entity_type")
        if et and given not in (None, et):
            dropped.schema += 1
            continue
        eid = c.get("entity_id") if isinstance(c.get("entity_id"), str) and c.get("entity_id") else None
        if eid is not None and et not in (None, "idea") and not scope.has(et, eid):
            dropped.out_of_scope += 1
            continue
        scenes = [x for x in c.get("scene_ids") or [] if isinstance(x, str)] if isinstance(c.get("scene_ids"), list) else []
        if any(not scope.has("manuscript_scene", x) for x in scenes):
            dropped.out_of_scope += 1
            continue
        rel = c.get("relative_to") if isinstance(c.get("relative_to"), str) and c.get("relative_to") else None
        if rel is not None and not scope.any(rel):
            dropped.out_of_scope += 1
            continue
        names = _command_field_names(et) if et else set()
        if et and names is None:
            dropped.schema += 1
            continue
        fields: list[dict[str, Any]] = []
        bad = False
        raw_fields = c.get("fields") if isinstance(c.get("fields"), list) else []
        given = {f.get("field") for f in raw_fields if isinstance(f, dict)}
        for f in raw_fields:
            orig = f.get("field") if isinstance(f, dict) else None
            name = _alias(et, orig)
            if name != orig and name in given:
                continue  # the alias and the real name both given: the real one wins, as in Branch
            if not isinstance(name, str) or name not in (names or set()):
                if _targets_prose(et, name):
                    dropped.prose += 1
                    bad = True
                else:
                    dropped.schema += 1
                continue
            value = f.get("value") if isinstance(f.get("value"), str) else None
            values = f.get("values") if isinstance(f.get("values"), list) else None
            if value is not None and len(value) > contract.limits()["text"]:
                dropped.schema += 1
                continue
            fields.append({"field": name, "value": value,
                           "values": [v for v in values if isinstance(v, str)] if values is not None else None})
        if bad:
            continue
        q = c.get("query")
        out.append({
            "tool": tool, "entity_type": et if et else None, "entity_id": eid, "fields": fields,
            "scene_ids": scenes[:2] if tool == "read_scene" else scenes,
            "query": q.strip()[:300] if isinstance(q, str) and q.strip() else None,
            "relative_to": rel, "placement": c.get("placement") if c.get("placement") in PLACEMENTS else None,
        })
    dropped.schema += max(0, len(items) - cap)
    return out


def guard_prose_edits(raw: Any, passage: Any, dropped: Dropped) -> list[dict[str, Any]]:
    """The one place prose may come back (spec 6.5): an edit of the attached passage, inside its range, that
    changes something. Offsets are UTF-16, as Branch counts them. Branch re-checks the scene's hash on Accept."""
    items = raw if isinstance(raw, list) else []
    if passage is None:
        dropped.prose += len(items)
        return []
    limit = 12 * contract.contract()["edit_words"]  # characters: generous for 2,500 words
    out: list[dict[str, Any]] = []
    for e in items:
        ok = (isinstance(e, dict) and e.get("scene_id") == passage.scene_id and isinstance(e.get("start"), int)
              and isinstance(e.get("end"), int) and isinstance(e.get("replacement"), str))
        if not ok:
            dropped.schema += 1
            continue
        start, end, rep = e["start"], e["end"], e["replacement"]
        if not (passage.start <= start <= end <= passage.end) or len(rep) > limit:
            dropped.out_of_scope += 1
            continue
        original = branch_core.utf16_slice(passage.text, start - passage.start, end - passage.start)
        if not rep.strip() or rep == original:
            dropped.schema += 1
            continue
        out.append({"scene_id": passage.scene_id, "start": start, "end": end, "replacement": rep})
        break  # one edit per request
    return out


def _evidence(raw: Any, prose: dict[str, str]) -> list[dict[str, str]]:
    """Story Sync: a proposal's evidence quotes, kept only when verbatim in the named scene's prose."""
    ev = raw.get("evidence") if isinstance(raw, dict) else None
    out: list[dict[str, str]] = []
    for q in ev if isinstance(ev, list) else []:
        sid = q.get("scene_id") if isinstance(q, dict) else None
        text = q.get("quote") if isinstance(q, dict) else None
        if isinstance(sid, str) and isinstance(text, str) and sid in prose \
                and branch_core.contains_verbatim(prose[sid], text):
            out.append({"scene_id": sid, "quote": branch_core.js_trim(text)})
    return out


# ---------------------------------------------------------------- findings --


def _subject_key(subjects: list[dict[str, str]]) -> str:
    return "|".join(sorted(f"{s['entity_type']}:{s['entity_id']}" for s in subjects))


def _utf16_index(haystack: str, needle: str) -> int:
    i = haystack.find(needle)
    return -1 if i < 0 else len(haystack[:i].encode("utf-16-le")) // 2


async def guard_findings(
    obj: Any, canon: Canon, lens: str, prose_of: ProseOf, dropped: Dropped, *, taken: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Branch ``validateModelFindings`` plus server memory: dismissed fingerprints
    and intentional marks whose evidence is unchanged are dropped."""
    taken = taken if taken is not None else set()
    scope = Scope(canon)
    if not isinstance(obj, dict) or not isinstance(obj.get("findings"), list):
        dropped.schema += 1
        return []
    raw = obj["findings"]
    cap = contract.contract()["model_findings_cap"]
    dismissed = {m.get("fingerprint") for m in canon.dismissed}
    intentional = {(m.get("fingerprint"), m.get("evidence")) for m in canon.intentional}
    kept: list[dict[str, Any]] = []
    for x in raw[:cap]:
        if not isinstance(x, dict):
            dropped.schema += 1
            continue
        title = x["title"].strip()[:240] if isinstance(x.get("title"), str) else ""
        explanation = x["explanation"].strip()[:1200] if isinstance(x.get("explanation"), str) else ""
        if not title or not explanation or x.get("certainty") not in ("check", "gap"):
            dropped.schema += 1  # includes any model-asserted contradiction (D3-12)
            continue
        subjects: list[dict[str, str]] = []
        out_of_scope = False
        for s in x.get("subjects") if isinstance(x.get("subjects"), list) else []:
            if isinstance(s, dict) and isinstance(s.get("entity_type"), str) and scope.has(s["entity_type"], s.get("entity_id")):
                subjects.append({"entity_type": s["entity_type"], "entity_id": s["entity_id"]})
            else:
                out_of_scope = True
        passages: list[dict[str, Any]] = []
        fabricated = False
        for q in x.get("quotes") if isinstance(x.get("quotes"), list) else []:
            scene = canon.scenes.get(q.get("scene_id")) if isinstance(q, dict) and isinstance(q.get("scene_id"), str) else None
            quote = q.get("text") if isinstance(q, dict) and isinstance(q.get("text"), str) else ""
            prose = await prose_of(scene.id) if scene else None
            if scene and prose is not None and branch_core.contains_verbatim(prose, quote):
                t = branch_core.js_trim(quote)
                excerpt = branch_core.utf16_slice(t, 0, 1000)
                start = _utf16_index(prose, t)
                passages.append({
                    "kind": "passage", "scene_id": scene.id, "chapter_id": scene.chapter_id, "story_id": scene.story_id,
                    "excerpt": excerpt, "char_start": start, "char_end": start + branch_core.utf16_len(t),
                    "label": f"“{scene.title}”",
                })
            else:
                fabricated = True
        if out_of_scope:
            dropped.out_of_scope += 1
            continue
        if fabricated:
            dropped.quotes += 1
            continue
        if not subjects and not passages:
            dropped.schema += 1
            continue
        for ps in passages:
            if not any(s["entity_type"] == "manuscript_scene" and s["entity_id"] == ps["scene_id"] for s in subjects):
                subjects.append({"entity_type": "manuscript_scene", "entity_id": ps["scene_id"]})
        rule = x.get("rule") if x.get("rule") in contract.MODEL_RULES and lens == "world" else "model"
        key = f"{lens}|{_subject_key(subjects)}"
        fingerprint = f"model:{rule}|{key}"
        evidence = branch_core.branch_hash(bytes(branch_core.jcs(json.dumps([p["excerpt"] for p in passages]))).decode())
        if key in taken:
            dropped.schema += 1
            continue
        if fingerprint in dismissed or (fingerprint, evidence) in intentional:
            dropped.rejected += 1
            continue
        taken.add(key)
        records = []
        for s in subjects:
            if s["entity_type"] == "manuscript_scene":
                continue
            rec = canon.record(s["entity_type"], s["entity_id"])
            records.append({"kind": "record", "ref": s, "label": rec.name if rec else s["entity_type"].replace("_", " ")})
        kept.append({
            "fingerprint": fingerprint, "evidence": evidence, "lens": lens, "rule": rule, "certainty": x["certainty"],
            "title": title, "explanation": explanation, "subjects": subjects, "sources": passages + records,
        })
    dropped.schema += max(0, len(raw) - cap)
    return kept


def guard_findings_structural(obj: Any, dropped: Dropped) -> dict[str, Any]:
    """OpenAI tier without project context: shape, limits and certainty only
    (Branch re-checks scope and quotes against its own prose)."""
    if not isinstance(obj, dict) or not isinstance(obj.get("findings"), list):
        dropped.schema += 1
        return {"findings": []}
    out = []
    for x in obj["findings"][: contract.contract()["model_findings_cap"]]:
        ok = (
            isinstance(x, dict) and x.get("certainty") in ("check", "gap")
            and isinstance(x.get("title"), str) and x["title"].strip()
            and isinstance(x.get("explanation"), str) and x["explanation"].strip()
            and isinstance(x.get("subjects", []), list) and isinstance(x.get("quotes", []), list)
        )
        if not ok:
            dropped.schema += 1
            continue
        quotes = [q for q in x.get("quotes", []) if isinstance(q, dict) and isinstance(q.get("scene_id"), str)
                  and isinstance(q.get("text"), str) and branch_core.utf16_len(branch_core.js_trim(q["text"])) >= 8]
        if len(quotes) != len(x.get("quotes", [])):
            dropped.quotes += 1
            continue
        subjects = [s for s in x.get("subjects", []) if isinstance(s, dict) and isinstance(s.get("entity_type"), str)
                    and isinstance(s.get("entity_id"), str)]
        item = {"certainty": x["certainty"], "title": x["title"].strip()[:240],
                "explanation": x["explanation"].strip()[:1200],
                "subjects": [{"entity_type": s["entity_type"], "entity_id": s["entity_id"]} for s in subjects],
                "quotes": [{"scene_id": q["scene_id"], "text": q["text"]} for q in quotes]}
        if isinstance(x.get("rule"), str):
            item["rule"] = x["rule"]
        out.append(item)
    return {"findings": out}


# ---------------------------------------------------------- Fit & Ripple --
# Phase 13 Stage 4 (Branch ``checkRipple`` in services/brainstorm/ripple.ts): fit notes and ripple items about a
# Brainstorm Lab draft. Branch checks every item again against its own copy; this keeps unsupported output off the wire.

RIPPLE_VERDICTS = ("agrees", "contradicts", "introduces")
RIPPLE_AREAS = ("scene", "event", "timeline", "relationship", "character", "bible")
RIPPLE_MAX = 8
RIPPLE_NOTE = 600
RIPPLE_QUOTE = 400
_TYPO = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"})


def _ripple_norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.translate(_TYPO)).strip()


def ripple_verbatim(text: str | None, quote: Any) -> bool:
    """Branch ``verbatimIn``: 8 characters or more, in the text as written or ignoring curly quotes, dashes and runs of
    spaces."""
    if not isinstance(quote, str) or text is None:
        return False
    q = branch_core.js_trim(quote)
    if branch_core.utf16_len(q) < 8:
        return False
    return q in text or _ripple_norm(quote) in _ripple_norm(text)


def _rstr(v: Any, n: int) -> str | None:
    return v.strip()[:n] if isinstance(v, str) and v.strip() else None


def _ripple_fields(raw: Any, entity_type: str) -> list[dict[str, Any]]:
    allow = contract.contract()["field_allowlist"].get(entity_type) or {}
    limit = contract.limits()["text"]
    out: list[dict[str, Any]] = []
    for f in raw if isinstance(raw, list) else []:
        name = f.get("field") if isinstance(f, dict) else None
        if not isinstance(name, str) or name not in allow or name in PROSE_FIELDS or any(x["field"] == name for x in out):
            continue
        values = [v.strip()[:limit] for v in f.get("values") or [] if isinstance(v, str) and v.strip()] \
            if isinstance(f.get("values"), list) else []
        value = f["value"].strip()[:limit] if isinstance(f.get("value"), str) and f["value"].strip() else None
        if values or value:
            out.append({"field": name, "value": None if values else value, "values": values or None})
    return out


async def guard_ripple(obj: Any, canon: Canon, draft: str, prose_of: ProseOf, dropped: Dropped) -> dict[str, Any]:
    """Fit notes and ripple items whose quotes are verbatim (in the draft, or in the named scene's head prose) and
    whose records are in the project. A contradiction quotes both sides (or names the canon record); anything new
    quotes the draft. A note that reads like prose is dropped: Fit & Ripple never writes the story."""
    if not isinstance(obj, dict):
        dropped.schema += 1
        return {"message": None, "fit": [], "ripple": []}
    scope = Scope(canon)

    async def scene_text(sid: Any) -> str | None:
        return await prose_of(sid) if isinstance(sid, str) and sid in canon.scenes else None

    def rec_of(entity_type: Any, entity_id: Any) -> tuple[str, str] | None:
        et = "manuscript_scene" if entity_type == "scene" else entity_type
        return (et, entity_id) if isinstance(et, str) and isinstance(entity_id, str) and scope.has(et, entity_id) else None

    fit: list[dict[str, Any]] = []
    for x in (obj.get("fit") if isinstance(obj.get("fit"), list) else [])[:20]:
        note = _rstr(x.get("note"), RIPPLE_NOTE) if isinstance(x, dict) else None
        if not note or x.get("verdict") not in RIPPLE_VERDICTS:
            dropped.schema += 1
            continue
        if looks_like_prose(note):
            dropped.prose += 1
            continue
        dq = _rstr(x.get("draft_quote"), RIPPLE_QUOTE)
        dq = dq if ripple_verbatim(draft, dq) else None
        sq = _rstr(x.get("scene_quote"), RIPPLE_QUOTE)
        sid = x.get("scene_id") if isinstance(x.get("scene_id"), str) else None
        sq = sq if sid and ripple_verbatim(await scene_text(sid), sq) else None
        rec = rec_of(x.get("entity_type"), x.get("entity_id"))
        v = x["verdict"]
        ok = (bool(dq) and (bool(sq) or rec is not None)) if v == "contradicts" else bool(dq) if v == "introduces" \
            else bool(dq or sq)
        if not ok:
            dropped.quotes += 1
            continue
        if len(fit) >= RIPPLE_MAX:
            dropped.schema += 1
            continue
        fit.append({"verdict": v, "note": note, "draft_quote": dq, "scene_id": sid if sq else None, "scene_quote": sq,
                    "entity_type": rec[0] if rec else None, "entity_id": rec[1] if rec else None})

    ripple: list[dict[str, Any]] = []
    for x in (obj.get("ripple") if isinstance(obj.get("ripple"), list) else [])[:20]:
        note = _rstr(x.get("note"), RIPPLE_NOTE) if isinstance(x, dict) else None
        if not note or x.get("area") not in RIPPLE_AREAS:
            dropped.schema += 1
            continue
        if looks_like_prose(note):
            dropped.prose += 1
            continue
        quote = _rstr(x.get("quote"), RIPPLE_QUOTE)
        sid = x.get("scene_id") if isinstance(x.get("scene_id"), str) else None
        if sid is not None and sid not in canon.scenes:
            dropped.out_of_scope += 1
            continue
        if not ripple_verbatim(await scene_text(sid) if sid else draft, quote):
            dropped.quotes += 1
            continue
        if len(ripple) >= RIPPLE_MAX:
            dropped.schema += 1
            continue
        rec = rec_of(x.get("entity_type"), x.get("entity_id"))
        ripple.append({"area": x["area"], "note": note, "scene_id": sid, "quote": quote,
                       "entity_type": rec[0] if rec else None, "entity_id": rec[1] if rec else None,
                       "fields": _ripple_fields(x.get("fields"), rec[0]) if rec else []})

    message = _rstr(obj.get("message"), RIPPLE_NOTE)
    if message and looks_like_prose(message):
        dropped.prose += 1
        message = None
    return {"message": message, "fit": fit, "ripple": ripple}


def guard_ripple_structural(obj: Any, dropped: Dropped) -> dict[str, Any]:
    """OpenAI tier without project context: shape, enums, lengths and quote length only (Branch checks every quote
    against its draft and scenes, and every record against its data)."""
    if not isinstance(obj, dict):
        dropped.schema += 1
        return {"message": None, "fit": [], "ripple": []}

    def quote(v: Any) -> str | None:
        q = _rstr(v, RIPPLE_QUOTE)
        return q if q and branch_core.utf16_len(branch_core.js_trim(q)) >= 8 else None

    def ref(x: dict[str, Any], k: str) -> str | None:
        return x[k] if isinstance(x.get(k), str) and x[k] else None

    fit: list[dict[str, Any]] = []
    for x in (obj.get("fit") if isinstance(obj.get("fit"), list) else [])[:20]:
        note = _rstr(x.get("note"), RIPPLE_NOTE) if isinstance(x, dict) else None
        if not note or x.get("verdict") not in RIPPLE_VERDICTS or len(fit) >= RIPPLE_MAX:
            dropped.schema += 1
            continue
        if looks_like_prose(note):
            dropped.prose += 1
            continue
        fit.append({"verdict": x["verdict"], "note": note, "draft_quote": quote(x.get("draft_quote")),
                    "scene_id": ref(x, "scene_id"), "scene_quote": quote(x.get("scene_quote")),
                    "entity_type": ref(x, "entity_type"), "entity_id": ref(x, "entity_id")})
    ripple: list[dict[str, Any]] = []
    for x in (obj.get("ripple") if isinstance(obj.get("ripple"), list) else [])[:20]:
        note = _rstr(x.get("note"), RIPPLE_NOTE) if isinstance(x, dict) else None
        q = quote(x.get("quote")) if isinstance(x, dict) else None
        if not note or x.get("area") not in RIPPLE_AREAS or len(ripple) >= RIPPLE_MAX:
            dropped.schema += 1
            continue
        if not q:
            dropped.quotes += 1
            continue
        if looks_like_prose(note):
            dropped.prose += 1
            continue
        et = ref(x, "entity_type")
        ripple.append({"area": x["area"], "note": note, "scene_id": ref(x, "scene_id"), "quote": q, "entity_type": et,
                       "entity_id": ref(x, "entity_id"), "fields": _ripple_fields(x.get("fields"), et) if et else []})
    message = _rstr(obj.get("message"), RIPPLE_NOTE)
    if message and looks_like_prose(message):
        dropped.prose += 1
        message = None
    return {"message": message, "fit": fit, "ripple": ripple}
