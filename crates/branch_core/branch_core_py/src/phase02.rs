//! Phase 02 bindings: `.branch` inspection, JCS/records, key certificates,
//! provenance sign/attach/verify, work-for-hire strip, tree classification.
use std::collections::BTreeMap;

use branch_core_lib as core;
use core::branch::{self, BranchInspection, RecordFingerprint};
use core::provenance::{self, ProvenanceFacts, SignedProvenance};
use core::stamp_cert::{self, AuthorityKey, StampKeyCertificate};
use core::tree::{self, Classification, Side, Tree};
use core::zipio::ZipLimits;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};

use crate::{err, seed32};

fn limits() -> ZipLimits {
    ZipLimits::default()
}

fn b<'py>(py: Python<'py>, data: &[u8]) -> Bound<'py, PyBytes> {
    PyBytes::new(py, data)
}

fn h32(what: &str, v: &[u8]) -> PyResult<[u8; 32]> {
    <[u8; 32]>::try_from(v).map_err(|_| err(format!("{what} must be 32 bytes")))
}

fn manifest_dict<'py>(py: Python<'py>, m: &branch::BranchManifest) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("format_version", m.format_version)?;
    d.set_item("kind", &m.kind)?;
    d.set_item("schema_version", m.schema_version)?;
    d.set_item("project_id", &m.project_id)?;
    d.set_item("save_id", &m.save_id)?;
    d.set_item("app_version", &m.app_version)?;
    d.set_item("has_creator_stamp_id", m.has_creator_stamp_id)?;
    Ok(d)
}

fn records_list<'py>(py: Python<'py>, recs: &[RecordFingerprint]) -> PyResult<Bound<'py, PyList>> {
    let l = PyList::empty(py);
    for r in recs {
        let d = PyDict::new(py);
        d.set_item("key", &r.key)?;
        d.set_item("table", &r.table)?;
        d.set_item("record_key", &r.record_key)?;
        d.set_item("fingerprint", b(py, &r.fingerprint))?;
        l.append(d)?;
    }
    Ok(l)
}

fn inspection_dict<'py>(py: Python<'py>, i: &BranchInspection) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("manifest", manifest_dict(py, &i.manifest)?)?;
    let entries = PyList::empty(py);
    for e in &i.entries {
        let ed = PyDict::new(py);
        ed.set_item("path", &e.path)?;
        ed.set_item("sha256", b(py, &e.sha256))?;
        ed.set_item("size", e.size)?;
        entries.append(ed)?;
    }
    d.set_item("entries", entries)?;
    d.set_item("records", records_list(py, &i.records)?)?;
    d.set_item("content_root", b(py, &i.content_root))?;
    d.set_item("story_count", i.story_count)?;
    d.set_item("has_provenance", i.has_provenance)?;
    d.set_item("residue", i.residue.clone())?;
    Ok(d)
}

/// Read and inspect a `.branch` file (entries, records, content root, residue).
#[pyfunction]
fn inspect_branch<'py>(py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyDict>> {
    let i = branch::inspect_branch(data, &limits()).map_err(err)?;
    inspection_dict(py, &i)
}

/// Parse Branch's `manifest.json` bytes.
#[pyfunction]
fn branch_manifest<'py>(py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyDict>> {
    manifest_dict(py, &branch::parse_branch_manifest(data).map_err(err)?)
}

/// Record fingerprints of one table file (`data/story.json`, `stories/<id>.json`, ...).
#[pyfunction]
fn table_records<'py>(py: Python<'py>, path: &str, data: &[u8]) -> PyResult<Bound<'py, PyList>> {
    records_list(py, &branch::table_records(path, data).map_err(err)?)
}

/// Is `path` an entity-table file?
#[pyfunction]
fn is_table_file(path: &str) -> bool {
    branch::is_table_file(path)
}

/// Quota units for a project of `kind` with these entry paths.
#[pyfunction]
fn story_count(kind: &str, paths: Vec<String>) -> u32 {
    branch::story_count(kind, &paths)
}

