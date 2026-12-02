//! Deterministic narration / dialogue splitting and speaker assignment for
//! multi-voice read-aloud (Phase 04 §3.3). Shared by the server (`/audio/script`)
//! and Branch web (WASM), so both voice a scene the same way.
//!
//! Offsets are UTF-16 code units (JavaScript string indices), like `rag`.
//!
//! Rules, in order — nothing beyond them is guessed:
//! 1. **Dialogue spans:** matched `“…”`, straight `"…"`, `‘…’` where unambiguous
//!    (never apostrophes inside words, never when the line has double quotes),
//!    em-dash dialogue lines, and multi-paragraph quotes (an opener with no
//!    closer runs to the end of its line and continues on the next line that
//!    opens with a quote).
//! 2. **Speaker:** a speech tag in the narration right after or right before the
//!    span on the same line (`Mara said`, `said Mara`, `Mara asked`, …), else an
//!    action beat: narration on that line that names exactly one cast member.
//! 3. **Alternation:** in a run of consecutive dialogue lines with exactly two
//!    attributed speakers, an untagged line goes to the other speaker.
//! 4. Anything else is unattributed (`speaker = None`).

use crate::branch_ai::normalize_str;

/// What a segment is.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    /// Narration (the narrator's voice).
    Narration,
    /// Spoken dialogue (a character's voice).
    Dialogue,
}

/// One voiced segment: `[start, end)` in UTF-16 units, trimmed of whitespace.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Segment {
    /// Narration or dialogue.
    pub kind: Kind,
    /// Start offset (UTF-16).
    pub start: usize,
    /// End offset, exclusive (UTF-16).
    pub end: usize,
    /// Index into the cast for dialogue that could be attributed.
    pub speaker: Option<usize>,
}

const SPEECH_VERBS: &[&str] = &[
    "said",
    "says",
    "say",
    "asked",
    "asks",
    "replied",
    "replies",
    "whispered",
    "whispers",
    "shouted",
    "shouts",
    "called",
    "calls",
    "cried",
    "cries",
    "answered",
    "answers",
    "muttered",
    "mutters",
    "murmured",
    "murmurs",
    "added",
    "adds",
    "snapped",
    "snaps",
    "yelled",
    "yells",
    "continued",
    "continues",
    "insisted",
    "insists",
    "sighed",
    "sighs",
    "laughed",
    "laughs",
    "breathed",
    "exclaimed",
    "demanded",
    "demands",
    "admitted",
    "agreed",
    "warned",
    "warns",
    "pleaded",
    "repeated",
    "declared",
    "growled",
    "hissed",
    "told",
    "tells",
    "began",
    "offered",
    "suggested",
    "protested",
    "interrupted",
    "whimpered",
    "screamed",
];

#[derive(Clone, Copy)]
struct C {
    ch: char,
    at: usize, // UTF-16 offset
}

fn chars(text: &str) -> Vec<C> {
    let mut out = Vec::with_capacity(text.len());
    let mut at = 0;
    for ch in text.chars() {
        out.push(C { ch, at });
        at += ch.len_utf16();
    }
    out
}

