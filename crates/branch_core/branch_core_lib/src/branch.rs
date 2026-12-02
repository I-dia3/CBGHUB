//! Branch's `.branch` format (Branch `c0c8aaf`, Phases 08–11) as CBG sees it:
//! manifest facts, entity-table records, authorship residue, inspection, and
//! the work-for-hire strip.
use std::collections::BTreeMap;

use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::archive::archive_hash_from_digests;
use crate::jcs::{branch_canonical_json, record_fingerprint};
use crate::zipio::{read_zip, write_zip, ZipEntry, ZipError, ZipLimits};
use crate::CoreError;

/// Branch's bundle MIME type (the `mimetype` entry).
pub const BRANCH_MIME: &str = "application/vnd.branch.project+zip";
/// The directory CBG reserves inside `.branch` files.
pub const PROVENANCE_DIR: &str = "cbg-provenance/";
/// Where Branch stores the optional Writer Profile.
pub const WRITER_PROFILE: &str = "data/writer-profile.json";

/// Errors from reading Branch-format content.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum BranchError {
    /// The ZIP layer refused the archive.
    #[error(transparent)]
    Zip(#[from] ZipError),
    /// Not a Branch project (missing/foreign mimetype or manifest).
    #[error("not a Branch project: {0}")]
    NotBranch(String),
    /// Branch content that doesn't parse as expected.
    #[error("damaged Branch content: {0}")]
    Damaged(String),
    /// Lower-level core error.
    #[error(transparent)]
    Core(#[from] CoreError),
}

/// Facts from Branch's own `manifest.json`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BranchManifest {
    /// 1 = standalone story, 2 = universe bundle.
    pub format_version: i64,
    /// `story` | `universe`.
    pub kind: String,
    /// Record shapes: story 8/10/11, universe 9/11.
    pub schema_version: i64,
    /// Stable project id: `story_id`, or `universe_id` for universes.
    pub project_id: String,
    /// Per-save marker (new on every save).
    pub save_id: String,
    /// Branch version that wrote the file.
    pub app_version: String,
    /// Whether Branch's manifest carries a `creator_stamp_id` (reserved).
    pub has_creator_stamp_id: bool,
}

fn str_field<'a>(v: &'a Value, k: &str) -> Result<&'a str, BranchError> {
    v.get(k)
        .and_then(Value::as_str)
        .ok_or_else(|| BranchError::Damaged(format!("manifest.{k}")))
}

fn int_field(v: &Value, k: &str) -> Result<i64, BranchError> {
    v.get(k)
        .and_then(Value::as_i64)
        .ok_or_else(|| BranchError::Damaged(format!("manifest.{k}")))
}

/// Parse Branch's `manifest.json` bytes.
pub fn parse_branch_manifest(bytes: &[u8]) -> Result<BranchManifest, BranchError> {
    let v: Value = serde_json::from_slice(bytes)
        .map_err(|_| BranchError::Damaged("manifest.json is not JSON".into()))?;
    if v.get("format").and_then(Value::as_str) != Some("branch-project") {
        return Err(BranchError::NotBranch("manifest format".into()));
    }
    let kind = str_field(&v, "kind")?.to_owned();
    let project_id = match kind.as_str() {
        "universe" => v
            .get("universe_id")
            .and_then(Value::as_str)
            .unwrap_or(str_field(&v, "story_id")?)
            .to_owned(),
        "story" => str_field(&v, "story_id")?.to_owned(),
        other => return Err(BranchError::Damaged(format!("manifest.kind {other:?}"))),
    };
    Ok(BranchManifest {
        format_version: int_field(&v, "format_version")?,
        kind,
        schema_version: int_field(&v, "schema_version")?,
        project_id,
        save_id: str_field(&v, "save_id")?.to_owned(),
        app_version: str_field(&v, "app_version")?.to_owned(),
        has_creator_stamp_id: v.get("creator_stamp_id").is_some(),
    })
}

/// Entity-table files: `data/story.json`, `data/universe.json`, `stories/<id>.json`.
pub fn is_table_file(path: &str) -> bool {
    path == "data/story.json"
        || path == "data/universe.json"
        || (path.starts_with("stories/")
            && path.ends_with(".json")
            && !path["stories/".len()..].contains('/'))
}

/// Files that change on every Branch save and are compared record by record
/// instead of as whole files when detecting conflicts.
pub fn is_volatile_file(path: &str) -> bool {
    path == "manifest.json" || is_table_file(path)
}

/// One record of an entity table.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordFingerprint {
    /// `<source_path>#<table>/<record key>` (the key as it appears in the file).
    pub key: String,
    /// Table name.
    pub table: String,
    /// Record key in its table.
    pub record_key: String,
    /// `SHA-256("CBG-RECORD-v1\0" ‖ JCS(record))`.
    pub fingerprint: [u8; 32],
}

