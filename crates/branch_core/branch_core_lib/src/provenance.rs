//! Signed vs. unsigned `.branch` provenance (spec §1.3–§1.5).
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::branch::{inspect_entries, read_branch, BranchError, PROVENANCE_DIR};
use crate::stamp::seed_from_slice;
use crate::stamp_cert::{peek_stamp_key_certificate, verify_stamp_key_certificate, AuthorityKey};
use crate::zipio::{write_zip, ZipEntry, ZipLimits};
use crate::{b64, canonical_json, CoreError, MANIFEST_DOMAIN};

/// Path of the signed provenance manifest.
pub const PROVENANCE_MANIFEST: &str = "cbg-provenance/manifest.json";
/// Path of the signature block.
pub const PROVENANCE_SIGNATURE: &str = "cbg-provenance/signature.json";

/// Everything the provenance manifest records.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProvenanceFacts {
    /// App id, e.g. `branch`.
    pub app_id: String,
    /// Branch version that wrote the file.
    pub app_version: String,
    /// Content root of every non-provenance entry.
    pub archive_hash: [u8; 32],
    /// Number of content entries.
    pub entry_count: u64,
    /// Branch `format_version`.
    pub format_version: i64,
    /// `story` | `universe`.
    pub kind: String,
    /// Branch `story_id` / `universe_id`.
    pub project_id: String,
    /// Branch `save_id` of the signed save.
    pub save_id: String,
    /// Branch `schema_version`.
    pub schema_version: i64,
    /// Permanent stamp id.
    pub creator_stamp_id: String,
    /// Signing key number.
    pub stamp_key: u32,
    /// Author display name at signing time.
    pub pen_name: String,
    /// Server time (Unix seconds).
    pub signed_at: i64,
}

impl ProvenanceFacts {
    fn to_value(&self) -> Value {
        json!({
            "app_id": self.app_id,
            "app_version": self.app_version,
            "archive_hash": crate::to_hex(&self.archive_hash),
            "cbg_provenance": 1,
            "creator_stamp_id": self.creator_stamp_id,
            "entry_count": self.entry_count,
            "format_version": self.format_version,
            "kind": self.kind,
            "mode": "signed",
            "pen_name": self.pen_name,
            "project_id": self.project_id,
            "save_id": self.save_id,
            "schema_version": self.schema_version,
            "signed_at": self.signed_at,
            "stamp_key": self.stamp_key,
        })
    }

    fn from_value(v: &Value) -> Option<Self> {
        let s = |k: &str| v.get(k).and_then(Value::as_str).map(str::to_owned);
        let i = |k: &str| v.get(k).and_then(Value::as_i64);
        if i("cbg_provenance")? != 1 || s("mode")? != "signed" {
            return None;
        }
        let hash = s("archive_hash")?;
        if hash.len() != 64 {
            return None;
        }
        let mut archive_hash = [0u8; 32];
        for (n, chunk) in hash.as_bytes().chunks(2).enumerate() {
            archive_hash[n] = u8::from_str_radix(std::str::from_utf8(chunk).ok()?, 16).ok()?;
        }
        Some(Self {
            app_id: s("app_id")?,
            app_version: s("app_version")?,
            archive_hash,
            entry_count: v.get("entry_count")?.as_u64()?,
            format_version: i("format_version")?,
            kind: s("kind")?,
            project_id: s("project_id")?,
            save_id: s("save_id")?,
            schema_version: i("schema_version")?,
            creator_stamp_id: s("creator_stamp_id")?,
            stamp_key: u32::try_from(i("stamp_key")?).ok()?,
            pen_name: s("pen_name")?,
            signed_at: i("signed_at")?,
        })
    }

    /// Canonical (Phase 01) manifest bytes.
    pub fn manifest_bytes(&self) -> Vec<u8> {
        canonical_json(&self.to_value()).expect("provenance manifest is integer-only")
    }
}

/// Signature block (`cbg-provenance/signature.json`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SignatureBlock {
    /// Always `Ed25519`.
    pub alg: String,
    /// `CBGK1` certificate for the signing key.
    pub key_certificate: String,
    /// Signing public key (base64url).
    pub public_key: String,
    /// Signature over `"CBG-MANIFEST-v1\0" ‖ manifest bytes` (base64url).
    pub signature: String,
}

