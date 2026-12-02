"""Port of Branch's image prompt rules (``services/images/promptCraft.ts`` and the
``firstSentence`` / ``trimEnd`` helpers of ``services/text/segment.ts``, Branch
``c0c8aaf``), validated by vectors generated from Branch's own TypeScript
(``test-vectors/branch-images.json``).

Branch splits sentences with ``Intl.Segmenter('en')`` (ICU). ``sentences`` below
implements the Unicode sentence-boundary rules (UAX #29 SB1–SB11) that ICU's
root/English segmenter applies to these texts: ``Mr.`` ends a sentence,
``e.g. the`` does not, ``2.5`` and ``U.S.A`` do not, and ``…`` is not a terminator.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

import branch_core

STYLES = ["Painterly", "Ink & wash", "Engraving", "Cinematic", "Heraldic", "Parchment map"]
NOUN = {
    "character": "Character portrait of",
    "world": "Concept art of the world",
    "map": "Map of the world",
    "location": "Concept art of the place",
    "event": "An illustration of the event",
    "plot_node": "An illustration of the scene",
    "faction": "The emblem of",
    "artifact": "Concept art of the object",
}
FIELDS = {
    "character": ["description", "capabilities", "background", "flaws"],
    "world": ["ecosystem_description", "governing_principles", "core_themes", "narrative_scope"],
    "map": ["ecosystem_description", "narrative_scope"],
    "location": ["description", "atmosphere", "narrative_role"],
    "event": ["description", "consequence"],
    "plot_node": ["planned_summary", "actual_summary"],
    "faction": ["description", "goals", "methods"],
    "artifact": ["description", "powers", "history"],
}
SLOTS = list(NOUN)

# JavaScript's \s
_JS_WS = "\t\n\u000b\u000c\r    -     　﻿"
_TRIM_END = re.compile(f"[{_JS_WS}.!?…]+$")
_WS_RUN = re.compile(f"[{_JS_WS}]+")


def trim_end(s: str) -> str:
    return _TRIM_END.sub("", s)


# ----------------------------------------------------- sentence boundaries ---

_ATERM = {".", "․", "﹒", "．"}
_STERM = {"!", "?", "։", "؟", "۔", "܀", "܁", "܂", "।", "॥", "‼",
          "‽", "⁇", "⁈", "⁉", "⸮", "。", "﹖", "﹗", "！", "？", "｡"}
_SCONT = {",", "-", ":", ";", "՝", "،", "؍", "߸", "᠂", "᠈", "–", "—",
          "、", "︐", "︑", "︓", "︱", "︲", "﹐", "﹑", "﹕", "﹘",
          "﹣", "，", "－", "：", "；", "､"}
_SEP = {"\u0085", " ", " "}


def _cls(c: str) -> str:
    if c in _ATERM:
        return "ATerm"
    if c in _STERM:
        return "STerm"
    if c == "\r":
        return "CR"
    if c == "\n":
        return "LF"
    if c in _SEP:
        return "Sep"
    cat = unicodedata.category(c)
    if c in _SCONT:
        return "SContinue"
    if cat in ("Zs",) or c in "\t\u000b\u000c":
        return "Sp"
    if cat == "Ll":
        return "Lower"
    if cat in ("Lu", "Lt"):
        return "Upper"
    if cat.startswith("L") or cat == "Nl":
        return "OLetter"
    if cat == "Nd":
        return "Numeric"
    if cat in ("Ps", "Pe", "Pi", "Pf") or c in "\"'":
        return "Close"
    if cat in ("Mn", "Me", "Mc", "Cf"):
        return "Extend"
    return "Other"


def _segments(p: str) -> list[str]:
    # Extend/Format characters attach to what precedes them (SB5): classify on the base character.
    chars = list(p)
    cls: list[str] = []
    for c in chars:
        k = _cls(c)
        cls.append(cls[-1] if k == "Extend" and cls else k)
    n = len(chars)
    out: list[str] = []
    start = 0
    i = 0
    stop = {"OLetter", "Upper", "Lower", "Sep", "CR", "LF", "ATerm", "STerm"}

    def is_letter(k: str) -> bool:
        return k in ("Upper", "Lower")

    while i < n:
        k = cls[i]
        if k in ("Sep", "CR", "LF"):
            end = i + 2 if k == "CR" and i + 1 < n and cls[i + 1] == "LF" else i + 1
            out.append(p[start:end])
            start = i = end
            continue
        if k in ("ATerm", "STerm"):
            if k == "ATerm" and i + 1 < n and (
                cls[i + 1] == "Numeric"  # SB6
                or (i > 0 and is_letter(cls[i - 1]) and cls[i + 1] == "Upper")  # SB7
            ):
                i += 1
                continue
            j = i + 1
            while j < n and cls[j] in ("ATerm", "STerm"):
                j += 1
            last = cls[j - 1]
            k2 = j
            while k2 < n and cls[k2] == "Close":
                k2 += 1
            while k2 < n and cls[k2] == "Sp":
                k2 += 1
            no_break = False
            if last == "ATerm":  # SB8: … ATerm Close* Sp* × (¬stop)* Lower
                m = k2
                while m < n and cls[m] not in stop:
                    m += 1
                no_break = m < n and cls[m] == "Lower"
            if k2 < n and cls[k2] in ("SContinue", "ATerm", "STerm"):  # SB8a
                no_break = True
            if no_break:
                i = j
                continue
            if k2 < n and cls[k2] in ("Sep", "CR", "LF"):  # SB9–11: a paragraph separator stays with it
                k2 += 2 if cls[k2] == "CR" and k2 + 1 < n and cls[k2 + 1] == "LF" else 1
            if k2 >= n:
                break
            out.append(p[start:k2])
            start = i = k2
            continue
        i += 1
    if start < n:
        out.append(p[start:])
    return out


def _paragraphs(text: str) -> list[str]:
    return [m.group(0) for m in re.finditer(r"[^\n]+", text) if branch_core.js_trim(m.group(0))]


def sentences(text: str) -> list[str]:
    out = []
    for p in _paragraphs(text):
        for seg in _segments(p):
            t = branch_core.js_trim(seg)
            if t:
                out.append(t)
    return out


def first_sentence(text: str | None) -> str:
    if not text:
        return ""
    s = sentences(text)
    return s[0] if s else ""


# ------------------------------------------------------------------ prompts ---


def default_style(slot: str, preferred: str | None) -> str:
    if slot == "map":
        return "Parchment map"
    if slot == "faction":
        return "Heraldic"
    p = preferred if preferred in STYLES else None
    return p if p and p not in ("Parchment map", "Heraldic") else "Painterly"


def aspect_of(slot: str) -> str:
    return "square" if slot in ("character", "faction", "artifact") else "wide"


def _phrases(rec: dict[str, Any], fields: list[str], limit: int = 4) -> list[str]:
    out = []
    for f in fields:
        v = rec.get(f)
        if isinstance(v, str) and branch_core.js_trim(v):
            t = trim_end(first_sentence(v))
            if t:
                out.append(t)
    return out[:limit]


def craft_prompt(
    slot: str, record: dict[str, Any], name: str, style: str, *, setting: str | None = None, mood: str | None = None,
    visual_style: str | None = None, places: list[str] | None = None,
) -> str:
    key = _phrases(record, FIELDS.get(slot, []))
    parts = [
        f"{style}.",
        f'{NOUN.get(slot, "An illustration of")} "{name}".',
        f"{'. '.join(key)}." if key else "",
        f"Places: {', '.join(places[:12])}." if slot == "map" and places else "",
        f"Setting: {trim_end(setting)}." if setting else "",
        f"Mood: {trim_end(mood)}." if mood else "",
        f"{trim_end(visual_style)}." if visual_style else "",
        "No text, no lettering, no watermark.",
    ]
    return branch_core.js_trim(_WS_RUN.sub(" ", " ".join(x for x in parts if x)))