/// Decompose a table file into record fingerprints, sorted by key.
pub fn table_records(path: &str, bytes: &[u8]) -> Result<Vec<RecordFingerprint>, BranchError> {
    let v: Value = serde_json::from_slice(bytes)
        .map_err(|_| BranchError::Damaged(format!("{path} is not JSON")))?;
    let tables = v
        .get("tables")
        .and_then(Value::as_object)
        .ok_or_else(|| BranchError::Damaged(format!("{path}: tables")))?;
    let mut out = Vec::new();
    for (table, rows) in tables {
        let rows = rows
            .as_object()
            .ok_or_else(|| BranchError::Damaged(format!("{path}: {table} is not an object")))?;
        for (record_key, record) in rows {
            out.push(RecordFingerprint {
                key: format!("{path}#{table}/{record_key}"),
                table: table.clone(),
                record_key: record_key.clone(),
                fingerprint: record_fingerprint(record)?,
            });
        }
    }
    out.sort_by(|a, b| a.key.cmp(&b.key));
    Ok(out)
}

/// Story count for quota: 1 for a story; `stories/*.json` files for a universe (min 1).
pub fn story_count<P: AsRef<str>>(kind: &str, paths: &[P]) -> u32 {
    if kind != "universe" {
        return 1;
    }
    let n = paths
        .iter()
        .filter(|p| {
            let p = p.as_ref();
            p.starts_with("stories/") && is_table_file(p)
        })
        .count() as u32;
    n.max(1)
}

const AUTHOR_FIELDS: [&str; 2] = ["byline", "contact_block"];

/// Authorship residue in an unsigned file (spec §1.4), as human-readable items.
pub fn authorship_residue(entries: &[ZipEntry]) -> Result<Vec<String>, BranchError> {
    let mut out = Vec::new();
    for e in entries {
        if e.path == WRITER_PROFILE {
            out.push(WRITER_PROFILE.to_owned());
        } else if e.path == "manifest.json" {
            if parse_branch_manifest(&e.data)?.has_creator_stamp_id {
                out.push("manifest.json:creator_stamp_id".into());
            }
        } else if is_table_file(&e.path) {
            let v: Value = serde_json::from_slice(&e.data)
                .map_err(|_| BranchError::Damaged(format!("{} is not JSON", e.path)))?;
            if let Some(rows) = v
                .pointer("/tables/export_settings")
                .and_then(Value::as_object)
            {
                for (key, rec) in rows {
                    for f in AUTHOR_FIELDS {
                        if rec
                            .get(f)
                            .and_then(Value::as_str)
                            .is_some_and(|s| !s.trim().is_empty())
                        {
                            out.push(format!("{}#export_settings/{key}.{f}", e.path));
                        }
                    }
                }
            }
        }
    }
    out.sort();
    Ok(out)
}

/// One content entry as the sync server and verifier see it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EntryDigest {
    /// Path inside the archive.
    pub path: String,
    /// SHA-256 of the content.
    pub sha256: [u8; 32],
    /// Content length in bytes.
    pub size: u64,
}

/// Everything CBG derives from a `.branch` file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BranchInspection {
    /// Branch manifest facts.
    pub manifest: BranchManifest,
    /// Content entries (everything except `cbg-provenance/*`), sorted by path.
    pub entries: Vec<EntryDigest>,
    /// Entity records of every table file, sorted by key.
    pub records: Vec<RecordFingerprint>,
    /// Content root (= provenance `archive_hash`).
    pub content_root: [u8; 32],
    /// Quota units.
    pub story_count: u32,
    /// Whether `cbg-provenance/*` entries are present.
    pub has_provenance: bool,
    /// Authorship residue (§1.4).
    pub residue: Vec<String>,
}

/// Read and validate a `.branch` ZIP (mimetype + manifest), returning its entries.
pub fn read_branch(bytes: &[u8], limits: &ZipLimits) -> Result<Vec<ZipEntry>, BranchError> {
    let entries = read_zip(bytes, limits)?;
    let mime = entries
        .iter()
        .find(|e| e.path == "mimetype")
        .ok_or_else(|| BranchError::NotBranch("no mimetype entry".into()))?;
    if std::str::from_utf8(&mime.data).map(str::trim) != Ok(BRANCH_MIME) {
        return Err(BranchError::NotBranch("mimetype".into()));
    }
    if !entries.iter().any(|e| e.path == "manifest.json") {
        return Err(BranchError::NotBranch("no manifest.json".into()));
    }
    Ok(entries)
}

fn content_entries(entries: &[ZipEntry]) -> impl Iterator<Item = &ZipEntry> {
    entries
        .iter()
        .filter(|e| !e.path.starts_with(PROVENANCE_DIR))
}