/// The two provenance entries.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SignedProvenance {
    /// `cbg-provenance/manifest.json` bytes.
    pub manifest_bytes: Vec<u8>,
    /// `cbg-provenance/signature.json` bytes.
    pub signature_bytes: Vec<u8>,
}

/// Sign provenance facts with a stamp key seed and its certificate.
pub fn sign_provenance(
    facts: &ProvenanceFacts,
    stamp_seed: &[u8],
    key_certificate: &str,
) -> Result<SignedProvenance, CoreError> {
    let seed = seed_from_slice("stamp_seed", stamp_seed)?;
    let public_key = crate::public_key_from_seed(&seed);
    let cert = peek_stamp_key_certificate(key_certificate)
        .ok_or(CoreError::InvalidField("key_certificate"))?;
    if cert.public_key != public_key
        || cert.creator_stamp_id != facts.creator_stamp_id
        || cert.key_number != facts.stamp_key
    {
        return Err(CoreError::StampIdMismatch);
    }
    let manifest_bytes = facts.manifest_bytes();
    let signature = crate::__sign_with_domain(MANIFEST_DOMAIN, &manifest_bytes, &seed);
    let block = SignatureBlock {
        alg: "Ed25519".into(),
        key_certificate: key_certificate.to_owned(),
        public_key: b64::encode(&public_key),
        signature: b64::encode(&signature),
    };
    let signature_bytes =
        canonical_json(&serde_json::to_value(&block).expect("block")).expect("strings only");
    Ok(SignedProvenance {
        manifest_bytes,
        signature_bytes,
    })
}

/// Facts the signer needs from a `.branch` file (everything but stamp/pen/time).
pub fn provenance_facts_for(
    bytes: &[u8],
    limits: &ZipLimits,
) -> Result<(crate::branch::BranchManifest, [u8; 32], u64), BranchError> {
    let insp = inspect_entries(&read_branch(bytes, limits)?)?;
    Ok((insp.manifest, insp.content_root, insp.entries.len() as u64))
}

/// Replace any provenance block in `bytes` with `signed`.
pub fn attach_provenance(
    bytes: &[u8],
    signed: &SignedProvenance,
    limits: &ZipLimits,
) -> Result<Vec<u8>, BranchError> {
    let mut entries: Vec<ZipEntry> = read_branch(bytes, limits)?
        .into_iter()
        .filter(|e| !e.path.starts_with(PROVENANCE_DIR))
        .collect();
    entries.push(ZipEntry {
        path: PROVENANCE_MANIFEST.into(),
        data: signed.manifest_bytes.clone(),
    });
    entries.push(ZipEntry {
        path: PROVENANCE_SIGNATURE.into(),
        data: signed.signature_bytes.clone(),
    });
    Ok(write_zip(&entries)?)
}

/// Verification outcome (spec §1.5).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProvenanceStatus {
    /// Authentic, certified, content unchanged.
    SignedValid,
    /// Authentic and certified, but content changed after signing.
    SignedTampered,
    /// Bad signature/certificate/authority or malformed block.
    SignedInvalid,
    /// No provenance and no authorship residue.
    Unsigned,
    /// No provenance, but authorship residue present.
    UnsignedClaim,
    /// Not a readable/safe Branch archive.
    Unreadable,
}

impl ProvenanceStatus {
    /// Wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::SignedValid => "signed_valid",
            Self::SignedTampered => "signed_tampered",
            Self::SignedInvalid => "signed_invalid",
            Self::Unsigned => "unsigned",
            Self::UnsignedClaim => "unsigned_claim",
            Self::Unreadable => "unreadable",
        }
    }
}

/// Full verification report. Never fails; malformed input yields a status.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProvenanceReport {
    /// Outcome.
    pub status: ProvenanceStatus,
    /// Signed facts (present for `signed_valid` / `signed_tampered`).
    pub facts: Option<ProvenanceFacts>,
    /// Authority kid that certified the key.
    pub authority_kid: Option<String>,
    /// Recomputed content root (readable archives).
    pub content_root: Option<[u8; 32]>,
    /// Authorship residue (unsigned files).
    pub residue: Vec<String>,
    /// Why (for invalid/unreadable).
    pub detail: Option<String>,
}

