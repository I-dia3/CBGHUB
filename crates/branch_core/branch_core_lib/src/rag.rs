//! Deterministic, paragraph-aligned scene chunking for semantic retrieval.
//!
//! Offsets are **UTF-16 code units** (JavaScript string indices), so Branch
//! can highlight `text.slice(start, end)` directly. A chunk always spans whole
//! paragraphs of the original text (including the blank lines between them),
//! except when one paragraph exceeds `MAX`, which is split at sentence
//! boundaries, then at whitespace — never inside a word or a surrogate pair.

/// Preferred chunk size (UTF-16 units).
pub const TARGET: usize = 1400;
/// Chunks smaller than this keep absorbing the next paragraph.
pub const MIN: usize = 400;
/// Hard upper bound per chunk.
pub const MAX: usize = 2400;

/// `[start, end)` in UTF-16 code units of the scene text.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Chunk {
    /// Chunk number within the scene.
    pub index: u32,
    /// Start offset (UTF-16 units).
    pub start: usize,
    /// End offset, exclusive (UTF-16 units).
    pub end: usize,
}

fn units(text: &str) -> Vec<u16> {
    text.encode_utf16().collect()
}

fn is_ws(u: u16) -> bool {
    matches!(u, 0x20 | 0x09 | 0x0A | 0x0D | 0x0B | 0x0C | 0xA0 | 0x3000)
        || (0x2000..=0x200A).contains(&u)
}

fn is_blank(line: &[u16]) -> bool {
    line.iter().all(|u| is_ws(*u))
}

/// Paragraph spans: runs of non-blank lines, trimmed of surrounding whitespace.
fn paragraphs(t: &[u16]) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut line_start = 0;
    let mut para: Option<(usize, usize)> = None;
    let mut i = 0;
    while i <= t.len() {
        if i == t.len() || t[i] == 0x0A {
            let line = &t[line_start..i];
            if is_blank(line) {
                if let Some(p) = para.take() {
                    out.push(p);
                }
            } else {
                let s = line_start + line.iter().position(|u| !is_ws(*u)).unwrap_or(0);
                let e = line_start + line.iter().rposition(|u| !is_ws(*u)).map_or(0, |p| p + 1);
                para = Some(match para {
                    Some((ps, _)) => (ps, e),
                    None => (s, e),
                });
            }
            line_start = i + 1;
        }
        i += 1;
    }
    if let Some(p) = para {
        out.push(p);
    }
    out
}

fn safe_cut(t: &[u16], mut at: usize) -> usize {
    // Never cut between a high and a low surrogate.
    if at > 0 && at < t.len() && (0xDC00..=0xDFFF).contains(&t[at]) {
        at -= 1;
    }
    at
}

/// Split one oversized span into pieces ≤ MAX at sentence ends, else whitespace.
fn split_long(t: &[u16], (s, e): (usize, usize)) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut start = s;
    while e - start > MAX {
        let window_end = start + MAX;
        let terminal = |u: u16| matches!(u, 0x2E | 0x21 | 0x3F | 0x2026);
        let closer = |u: u16| matches!(u, 0x22 | 0x27 | 0x201D | 0x2019 | 0x29);
        let ends_sentence = |i: usize| {
            if i >= e || !is_ws(t[i]) {
                return false;
            }
            let c = t[i - 1];
            terminal(c) || (closer(c) && i >= start + 2 && terminal(t[i - 2]))
        };
        let cut = (start + MIN..=window_end)
            .rev()
            .find(|&i| ends_sentence(i))
            .or_else(|| {
                (start + 1..=window_end)
                    .rev()
                    .find(|&i| i < e && is_ws(t[i]))
            })
            .unwrap_or_else(|| safe_cut(t, window_end));
        let cut = cut.max(start + 1);
        out.push((start, cut));
        start = cut;
        while start < e && is_ws(t[start]) {
            start += 1;
        }
    }
    if start < e {
        out.push((start, e));
    }
    out
}

/// Chunk a scene's text. Identical text always yields identical chunks.
pub fn chunk_scene(text: &str) -> Vec<Chunk> {
    let t = units(text);
    let mut spans: Vec<(usize, usize)> = Vec::new();
    for p in paragraphs(&t) {
        if p.1 - p.0 > MAX {
            spans.extend(split_long(&t, p));
        } else {
            spans.push(p);
        }
    }
    let mut chunks = Vec::new();
    let mut i = 0;
    let mut overlapped = false;
    while i < spans.len() {
        let start = spans[i].0;
        let mut j = i;
        while j + 1 < spans.len() {
            let len_now = spans[j].1 - start;
            let len_next = spans[j + 1].1 - start;
            // A chunk that starts on the overlap paragraph always takes the
            // next one too (guaranteed to fit), so it is never a repeat.
            let must_extend = overlapped && j == i;
            if len_next > MAX || (!must_extend && len_now >= MIN && len_next > TARGET) {
                break;
            }
            j += 1;
        }
        chunks.push(Chunk {
            index: chunks.len() as u32,
            start,
            end: spans[j].1,
        });
        if j + 1 >= spans.len() {
            break;
        }
        // One-paragraph overlap: the next chunk re-starts at this chunk's last
        // paragraph, when this chunk had more than one and the overlap still
        // leaves room for the following paragraph (else it would be a repeat).
        overlapped = j > i && spans[j + 1].1 - spans[j].0 <= MAX;
        i = if overlapped { j } else { j + 1 };
    }
    chunks
}

/// `text.slice(start, end)` with UTF-16 offsets (lossy only for invalid ranges).
pub fn utf16_slice(text: &str, start: usize, end: usize) -> String {
    let t = units(text);
    let end = end.min(t.len());
    let start = start.min(end);
    String::from_utf16_lossy(&t[start..end])
}
