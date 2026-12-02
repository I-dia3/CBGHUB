//! `branch_core_wasm`: `branch_core_lib` for Branch web.
//!
//! Every function takes/returns bytes or JSON strings (parse with
//! `JSON.parse`), so the JS surface stays tiny and the logic stays in Rust.
//! Build: `cargo build -p branch_core_wasm --target wasm32-unknown-unknown
//! --release && wasm-bindgen --target web …` (see `just wasm`).
#![forbid(unsafe_code)]

use branch_core_lib as core;
use core::branch::{self, BranchInspection};
use core::provenance::{self, ProvenanceFacts, SignedProvenance};
use core::stamp_cert::AuthorityKey;
use core::tree::{self, Classification, Side, Tree};
use core::zipio::ZipLimits;
use serde_json::{json, Value};
use wasm_bindgen::prelude::*;

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

fn unhex32(s: &str) -> Result<[u8; 32], JsError> {
    if s.len() != 64 {
        return Err(JsError::new("expected 64 hex chars"));
    }
    let mut out = [0u8; 32];
    for (i, c) in s.as_bytes().chunks(2).enumerate() {
        out[i] = u8::from_str_radix(std::str::from_utf8(c).map_err(|_| JsError::new("hex"))?, 16)
            .map_err(|_| JsError::new("hex"))?;
    }
    Ok(out)
}

fn js_err(e: impl std::fmt::Display) -> JsError {
    JsError::new(&e.to_string())
}

fn parse(text: &str) -> Result<Value, JsError> {
    serde_json::from_str(text).map_err(js_err)
}

fn inspection_json(i: &BranchInspection) -> Value {
    json!({
        "manifest": {
            "format_version": i.manifest.format_version,
            "kind": i.manifest.kind,
            "schema_version": i.manifest.schema_version,
            "project_id": i.manifest.project_id,
            "save_id": i.manifest.save_id,
            "app_version": i.manifest.app_version,
        },
        "entries": i.entries.iter().map(|e| json!({"path": e.path, "sha256": hex(&e.sha256), "size": e.size})).collect::<Vec<_>>(),
        "records": i.records.iter().map(|r| json!({"key": r.key, "fingerprint": hex(&r.fingerprint)})).collect::<Vec<_>>(),
        "content_root": hex(&i.content_root),
        "story_count": i.story_count,
        "has_provenance": i.has_provenance,
        "residue": i.residue,
    })
}

/// Inspect a `.branch` file → JSON (entries, records, content root, residue).
#[wasm_bindgen(js_name = inspectBranch)]
pub fn inspect_branch(bytes: &[u8]) -> Result<String, JsError> {
    let i = branch::inspect_branch(bytes, &ZipLimits::default()).map_err(js_err)?;
    Ok(inspection_json(&i).to_string())
}

fn authorities(json_text: &str) -> Result<Vec<AuthorityKey>, JsError> {
    // `[{"kid": "...", "public_key": "<64 hex>"}]` (the well-known key list, hex-encoded)
    let v = parse(json_text)?;
    v.as_array()
        .ok_or_else(|| JsError::new("authority keys must be an array"))?
        .iter()
        .map(|k| {
            Ok(AuthorityKey {
                kid: k["kid"].as_str().unwrap_or_default().to_owned(),
                public_key: unhex32(k["public_key"].as_str().unwrap_or_default())?,
            })
        })
        .collect()
}

fn facts_json(f: &ProvenanceFacts) -> Value {
    json!({
        "creator_stamp_id": f.creator_stamp_id, "stamp_key": f.stamp_key, "pen_name": f.pen_name,
        "signed_at": f.signed_at, "project_id": f.project_id, "kind": f.kind, "save_id": f.save_id,
        "archive_hash": hex(&f.archive_hash), "entry_count": f.entry_count,
        "format_version": f.format_version, "schema_version": f.schema_version,
        "app_id": f.app_id, "app_version": f.app_version,
    })
}

