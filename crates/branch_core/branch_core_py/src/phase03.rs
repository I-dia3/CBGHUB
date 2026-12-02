//! Phase 03 bindings: scene chunking (UTF-16 offsets) and the Branch AI ports
//! (normalize, hash, rejection fingerprints, verbatim quote rule).
use branch_core_lib::{branch_ai, dialogue, rag};
use pyo3::prelude::*;

use crate::err;

/// Scene chunks as `(index, start, end)` tuples, offsets in UTF-16 code units.
#[pyfunction]
fn chunk_scene(text: &str) -> Vec<(u32, usize, usize)> {
    rag::chunk_scene(text)
        .into_iter()
        .map(|c| (c.index, c.start, c.end))
        .collect()
}

/// `text.slice(start, end)` with JavaScript (UTF-16) offsets.
#[pyfunction]
fn utf16_slice(text: &str, start: usize, end: usize) -> String {
    rag::utf16_slice(text, start, end)
}

/// Length of `text` in UTF-16 code units (JavaScript `length`).
#[pyfunction]
fn utf16_len(text: &str) -> usize {
    text.encode_utf16().count()
}

fn parse_value(value_json: Option<&str>) -> PyResult<Option<serde_json::Value>> {
    value_json
        .map(|t| serde_json::from_str(t).map_err(|e| err(format!("invalid JSON: {e}"))))
        .transpose()
}

/// Branch `normalize` of a JSON value (`None` = JavaScript `undefined`).
#[pyfunction]
#[pyo3(signature = (value_json))]
fn branch_normalize(value_json: Option<&str>) -> PyResult<String> {
    Ok(branch_ai::normalize_value(
        parse_value(value_json)?.as_ref(),
    ))
}

/// Branch `hash` (dual-lane FNV-1a over UTF-16 code units), 16 hex chars.
#[pyfunction]
fn branch_hash(text: &str) -> String {
    branch_ai::branch_hash(text)
}

/// Rejection fingerprint of an `update` proposal; `value_json=None` is `undefined`.
#[pyfunction]
#[pyo3(signature = (entity_type, entity_id, field, value_json))]
fn field_fingerprint(
    entity_type: &str,
    entity_id: Option<&str>,
    field: &str,
    value_json: Option<&str>,
) -> PyResult<String> {
    Ok(branch_ai::field_fingerprint(
        entity_type,
        entity_id,
        field,
        parse_value(value_json)?.as_ref(),
    ))
}

/// Rejection fingerprint of a `create` proposal.
#[pyfunction]
fn create_fingerprint(entity_type: &str, name: &str) -> String {
    branch_ai::create_fingerprint(entity_type, name)
}

/// Rejection fingerprint of a Suggested Idea.
#[pyfunction]
fn idea_fingerprint(text: &str) -> String {
    branch_ai::idea_fingerprint(text)
}

/// Branch's model-Finding quote rule (trim, ≥ 8 UTF-16 units, exact substring).
#[pyfunction]
fn contains_verbatim(prose: &str, quote: &str) -> bool {
    branch_ai::contains_verbatim(prose, quote)
}

/// JavaScript `String.prototype.trim`.
#[pyfunction]
fn js_trim(text: &str) -> String {
    branch_ai::js_trim(text).to_string()
}

/// Phase 04: narration/dialogue segments `(kind, start, end, speaker)` with UTF-16
/// offsets; `cast[i]` = names and aliases of cast member `i`.
#[pyfunction]
fn dialogue_script(
    text: &str,
    cast: Vec<Vec<String>>,
) -> Vec<(&'static str, usize, usize, Option<usize>)> {
    dialogue::script(text, &cast)
        .into_iter()
        .map(|s| {
            let kind = if s.kind == dialogue::Kind::Dialogue {
                "dialogue"
            } else {
                "narration"
            };
            (kind, s.start, s.end, s.speaker)
        })
        .collect()
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("CHUNK_TARGET", rag::TARGET)?;
    m.add("CHUNK_MIN", rag::MIN)?;
    m.add("CHUNK_MAX", rag::MAX)?;
    m.add_function(wrap_pyfunction!(chunk_scene, m)?)?;
    m.add_function(wrap_pyfunction!(utf16_slice, m)?)?;
    m.add_function(wrap_pyfunction!(utf16_len, m)?)?;
    m.add_function(wrap_pyfunction!(branch_normalize, m)?)?;
    m.add_function(wrap_pyfunction!(branch_hash, m)?)?;
    m.add_function(wrap_pyfunction!(field_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(create_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(idea_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(contains_verbatim, m)?)?;
    m.add_function(wrap_pyfunction!(js_trim, m)?)?;
    m.add_function(wrap_pyfunction!(dialogue_script, m)?)?;
    Ok(())
}