fn is_space(c: char) -> bool {
    c.is_whitespace()
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric()
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mark {
    Double,
    Straight,
    Single,
}

/// A raw span inside one line, as char indices `[a, b)`.
struct Raw {
    a: usize,
    b: usize,
    dialogue: bool,
    open_ended: bool,
}

/// Split one line (char slice `[s, e)`) into alternating narration / dialogue.
fn split_line(cs: &[C], s: usize, e: usize, continuing: bool) -> Vec<Raw> {
    let line = &cs[s..e];
    let has_double = line.iter().any(|c| matches!(c.ch, '“' | '”' | '"'));
    let first = line.iter().position(|c| !is_space(c.ch)).map(|i| s + i);
    let mut out = Vec::new();

    // Em-dash dialogue: the line opens with a dash; " — " toggles speech / tag.
    if let Some(f) = first {
        if !has_double && matches!(cs[f].ch, '—' | '―') {
            let mut a = f;
            let mut dialogue = true;
            let mut i = f + 1;
            while i < e {
                let dash = matches!(cs[i].ch, '—' | '―') && i > f && is_space(cs[i - 1].ch);
                if dash {
                    out.push(Raw {
                        a,
                        b: i,
                        dialogue,
                        open_ended: false,
                    });
                    a = i;
                    dialogue = !dialogue;
                }
                i += 1;
            }
            out.push(Raw {
                a,
                b: e,
                dialogue,
                open_ended: false,
            });
            return out;
        }
    }

    let mut mark: Option<Mark> = None;
    let mut a = s;
    let mut i = s;
    // A continuation line opens with its own quote mark: consume it into the span.
    if continuing {
        if let Some(f) = first {
            match cs[f].ch {
                '“' => mark = Some(Mark::Double),
                '"' => mark = Some(Mark::Straight),
                _ => {}
            }
            if mark.is_some() {
                i = f + 1;
            }
        }
    }
    while i < e {
        let ch = cs[i].ch;
        let prev = if i > s { Some(cs[i - 1].ch) } else { None };
        let next = if i + 1 < e { Some(cs[i + 1].ch) } else { None };
        match mark {
            None => {
                let opener = match ch {
                    '“' => Some(Mark::Double),
                    '"' => Some(Mark::Straight),
                    '‘' if !has_double && prev.is_none_or(|p| !is_word(p)) => Some(Mark::Single),
                    _ => None,
                };
                if let Some(m) = opener {
                    if i > a {
                        out.push(Raw {
                            a,
                            b: i,
                            dialogue: false,
                            open_ended: false,
                        });
                    }
                    a = i;
                    mark = Some(m);
                }
            }
            Some(m) => {
                let closer = match m {
                    Mark::Double => ch == '”',
                    Mark::Straight => ch == '"',
                    Mark::Single => ch == '’' && next.is_none_or(|n| !is_word(n)),
                };
                if closer {
                    let inner = &cs[a + 1..i];
                    let words = inner
                        .split(|c| is_space(c.ch))
                        .filter(|w| !w.is_empty())
                        .count();
                    let punct = inner.iter().any(|c| {
                        matches!(c.ch, ',' | '.' | '!' | '?' | ';' | ':' | '…' | '—' | '–')
                    });
                    let mid_line = first.is_some_and(|f| a > f);
                    if mid_line && !punct && words <= 3 {
                        // A scare quote ("the ‘old’ bridge") is narration: rejoin it.
                        if out.last().is_some_and(|r| !r.dialogue && r.b == a) {
                            a = out.pop().map_or(a, |prev| prev.a);
                        }
                    } else {
                        out.push(Raw {
                            a,
                            b: i + 1,
                            dialogue: true,
                            open_ended: false,
                        });
                        a = i + 1;
                    }
                    mark = None;
                }
            }
        }
        i += 1;
    }
    if a < e {
        // An unclosed single quote is ambiguous (apostrophe?): it stays narration.
        let open = mark.is_some_and(|m| m != Mark::Single);
        if !open && mark == Some(Mark::Single) {
            if let Some(prev) = out.last_mut().filter(|r| !r.dialogue && r.b == a) {
                prev.b = e;
                return out;
            }
        }
        out.push(Raw {
            a,
            b: e,
            dialogue: open,
            open_ended: open,
        });
    }
    out
}

fn trimmed(cs: &[C], a: usize, b: usize) -> Option<(usize, usize)> {
    let mut a = a;
    let mut b = b;
    while a < b && is_space(cs[a].ch) {
        a += 1;
    }
    while b > a && is_space(cs[b - 1].ch) {
        b -= 1;
    }
    (a < b).then_some((a, b))
}

fn text_of(cs: &[C], a: usize, b: usize) -> String {
    cs[a..b].iter().map(|c| c.ch).collect()
}

/// Normalised names per cast member, as token lists.
fn cast_tokens(cast: &[Vec<String>]) -> Vec<Vec<Vec<String>>> {
    cast.iter()
        .map(|names| {
            names
                .iter()
                .map(|n| {
                    normalize_str(n)
                        .split(' ')
                        .filter(|t| !t.is_empty())
                        .map(str::to_owned)
                        .collect::<Vec<_>>()
                })
                .filter(|t: &Vec<String>| !t.is_empty())
                .collect()
        })
        .collect()
}

/// Cast members named at token position `i` (longest name wins).
fn name_at(tokens: &[String], i: usize, cast: &[Vec<Vec<String>>]) -> Option<(usize, usize)> {
    let mut best: Option<(usize, usize)> = None;
    for (who, names) in cast.iter().enumerate() {
        for n in names {
            if i + n.len() <= tokens.len()
                && tokens[i..i + n.len()] == n[..]
                && best.is_none_or(|(_, l)| n.len() > l)
            {
                best = Some((who, n.len()));
            }
        }
    }
    best
}

fn tokens_of(s: &str) -> Vec<String> {
    normalize_str(s)
        .split(' ')
        .filter(|t| !t.is_empty())
        .map(str::to_owned)
        .collect()
}

/// A speech tag at the start of `after` (`said Mara`, `Mara said`) or the end of `before` (`Mara said,`).
fn tag_speaker(before: &str, after: &str, cast: &[Vec<Vec<String>>]) -> Option<usize> {
    let verb = |t: &str| SPEECH_VERBS.contains(&t);
    let a = tokens_of(after);
    let window = &a[..a.len().min(6)];
    for (i, word) in window.iter().enumerate() {
        if verb(word) {
            if let Some((who, _)) = name_at(&a, i + 1, cast) {
                return Some(who);
            }
            for j in (0..i).rev() {
                if let Some((who, len)) = name_at(&a, j, cast) {
                    if j + len == i {
                        return Some(who);
                    }
                }
            }
            break;
        }
    }
    // Only the clause that leads straight into the quote (`Mara said, “…”`).
    let clause = before.rsplit(['.', '!', '?']).next().unwrap_or("");
    let b = tokens_of(clause);
    if b.last().is_some_and(|t| verb(t)) && b.len() >= 2 {
        for j in (0..b.len() - 1).rev() {
            if let Some((who, len)) = name_at(&b, j, cast) {
                if j + len == b.len() - 1 {
                    return Some(who);
                }
            }
        }
    }
    None
}

/// Cast members named anywhere in `s`.
fn named(s: &str, cast: &[Vec<Vec<String>>]) -> Vec<usize> {
    let t = tokens_of(s);
    let mut out = Vec::new();
    let mut i = 0;
    while i < t.len() {
        if let Some((who, len)) = name_at(&t, i, cast) {
            if !out.contains(&who) {
                out.push(who);
            }
            i += len;
        } else {
            i += 1;
        }
    }
    out
}

/// Split `text` into narration and dialogue segments and attribute speakers.
/// `cast[i]` holds the names and aliases of cast member `i`.
pub fn script(text: &str, cast: &[Vec<String>]) -> Vec<Segment> {
    let cs = chars(text);
    let cast_t = cast_tokens(cast);
    // Lines (paragraphs for dialogue purposes): split at '\n'.
    let mut lines: Vec<(usize, usize)> = Vec::new();
    let mut s = 0;
    for (i, c) in cs.iter().enumerate() {
        if c.ch == '\n' {
            lines.push((s, i));
            s = i + 1;
        }
    }
    lines.push((s, cs.len()));

    let mut segs: Vec<Segment> = Vec::new();
    let mut continuing = false;
    let mut carry: Option<usize> = None; // speaker of an open multi-line quote
    let mut run: Vec<usize> = Vec::new(); // distinct speakers in the current dialogue run
    let mut last: Option<usize> = None; // speaker of the previous dialogue line in the run

    for &(ls, le) in &lines {
        if cs[ls..le].iter().all(|c| is_space(c.ch)) {
            continue; // blank lines don't break a run
        }
        let starts_with_quote = cs[ls..le]
            .iter()
            .find(|c| !is_space(c.ch))
            .is_some_and(|c| matches!(c.ch, '“' | '"'));
        let cont = continuing && starts_with_quote;
        let raws = split_line(&cs, ls, le, cont);
        let any_dialogue = raws.iter().any(|r| r.dialogue);
        if !any_dialogue {
            run.clear();
            last = None;
            carry = None;
        }
        // Attribute every dialogue span on the line.
        let mut speakers: Vec<Option<usize>> = vec![None; raws.len()];
        let narration_text: String = raws
            .iter()
            .filter(|r| !r.dialogue)
            .map(|r| text_of(&cs, r.a, r.b))
            .collect::<Vec<_>>()
            .join(" ");
        for (k, r) in raws.iter().enumerate() {
            if !r.dialogue {
                continue;
            }
            if k == 0 && cont {
                speakers[k] = carry;
                if speakers[k].is_some() {
                    continue;
                }
            }
            let before = if k > 0 && !raws[k - 1].dialogue {
                text_of(&cs, raws[k - 1].a, raws[k - 1].b)
            } else {
                String::new()
            };
            let after = if k + 1 < raws.len() && !raws[k + 1].dialogue {
                text_of(&cs, raws[k + 1].a, raws[k + 1].b)
            } else {
                String::new()
            };
            speakers[k] = tag_speaker(&before, &after, &cast_t);
        }
        let line_tag = speakers.iter().flatten().next().copied();
        let beat = {
            let n = named(&narration_text, &cast_t);
            (n.len() == 1).then(|| n[0])
        };
        let mut line_speaker = line_tag.or(beat);
        if line_speaker.is_none() && any_dialogue && run.len() == 2 {
            if let Some(l) = last {
                line_speaker = run.iter().copied().find(|&x| x != l);
            }
        }
        for (k, r) in raws.iter().enumerate() {
            if r.dialogue && speakers[k].is_none() {
                speakers[k] = line_speaker;
            }
        }
        if any_dialogue {
            if let Some(sp) = line_speaker {
                if !run.contains(&sp) {
                    run.push(sp);
                }
            }
            last = line_speaker.or(last);
        }
        continuing = raws.last().is_some_and(|r| r.open_ended);
        carry = if continuing {
            speakers.last().copied().flatten()
        } else {
            None
        };

        for (k, r) in raws.iter().enumerate() {
            if let Some((a, b)) = trimmed(&cs, r.a, r.b) {
                // Narration that is only punctuation (e.g. a lone comma) is not voiced.
                if !r.dialogue && !cs[a..b].iter().any(|c| is_word(c.ch)) {
                    continue;
                }
                let end = if b < cs.len() {
                    cs[b].at
                } else {
                    cs.last().map_or(0, |c| c.at + c.ch.len_utf16())
                };
                segs.push(Segment {
                    kind: if r.dialogue {
                        Kind::Dialogue
                    } else {
                        Kind::Narration
                    },
                    start: cs[a].at,
                    end,
                    speaker: if r.dialogue { speakers[k] } else { None },
                });
            }
        }
    }
    segs
}