/// Verify offline → JSON `{status, facts, authority_kid, content_root, residue, detail}`.
/// `status` ∈ signed_valid | signed_tampered | signed_invalid | unsigned | unsigned_claim | unreadable.
#[wasm_bindgen(js_name = verifyBranchFile)]
pub fn verify_branch_file(bytes: &[u8], authority_keys_json: &str) -> Result<String, JsError> {
    let r = provenance::verify_branch_file(
        bytes,
        &authorities(authority_keys_json)?,
        &ZipLimits::default(),
    );
    Ok(json!({
        "status": r.status.as_str(),
        "facts": r.facts.as_ref().map(facts_json),
        "authority_kid": r.authority_kid,
        "content_root": r.content_root.map(|c| hex(&c)),
        "residue": r.residue,
        "detail": r.detail,
    })
    .to_string())
}

/// The work-for-hire export.
#[wasm_bindgen(js_name = stripForWorkForHire)]
pub fn strip_for_work_for_hire(bytes: &[u8]) -> Result<Vec<u8>, JsError> {
    branch::strip_for_work_for_hire(bytes, &ZipLimits::default()).map_err(js_err)
}

/// Write the server-issued provenance block into a `.branch` file.
#[wasm_bindgen(js_name = attachProvenance)]
pub fn attach_provenance(
    bytes: &[u8],
    manifest_bytes: &[u8],
    signature_bytes: &[u8],
) -> Result<Vec<u8>, JsError> {
    let signed = SignedProvenance {
        manifest_bytes: manifest_bytes.to_vec(),
        signature_bytes: signature_bytes.to_vec(),
    };
    provenance::attach_provenance(bytes, &signed, &ZipLimits::default()).map_err(js_err)
}

/// RFC 8785 canonical JSON.
#[wasm_bindgen]
pub fn jcs(json_text: &str) -> Result<String, JsError> {
    let bytes = core::jcs::jcs(&parse(json_text)?).map_err(js_err)?;
    String::from_utf8(bytes).map_err(js_err)
}

/// Record fingerprint (hex).
#[wasm_bindgen(js_name = recordFingerprint)]
pub fn record_fingerprint(json_text: &str) -> Result<String, JsError> {
    Ok(hex(
        &core::jcs::record_fingerprint(&parse(json_text)?).map_err(js_err)?
    ))
}

fn tree(json_text: &str) -> Result<Tree, JsError> {
    let v = parse(json_text)?;
    let take = |k: &str| -> Result<_, JsError> {
        v.get(k)
            .and_then(Value::as_object)
            .map(|m| {
                m.iter()
                    .map(|(p, h)| Ok((p.clone(), unhex32(h.as_str().unwrap_or_default())?)))
                    .collect()
            })
            .unwrap_or_else(|| Ok(Default::default()))
    };
    Ok(Tree {
        files: take("files")?,
        records: take("records")?,
    })
}

fn side(s: Side) -> Value {
    s.map(|h| Value::String(hex(&h))).unwrap_or(Value::Null)
}

/// Classify a stale push like the server does → `{result, theirs, conflicts}`.
#[wasm_bindgen(js_name = classifyTrees)]
pub fn classify_trees(base: &str, ours: &str, theirs: &str) -> Result<String, JsError> {
    let changes = |m: &std::collections::BTreeMap<String, (Side, Side)>| {
        m.iter()
            .map(|(k, (a, b))| json!({"key": k, "from": side(*a), "to": side(*b)}))
            .collect::<Vec<_>>()
    };
    let out = match tree::classify(&tree(base)?, &tree(ours)?, &tree(theirs)?) {
        Classification::StaleBase { theirs } => {
            json!({"result": "stale_base", "theirs": changes(&theirs), "conflicts": []})
        }
        Classification::Conflict { theirs, conflicts } => json!({
            "result": "conflict",
            "theirs": changes(&theirs),
            "conflicts": conflicts.iter().map(|c| json!({"key": c.key, "base": side(c.base), "ours": side(c.ours), "theirs": side(c.theirs)})).collect::<Vec<_>>(),
        }),
    };
    Ok(out.to_string())
}

/// Device id hash (desktop parity; useful for tests).
#[wasm_bindgen(js_name = deriveDeviceIdHash)]
pub fn derive_device_id_hash(app_id: &str, machine_id: &str) -> Result<String, JsError> {
    core::derive_device_id_hash(app_id, machine_id).map_err(js_err)
}