/// Content root from `(path, sha256)` pairs.
#[pyfunction]
fn archive_hash_from_digests<'py>(
    py: Python<'py>,
    entries: Vec<(String, Vec<u8>)>,
) -> PyResult<Bound<'py, PyBytes>> {
    let pairs: Vec<(String, [u8; 32])> = entries
        .into_iter()
        .map(|(p, d)| Ok((p, h32("digest", &d)?)))
        .collect::<PyResult<_>>()?;
    Ok(b(
        py,
        &core::archive_hash_from_digests(&pairs).map_err(err)?,
    ))
}

fn parse_json(text: &str) -> PyResult<serde_json::Value> {
    serde_json::from_str(text).map_err(|e| err(format!("invalid JSON: {e}")))
}

/// RFC 8785 canonical JSON of a JSON document (text in, bytes out).
#[pyfunction]
fn jcs<'py>(py: Python<'py>, json_text: &str) -> PyResult<Bound<'py, PyBytes>> {
    Ok(b(
        py,
        &core::jcs::jcs(&parse_json(json_text)?).map_err(err)?,
    ))
}

/// `SHA-256("CBG-RECORD-v1\0" ‖ JCS(record))` of a JSON document.
#[pyfunction]
fn record_fingerprint<'py>(py: Python<'py>, json_text: &str) -> PyResult<Bound<'py, PyBytes>> {
    Ok(b(
        py,
        &core::jcs::record_fingerprint(&parse_json(json_text)?).map_err(err)?,
    ))
}

/// Branch's own file serialisation (sorted keys, 2-space indent, JS numbers).
#[pyfunction]
fn branch_canonical_json<'py>(py: Python<'py>, json_text: &str) -> PyResult<Bound<'py, PyBytes>> {
    Ok(b(
        py,
        &core::jcs::branch_canonical_json(&parse_json(json_text)?).map_err(err)?,
    ))
}

/// Issue a Stamp Authority key certificate.
#[pyfunction]
#[pyo3(signature = (*, kid, creator_stamp_id, key_number, public_key, not_before, issued_at, authority_seed))]
#[allow(clippy::too_many_arguments)]
fn issue_stamp_key_certificate(
    kid: String,
    creator_stamp_id: String,
    key_number: u32,
    public_key: &[u8],
    not_before: i64,
    issued_at: i64,
    authority_seed: &[u8],
) -> PyResult<String> {
    let cert = StampKeyCertificate {
        kid,
        creator_stamp_id,
        key_number,
        public_key: seed32("public_key", public_key)?,
        not_before,
        issued_at,
    };
    stamp_cert::issue_stamp_key_certificate(&cert, authority_seed).map_err(err)
}

fn authorities(list: Vec<(String, Vec<u8>)>) -> PyResult<Vec<AuthorityKey>> {
    list.into_iter()
        .map(|(kid, pk)| {
            Ok(AuthorityKey {
                kid,
                public_key: seed32("authority public key", &pk)?,
            })
        })
        .collect()
}

fn cert_dict<'py>(py: Python<'py>, c: &StampKeyCertificate) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("kid", &c.kid)?;
    d.set_item("creator_stamp_id", &c.creator_stamp_id)?;
    d.set_item("key_number", c.key_number)?;
    d.set_item("public_key", b(py, &c.public_key))?;
    d.set_item("not_before", c.not_before)?;
    d.set_item("issued_at", c.issued_at)?;
    Ok(d)
}

/// Verify a key certificate against `[(kid, public_key)]`; raises with the reason.
#[pyfunction]
fn verify_stamp_key_certificate<'py>(
    py: Python<'py>,
    token: &str,
    authority_keys: Vec<(String, Vec<u8>)>,
) -> PyResult<Bound<'py, PyDict>> {
    let c = stamp_cert::verify_stamp_key_certificate(token, &authorities(authority_keys)?)
        .map_err(err)?;
    cert_dict(py, &c)
}