fn report(status: ProvenanceStatus, detail: Option<String>) -> ProvenanceReport {
    ProvenanceReport {
        status,
        facts: None,
        authority_kid: None,
        content_root: None,
        residue: Vec::new(),
        detail,
    }
}

/// Verify a `.branch` file offline against trusted Stamp Authority keys.
pub fn verify_branch_file(
    bytes: &[u8],
    authorities: &[AuthorityKey],
    limits: &ZipLimits,
) -> ProvenanceReport {
    let entries = match read_branch(bytes, limits) {
        Ok(e) => e,
        Err(e) => return report(ProvenanceStatus::Unreadable, Some(e.to_string())),
    };
    let insp = match inspect_entries(&entries) {
        Ok(i) => i,
        Err(e) => return report(ProvenanceStatus::Unreadable, Some(e.to_string())),
    };
    let mut out = report(ProvenanceStatus::SignedInvalid, None);
    out.content_root = Some(insp.content_root);
    if !insp.has_provenance {
        out.status = if insp.residue.is_empty() {
            ProvenanceStatus::Unsigned
        } else {
            ProvenanceStatus::UnsignedClaim
        };
        out.residue = insp.residue;
        return out;
    }
    let invalid = |mut r: ProvenanceReport, why: &str| {
        r.status = ProvenanceStatus::SignedInvalid;
        r.detail = Some(why.to_owned());
        r
    };
    let find = |p: &str| {
        entries
            .iter()
            .find(|e| e.path == p)
            .map(|e| e.data.as_slice())
    };
    let extra = entries.iter().any(|e| {
        e.path.starts_with(PROVENANCE_DIR)
            && e.path != PROVENANCE_MANIFEST
            && e.path != PROVENANCE_SIGNATURE
    });
    let (Some(manifest_bytes), Some(sig_bytes)) =
        (find(PROVENANCE_MANIFEST), find(PROVENANCE_SIGNATURE))
    else {
        return invalid(out, "incomplete provenance block");
    };
    if extra {
        return invalid(out, "unexpected file in cbg-provenance/");
    }
    let Ok(block) = serde_json::from_slice::<SignatureBlock>(sig_bytes) else {
        return invalid(out, "malformed signature.json");
    };
    if block.alg != "Ed25519" {
        return invalid(out, "unsupported algorithm");
    }
    let cert = match verify_stamp_key_certificate(&block.key_certificate, authorities) {
        Ok(c) => c,
        Err(e) => return invalid(out, &format!("key certificate: {e}")),
    };
    out.authority_kid = Some(cert.kid.clone());
    if b64::decode(&block.public_key).as_deref() != Some(&cert.public_key[..]) {
        return invalid(out, "public key does not match its certificate");
    }
    let Some(sig) = b64::decode(&block.signature) else {
        return invalid(out, "malformed signature");
    };
    if !crate::verify_with_domain(MANIFEST_DOMAIN, manifest_bytes, &sig, &cert.public_key) {
        return invalid(out, "signature does not verify");
    }
    let Ok(value) = serde_json::from_slice::<Value>(manifest_bytes) else {
        return invalid(out, "provenance manifest is not JSON");
    };
    if canonical_json(&value).ok().as_deref() != Some(manifest_bytes) {
        return invalid(out, "provenance manifest is not canonical");
    }
    let Some(facts) = ProvenanceFacts::from_value(&value) else {
        return invalid(out, "provenance manifest fields");
    };
    if facts.creator_stamp_id != cert.creator_stamp_id || facts.stamp_key != cert.key_number {
        return invalid(out, "manifest stamp does not match the certificate");
    }
    if facts.signed_at < cert.not_before {
        return invalid(out, "signed before the key was valid");
    }
    out.status = if facts.archive_hash == insp.content_root
        && facts.entry_count == insp.entries.len() as u64
    {
        ProvenanceStatus::SignedValid
    } else {
        ProvenanceStatus::SignedTampered
    };
    out.facts = Some(facts);
    out
}
