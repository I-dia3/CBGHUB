//! Canonical JSON for signed manifests: sorted keys (UTF-8 byte order), no
//! whitespace, UTF-8, integers only (floats rejected), bounded depth.
use serde_json::Value;

use crate::CoreError;

const MAX_DEPTH: usize = 64;

fn check(v: &Value, depth: usize) -> Result<(), CoreError> {
    if depth > MAX_DEPTH {
        return Err(CoreError::TooDeep);
    }
    match v {
        Value::Number(n) if !(n.is_i64() || n.is_u64()) => Err(CoreError::FloatNotAllowed),
        Value::Array(items) => items.iter().try_for_each(|i| check(i, depth + 1)),
        Value::Object(map) => map.values().try_for_each(|i| check(i, depth + 1)),
        _ => Ok(()),
    }
}

/// Serialise `v` canonically. `serde_json::Map` is a `BTreeMap` (the
/// `preserve_order` feature is never enabled in this workspace), so keys are
/// emitted in byte order regardless of input order.
pub fn canonical_json(v: &Value) -> Result<Vec<u8>, CoreError> {
    check(v, 0)?;
    Ok(serde_json::to_vec(v).expect("serde_json::Value always serialises"))
}