/// Inspect an already-read archive.
pub fn inspect_entries(entries: &[ZipEntry]) -> Result<BranchInspection, BranchError> {
    let manifest_entry = entries
        .iter()
        .find(|e| e.path == "manifest.json")
        .ok_or_else(|| BranchError::NotBranch("no manifest.json".into()))?;
    let manifest = parse_branch_manifest(&manifest_entry.data)?;
    let mut digests: Vec<EntryDigest> = content_entries(entries)
        .map(|e| EntryDigest {
            path: e.path.clone(),
            sha256: Sha256::digest(&e.data).into(),
            size: e.data.len() as u64,
        })
        .collect();
    digests.sort_by(|a, b| a.path.cmp(&b.path));
    let pairs: Vec<(&str, [u8; 32])> = digests
        .iter()
        .map(|d| (d.path.as_str(), d.sha256))
        .collect();
    let content_root = archive_hash_from_digests(&pairs)?;
    let mut records = Vec::new();
    for e in content_entries(entries).filter(|e| is_table_file(&e.path)) {
        records.extend(table_records(&e.path, &e.data)?);
    }
    records.sort_by(|a, b| a.key.cmp(&b.key));
    let paths: Vec<&str> = digests.iter().map(|d| d.path.as_str()).collect();
    Ok(BranchInspection {
        story_count: story_count(&manifest.kind, &paths),
        has_provenance: entries.iter().any(|e| e.path.starts_with(PROVENANCE_DIR)),
        residue: authorship_residue(entries)?,
        manifest,
        entries: digests,
        records,
        content_root,
    })
}

/// Read + inspect a `.branch` file.
pub fn inspect_branch(bytes: &[u8], limits: &ZipLimits) -> Result<BranchInspection, BranchError> {
    inspect_entries(&read_branch(bytes, limits)?)
}

/// One action of the work-for-hire strip.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StripAction {
    /// Remove an entry.
    Remove(String),
    /// Blank an author field: `<path>#export_settings/<key>.<field>`.
    Blank(String),
}

fn hex(bytes: &[u8]) -> String {
    crate::to_hex(bytes)
}

/// Apply (or, with `apply = false`, only plan) the work-for-hire strip (§1.4).
fn strip(entries: &mut Vec<ZipEntry>, apply: bool) -> Result<Vec<StripAction>, BranchError> {
    let mut actions = Vec::new();
    let mut changed: BTreeMap<String, Option<Vec<u8>>> = BTreeMap::new();
    for e in entries.iter() {
        if e.path.starts_with(PROVENANCE_DIR) || e.path == WRITER_PROFILE {
            actions.push(StripAction::Remove(e.path.clone()));
            changed.insert(e.path.clone(), None);
        } else if is_table_file(&e.path) {
            let mut v: Value = serde_json::from_slice(&e.data)
                .map_err(|_| BranchError::Damaged(format!("{} is not JSON", e.path)))?;
            let mut touched = false;
            if let Some(rows) = v
                .pointer_mut("/tables/export_settings")
                .and_then(Value::as_object_mut)
            {
                for (key, rec) in rows.iter_mut() {
                    for f in AUTHOR_FIELDS {
                        if let Some(Value::String(s)) = rec.get_mut(f) {
                            if !s.is_empty() {
                                s.clear();
                                touched = true;
                                actions.push(StripAction::Blank(format!(
                                    "{}#export_settings/{key}.{f}",
                                    e.path
                                )));
                            }
                        }
                    }
                }
            }
            if touched {
                changed.insert(e.path.clone(), Some(branch_canonical_json(&v)?));
            }
        }
    }
    if !apply || changed.is_empty() {
        return Ok(actions);
    }
    // Rewrite Branch's manifest entries so Branch's own checksum check passes.
    let mpos = entries
        .iter()
        .position(|e| e.path == "manifest.json")
        .ok_or_else(|| BranchError::NotBranch("no manifest.json".into()))?;
    let mut manifest: Value = serde_json::from_slice(&entries[mpos].data)
        .map_err(|_| BranchError::Damaged("manifest.json".into()))?;
    if let Some(listed) = manifest.get_mut("entries").and_then(Value::as_object_mut) {
        for (path, new) in &changed {
            match new {
                None => {
                    listed.remove(path);
                }
                Some(bytes) => {
                    listed.insert(
                        path.clone(),
                        serde_json::json!({"bytes": bytes.len(), "sha256": hex(&Sha256::digest(bytes))}),
                    );
                }
            }
        }
    }
    let manifest_bytes = branch_canonical_json(&manifest)?;
    entries.retain(|e| !matches!(changed.get(&e.path), Some(None)));
    for e in entries.iter_mut() {
        if let Some(Some(bytes)) = changed.get(&e.path) {
            e.data = bytes.clone();
        } else if e.path == "manifest.json" {
            e.data = manifest_bytes.clone();
        }
    }
    Ok(actions)
}

/// The actions [`strip_for_work_for_hire`] would apply.
pub fn unsigned_strip_plan(
    bytes: &[u8],
    limits: &ZipLimits,
) -> Result<Vec<StripAction>, BranchError> {
    let mut entries = read_branch(bytes, limits)?;
    strip(&mut entries, false)
}

/// Produce the work-for-hire export: no provenance, no writer profile, blank
/// byline/contact. Branch opens the result (its manifest checksums are updated).
pub fn strip_for_work_for_hire(bytes: &[u8], limits: &ZipLimits) -> Result<Vec<u8>, BranchError> {
    let mut entries = read_branch(bytes, limits)?;
    strip(&mut entries, true)?;
    Ok(write_zip(&entries)?)
}
