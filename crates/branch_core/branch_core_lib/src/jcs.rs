//! JSON serialisations that must match JavaScript byte for byte.
//!
//! * [`jcs`]: RFC 8785 JSON Canonicalization Scheme — keys sorted by UTF-16
//!   code units, no whitespace, ECMAScript number formatting (`ryu-js`). Used
//!   for record fingerprints, so a record hashes identically in Rust and in
//!   Branch (which may store unrounded doubles such as map pins).
//! * [`branch_canonical_json`]: Branch's own file format,
//!   `JSON.stringify(sortKeys(value), null, 2)`, reproduced exactly (including
//!   JavaScript's rule that integer-like keys enumerate first), so CBG can
//!   rewrite a Branch table file that Branch then accepts unchanged.
use serde_json::{Map, Number, Value};
use sha2::{Digest, Sha256};

use crate::CoreError;

const MAX_DEPTH: usize = 128;

/// ECMAScript `Number::toString` for a JSON number (always a finite double).
fn js_number(n: &Number, out: &mut String) {
    // Every JSON number is an IEEE-754 double in JavaScript; large integers
    // lose precision exactly as they would in Branch.
    let f = n.as_f64().unwrap_or(0.0);
    let mut buf = ryu_js::Buffer::new();
    out.push_str(buf.format_finite(f));
}

/// `JSON.stringify` string escaping (well-formed: Rust strings have no lone surrogates).
fn js_string(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0C}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn utf16_cmp(a: &str, b: &str) -> std::cmp::Ordering {
    a.encode_utf16().cmp(b.encode_utf16())
}

fn jcs_into(v: &Value, out: &mut String, depth: usize) -> Result<(), CoreError> {
    if depth > MAX_DEPTH {
        return Err(CoreError::TooDeep);
    }
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => js_number(n, out),
        Value::String(s) => js_string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                jcs_into(item, out, depth + 1)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort_by(|a, b| utf16_cmp(a, b));
            out.push('{');
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                js_string(k, out);
                out.push(':');
                jcs_into(&map[k.as_str()], out, depth + 1)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

/// RFC 8785 canonical JSON of `v`.
pub fn jcs(v: &Value) -> Result<Vec<u8>, CoreError> {
    let mut out = String::new();
    jcs_into(v, &mut out, 0)?;
    Ok(out.into_bytes())
}

/// Domain-separation prefix for record fingerprints.
pub const RECORD_DOMAIN: &[u8] = b"CBG-RECORD-v1\0";

/// `SHA-256("CBG-RECORD-v1\0" ‖ JCS(record))`.
pub fn record_fingerprint(record: &Value) -> Result<[u8; 32], CoreError> {
    Ok(Sha256::new()
        .chain_update(RECORD_DOMAIN)
        .chain_update(jcs(record)?)
        .finalize()
        .into())
}

/// JavaScript "array index" keys (`"0"`, `"42"`, < 2^32-1, canonical form)
/// enumerate before all other keys, in ascending numeric order.
fn array_index(k: &str) -> Option<u32> {
    if k.is_empty() || k.len() > 10 || !k.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    if k.len() > 1 && k.starts_with('0') {
        return None;
    }
    let n: u64 = k.parse().ok()?;
    (n < u32::MAX as u64).then_some(n as u32)
}

/// Key order of `JSON.stringify(sortKeys(obj))` in JavaScript.
fn js_key_order(map: &Map<String, Value>) -> Vec<&String> {
    let mut index: Vec<(u32, &String)> = Vec::new();
    let mut rest: Vec<&String> = Vec::new();
    for k in map.keys() {
        match array_index(k) {
            Some(n) => index.push((n, k)),
            None => rest.push(k),
        }
    }
    index.sort_by_key(|(n, _)| *n);
    rest.sort_by(|a, b| utf16_cmp(a, b));
    index.into_iter().map(|(_, k)| k).chain(rest).collect()
}

fn branch_into(v: &Value, out: &mut String, indent: usize, depth: usize) -> Result<(), CoreError> {
    if depth > MAX_DEPTH {
        return Err(CoreError::TooDeep);
    }
    let pad = |n: usize, out: &mut String| out.extend(std::iter::repeat_n(' ', n));
    match v {
        Value::Array(items) if items.is_empty() => out.push_str("[]"),
        Value::Array(items) => {
            out.push_str("[\n");
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(",\n");
                }
                pad(indent + 2, out);
                branch_into(item, out, indent + 2, depth + 1)?;
            }
            out.push('\n');
            pad(indent, out);
            out.push(']');
        }
        Value::Object(map) if map.is_empty() => out.push_str("{}"),
        Value::Object(map) => {
            out.push_str("{\n");
            for (i, k) in js_key_order(map).into_iter().enumerate() {
                if i > 0 {
                    out.push_str(",\n");
                }
                pad(indent + 2, out);
                js_string(k, out);
                out.push_str(": ");
                branch_into(&map[k.as_str()], out, indent + 2, depth + 1)?;
            }
            out.push('\n');
            pad(indent, out);
            out.push('}');
        }
        other => jcs_into(other, out, depth)?,
    }
    Ok(())
}

/// Branch's file serialisation: `JSON.stringify(sortKeys(value), null, 2)`.
pub fn branch_canonical_json(v: &Value) -> Result<Vec<u8>, CoreError> {
    let mut out = String::new();
    branch_into(v, &mut out, 0, 0)?;
    Ok(out.into_bytes())
}