fn facts_from(d: &Bound<'_, PyDict>) -> PyResult<ProvenanceFacts> {
    let get = |k: &str| -> PyResult<Bound<'_, PyAny>> {
        d.get_item(k)?
            .ok_or_else(|| err(format!("facts missing `{k}`")))
    };
    let hash: Vec<u8> = get("archive_hash")?.extract()?;
    Ok(ProvenanceFacts {
        app_id: get("app_id")?.extract()?,
        app_version: get("app_version")?.extract()?,
        archive_hash: h32("archive_hash", &hash)?,
        entry_count: get("entry_count")?.extract()?,
        format_version: get("format_version")?.extract()?,
        kind: get("kind")?.extract()?,
        project_id: get("project_id")?.extract()?,
        save_id: get("save_id")?.extract()?,
        schema_version: get("schema_version")?.extract()?,
        creator_stamp_id: get("creator_stamp_id")?.extract()?,
        stamp_key: get("stamp_key")?.extract()?,
        pen_name: get("pen_name")?.extract()?,
        signed_at: get("signed_at")?.extract()?,
    })
}

fn facts_dict<'py>(py: Python<'py>, f: &ProvenanceFacts) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("app_id", &f.app_id)?;
    d.set_item("app_version", &f.app_version)?;
    d.set_item("archive_hash", b(py, &f.archive_hash))?;
    d.set_item("entry_count", f.entry_count)?;
    d.set_item("format_version", f.format_version)?;
    d.set_item("kind", &f.kind)?;
    d.set_item("project_id", &f.project_id)?;
    d.set_item("save_id", &f.save_id)?;
    d.set_item("schema_version", f.schema_version)?;
    d.set_item("creator_stamp_id", &f.creator_stamp_id)?;
    d.set_item("stamp_key", f.stamp_key)?;
    d.set_item("pen_name", &f.pen_name)?;
    d.set_item("signed_at", f.signed_at)?;
    Ok(d)
}

/// Sign provenance facts → `(manifest_bytes, signature_bytes)`.
#[pyfunction]
fn sign_provenance<'py>(
    py: Python<'py>,
    facts: &Bound<'py, PyDict>,
    stamp_seed: &[u8],
    key_certificate: &str,
) -> PyResult<(Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
    let s = provenance::sign_provenance(&facts_from(facts)?, stamp_seed, key_certificate)
        .map_err(err)?;
    Ok((b(py, &s.manifest_bytes), b(py, &s.signature_bytes)))
}

/// Replace the provenance block of a `.branch` file.
#[pyfunction]
fn attach_provenance<'py>(
    py: Python<'py>,
    data: &[u8],
    manifest_bytes: Vec<u8>,
    signature_bytes: Vec<u8>,
) -> PyResult<Bound<'py, PyBytes>> {
    let signed = SignedProvenance {
        manifest_bytes,
        signature_bytes,
    };
    Ok(b(
        py,
        &provenance::attach_provenance(data, &signed, &limits()).map_err(err)?,
    ))
}

/// Verify a `.branch` file offline. Never raises for bad files: returns a report.
#[pyfunction]
fn verify_branch_file<'py>(
    py: Python<'py>,
    data: &[u8],
    authority_keys: Vec<(String, Vec<u8>)>,
) -> PyResult<Bound<'py, PyDict>> {
    let r = provenance::verify_branch_file(data, &authorities(authority_keys)?, &limits());
    let d = PyDict::new(py);
    d.set_item("status", r.status.as_str())?;
    d.set_item(
        "facts",
        r.facts.as_ref().map(|f| facts_dict(py, f)).transpose()?,
    )?;
    d.set_item("authority_kid", r.authority_kid)?;
    d.set_item("content_root", r.content_root.map(|c| b(py, &c)))?;
    d.set_item("residue", r.residue)?;
    d.set_item("detail", r.detail)?;
    Ok(d)
}

/// The work-for-hire export (no provenance, no writer profile, blank byline/contact).
#[pyfunction]
fn strip_for_work_for_hire<'py>(py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
    Ok(b(
        py,
        &branch::strip_for_work_for_hire(data, &limits()).map_err(err)?,
    ))
}

/// The strip actions as strings (`remove:<path>` / `blank:<field>`).
#[pyfunction]
fn unsigned_strip_plan(data: &[u8]) -> PyResult<Vec<String>> {
    Ok(branch::unsigned_strip_plan(data, &limits())
        .map_err(err)?
        .into_iter()
        .map(|a| match a {
            branch::StripAction::Remove(p) => format!("remove:{p}"),
            branch::StripAction::Blank(f) => format!("blank:{f}"),
        })
        .collect())
}

