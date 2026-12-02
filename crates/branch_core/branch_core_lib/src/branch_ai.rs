//! Ports of Branch's Phase 10/11 AI rules (Branch `c0c8aaf`), so the CBG
//! gateway filters exactly as Branch does. Validated by vectors generated
//! from Branch's own TypeScript (`test-vectors/branch-ai.json`).
//!
//! * `normalize`: `s.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim()`
//! * `hash`: 64-bit FNV-1a in two 32-bit lanes over **UTF-16 code units**
//!   (`Math.imul` semantics), as 16 hex chars
//! * rejection fingerprints: `u|type|id|field|norm(value)`, `c|type|norm(name)`, `i|norm(text)`
//! * `contains_verbatim`: the model-Finding quote rule — `q.trim()`, at least
//!   8 UTF-16 code units, exact substring of the scene prose.
use serde_json::Value;
use unicode_general_category::{get_general_category, GeneralCategory as G};

fn is_letter_or_number(c: char) -> bool {
    matches!(
        get_general_category(c),
        G::UppercaseLetter
            | G::LowercaseLetter
            | G::TitlecaseLetter
            | G::ModifierLetter
            | G::OtherLetter
            | G::DecimalNumber
            | G::LetterNumber
            | G::OtherNumber
    )
}

/// JavaScript `String.prototype.trim` whitespace (WhiteSpace + LineTerminator).
fn is_js_space(c: char) -> bool {
    matches!(
        c,
        '\u{9}'
            | '\u{A}'
            | '\u{B}'
            | '\u{C}'
            | '\u{D}'
            | '\u{20}'
            | '\u{A0}'
            | '\u{1680}'
            | '\u{2000}'
            ..='\u{200A}'
                | '\u{2028}'
                | '\u{2029}'
                | '\u{202F}'
                | '\u{205F}'
                | '\u{3000}'
                | '\u{FEFF}'
    )
}

/// JavaScript `trim()`.
pub fn js_trim(s: &str) -> &str {
    s.trim_matches(is_js_space)
}

/// Branch `normalize` for a string.
pub fn normalize_str(s: &str) -> String {
    let lower = s.to_lowercase();
    let mut out = String::with_capacity(lower.len());
    let mut in_gap = false;
    for c in lower.chars() {
        if is_letter_or_number(c) {
            if in_gap && !out.is_empty() {
                out.push(' ');
            }
            in_gap = false;
            out.push(c);
        } else {
            in_gap = true;
        }
    }
    out
}

/// `JSON.stringify` of a JSON value (key order as given; ECMAScript numbers).
fn js_stringify(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(_) | Value::String(_) => out.push_str(
            std::str::from_utf8(&crate::jcs::jcs(v).unwrap_or_default()).unwrap_or_default(),
        ),
        Value::Array(items) => {
            out.push('[');
            for (i, x) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                js_stringify(x, out);
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            for (i, (k, x)) in map.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                js_stringify(&Value::String(k.clone()), out);
                out.push(':');
                js_stringify(x, out);
            }
            out.push('}');
        }
    }
}

/// Branch `normalize(v)` for any JSON value: strings as-is, everything else
/// via `JSON.stringify(v ?? '')` (so `null` → `""` → empty).
pub fn normalize_value(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => normalize_str(s),
        Some(other) => {
            let mut s = String::new();
            js_stringify(other, &mut s);
            normalize_str(&s)
        }
    }
}

/// Branch `hash`: dual-lane FNV-1a over UTF-16 code units → 16 hex chars.
pub fn branch_hash(text: &str) -> String {
    let mut a: u32 = 0x811c_9dc5;
    let mut b: u32 = 0x0100_0193 ^ 0x5bd1_e995;
    for unit in text.encode_utf16() {
        let c = u32::from(unit);
        a = (a ^ c).wrapping_mul(0x0100_0193);
        b = (b ^ c).wrapping_mul(0x5bd1_e995);
    }
    format!("{a:08x}{b:08x}")
}

/// Fingerprint of a proposed field value (`update` Proposals).
pub fn field_fingerprint(
    entity_type: &str,
    entity_id: Option<&str>,
    field: &str,
    value: Option<&Value>,
) -> String {
    branch_hash(&format!(
        "u|{entity_type}|{}|{field}|{}",
        entity_id.unwrap_or(""),
        normalize_value(value)
    ))
}

/// Fingerprint of a proposed new record (`create` Proposals), by name.
pub fn create_fingerprint(entity_type: &str, name: &str) -> String {
    branch_hash(&format!("c|{entity_type}|{}", normalize_str(name)))
}

/// Fingerprint of a Suggested Idea.
pub fn idea_fingerprint(text: &str) -> String {
    branch_hash(&format!("i|{}", normalize_str(text)))
}

/// The model-Finding quote rule: trimmed quote of ≥ 8 UTF-16 units found verbatim.
pub fn contains_verbatim(prose: &str, quote: &str) -> bool {
    let q = js_trim(quote);
    q.encode_utf16().count() >= 8 && prose.contains(q)
}