/// Verify a license lease → JSON `{status, claims}` (`now` in Unix seconds).
#[wasm_bindgen(js_name = verifyDeviceLicenseLease)]
pub fn verify_device_license_lease(
    token: &str,
    device_id_hash: &str,
    server_public_key_hex: &str,
    now_unix: f64,
    expected_app_id: Option<String>,
) -> Result<String, JsError> {
    let pk = unhex32(server_public_key_hex)?;
    let v = core::verify_device_license_lease(
        token,
        device_id_hash,
        &pk,
        now_unix.floor() as i64,
        expected_app_id.as_deref(),
    );
    let claims = v.claims.map(|c| {
        json!({
            "kid": c.kid, "jti": c.jti, "user_id": c.user_id, "app_id": c.app_id,
            "device_id_hash": c.device_id_hash, "account_status": c.account_status.as_str(),
            "subscription_status": c.subscription_status.as_str(),
            "issued_at": c.issued_at, "lease_expires_at": c.lease_expires_at,
        })
    });
    Ok(json!({"status": v.status.as_str(), "claims": claims}).to_string())
}

// ------------------------------------------------------------- Phase 03 ---

/// Scene chunks → JSON `[[index, start, end], …]`, offsets in UTF-16 code
/// units, so `text.slice(start, end)` in JavaScript is the chunk.
#[wasm_bindgen(js_name = chunkScene)]
pub fn chunk_scene(text: &str) -> String {
    let chunks: Vec<Value> = core::rag::chunk_scene(text)
        .iter()
        .map(|c| json!([c.index, c.start, c.end]))
        .collect();
    Value::Array(chunks).to_string()
}

fn opt_value(value_json: Option<String>) -> Result<Option<Value>, JsError> {
    value_json.as_deref().map(parse).transpose()
}

/// Branch `normalize` of a JSON value (`undefined` → `""`).
#[wasm_bindgen(js_name = branchNormalize)]
pub fn branch_normalize(value_json: Option<String>) -> Result<String, JsError> {
    Ok(core::branch_ai::normalize_value(
        opt_value(value_json)?.as_ref(),
    ))
}

/// Branch `hash` (16 hex chars).
#[wasm_bindgen(js_name = branchHash)]
pub fn branch_hash(text: &str) -> String {
    core::branch_ai::branch_hash(text)
}

/// Rejection fingerprint of an `update` proposal (`value_json` undefined = `undefined`).
#[wasm_bindgen(js_name = fieldFingerprint)]
pub fn field_fingerprint(
    entity_type: &str,
    entity_id: Option<String>,
    field: &str,
    value_json: Option<String>,
) -> Result<String, JsError> {
    Ok(core::branch_ai::field_fingerprint(
        entity_type,
        entity_id.as_deref(),
        field,
        opt_value(value_json)?.as_ref(),
    ))
}

/// Rejection fingerprint of a `create` proposal.
#[wasm_bindgen(js_name = createFingerprint)]
pub fn create_fingerprint(entity_type: &str, name: &str) -> String {
    core::branch_ai::create_fingerprint(entity_type, name)
}

/// Rejection fingerprint of a Suggested Idea.
#[wasm_bindgen(js_name = ideaFingerprint)]
pub fn idea_fingerprint(text: &str) -> String {
    core::branch_ai::idea_fingerprint(text)
}

/// Branch's model-Finding quote rule.
#[wasm_bindgen(js_name = containsVerbatim)]
pub fn contains_verbatim(prose: &str, quote: &str) -> bool {
    core::branch_ai::contains_verbatim(prose, quote)
}

// ------------------------------------------------------------- Phase 04 ---

/// Narration / dialogue segments → JSON `[[kind, start, end, speaker|null], …]`
/// (UTF-16 offsets). `cast_json` = `[["Mara Vell", "Mara"], ["Tobin"], …]`.
#[wasm_bindgen(js_name = dialogueScript)]
pub fn dialogue_script(text: &str, cast_json: &str) -> Result<String, JsError> {
    let cast: Vec<Vec<String>> = serde_json::from_str(cast_json).map_err(js_err)?;
    let segs: Vec<Value> = core::dialogue::script(text, &cast)
        .iter()
        .map(|s| {
            let kind = if s.kind == core::dialogue::Kind::Dialogue {
                "dialogue"
            } else {
                "narration"
            };
            json!([kind, s.start, s.end, s.speaker])
        })
        .collect();
    Ok(Value::Array(segs).to_string())
}