fn tree_from(d: &Bound<'_, PyDict>) -> PyResult<Tree> {
    let take = |k: &str| -> PyResult<BTreeMap<String, [u8; 32]>> {
        let m: BTreeMap<String, Vec<u8>> = match d.get_item(k)? {
            Some(v) => v.extract()?,
            None => BTreeMap::new(),
        };
        m.into_iter()
            .map(|(k, v)| Ok((k, h32("tree hash", &v)?)))
            .collect()
    };
    Ok(Tree {
        files: take("files")?,
        records: take("records")?,
    })
}

fn side<'py>(py: Python<'py>, s: Side) -> Option<Bound<'py, PyBytes>> {
    s.map(|h| b(py, &h))
}

fn changes<'py>(
    py: Python<'py>,
    m: &BTreeMap<String, (Side, Side)>,
) -> PyResult<Bound<'py, PyList>> {
    let l = PyList::empty(py);
    for (k, (from, to)) in m {
        let d = PyDict::new(py);
        d.set_item("key", k)?;
        d.set_item("from", side(py, *from))?;
        d.set_item("to", side(py, *to))?;
        l.append(d)?;
    }
    Ok(l)
}

/// Changed keys between two trees (`{"files": {...}, "records": {...}}`).
#[pyfunction]
fn diff_trees<'py>(
    py: Python<'py>,
    a: &Bound<'py, PyDict>,
    z: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyList>> {
    changes(py, &tree::diff(&tree_from(a)?, &tree_from(z)?))
}

/// Classify a stale push: `{"result": "stale_base"|"conflict", "theirs": [...], "conflicts": [...]}`.
#[pyfunction]
fn classify_trees<'py>(
    py: Python<'py>,
    base: &Bound<'py, PyDict>,
    ours: &Bound<'py, PyDict>,
    theirs: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    let conflicts = PyList::empty(py);
    match tree::classify(&tree_from(base)?, &tree_from(ours)?, &tree_from(theirs)?) {
        Classification::StaleBase { theirs } => {
            d.set_item("result", "stale_base")?;
            d.set_item("theirs", changes(py, &theirs)?)?;
        }
        Classification::Conflict {
            theirs,
            conflicts: cs,
        } => {
            d.set_item("result", "conflict")?;
            d.set_item("theirs", changes(py, &theirs)?)?;
            for c in cs {
                let cd = PyDict::new(py);
                cd.set_item("key", c.key)?;
                cd.set_item("base", side(py, c.base))?;
                cd.set_item("ours", side(py, c.ours))?;
                cd.set_item("theirs", side(py, c.theirs))?;
                conflicts.append(cd)?;
            }
        }
    }
    d.set_item("conflicts", conflicts)?;
    Ok(d)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("PROVENANCE_DIR", branch::PROVENANCE_DIR)?;
    m.add_function(wrap_pyfunction!(inspect_branch, m)?)?;
    m.add_function(wrap_pyfunction!(branch_manifest, m)?)?;
    m.add_function(wrap_pyfunction!(table_records, m)?)?;
    m.add_function(wrap_pyfunction!(is_table_file, m)?)?;
    m.add_function(wrap_pyfunction!(story_count, m)?)?;
    m.add_function(wrap_pyfunction!(archive_hash_from_digests, m)?)?;
    m.add_function(wrap_pyfunction!(jcs, m)?)?;
    m.add_function(wrap_pyfunction!(record_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(branch_canonical_json, m)?)?;
    m.add_function(wrap_pyfunction!(issue_stamp_key_certificate, m)?)?;
    m.add_function(wrap_pyfunction!(verify_stamp_key_certificate, m)?)?;
    m.add_function(wrap_pyfunction!(sign_provenance, m)?)?;
    m.add_function(wrap_pyfunction!(attach_provenance, m)?)?;
    m.add_function(wrap_pyfunction!(verify_branch_file, m)?)?;
    m.add_function(wrap_pyfunction!(strip_for_work_for_hire, m)?)?;
    m.add_function(wrap_pyfunction!(unsigned_strip_plan, m)?)?;
    m.add_function(wrap_pyfunction!(diff_trees, m)?)?;
    m.add_function(wrap_pyfunction!(classify_trees, m)?)?;
    Ok(())
}
