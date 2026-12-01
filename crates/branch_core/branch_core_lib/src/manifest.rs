//! `.branch` manifest signing (mechanics locked in Phase 01; the concrete
//! field set is bound to Branch's archive layout in Phase 02).
use serde_json::Value;

use crate::stamp::{derive_creator_stamp_id, public_key_from_seed, seed_from_slice};
use crate::{canonical_json, CoreError, MANIFEST_DOMAIN};

/// Canonical manifests larger than this are refused / reported `Malformed`.
pub const MAX_MANIFEST_LEN: usize = 1 << 20;

/// The exact bytes to store in the archive plus their signature.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SignedManifest {
    /// Canonical JSON bytes (what was signed).
    pub manifest_bytes: Vec<u8>,
    /// Ed25519 signature over `"CBG-MANIFEST-v1\0" ‖ manifest_bytes`.
    pub signature: [u8; 64],
}

/// Manifest verification outcome.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ManifestVerdict {
    /// Authentic and the stamp id belongs to the key.
    Valid,
    /// Signature does not verify (tampered bytes, wrong key, bad lengths).
    InvalidSignature,
    /// Authentic, but `creator_stamp_id` is not derived from this key.
    StampIdMismatch,
    /// Authentic bytes that are not a canonical manifest object.
    Malformed,
}

impl ManifestVerdict {
    /// Wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Valid => "valid",
            Self::InvalidSignature => "invalid_signature",
            Self::StampIdMismatch => "stamp_id_mismatch",
            Self::Malformed => "malformed",
        }
    }
}

fn stamp_id_of(v: &Value) -> Result<&str, CoreError> {
    let obj = v.as_object().ok_or(CoreError::NotAnObject)?;
    obj.get("creator_stamp_id")
        .and_then(Value::as_str)
        .ok_or(CoreError::MissingStampId)
}

/// Canonicalise `manifest` once and sign it with the Creator Stamp seed.
///
/// Refuses manifests whose `creator_stamp_id` is not derived from the key, so
/// a correctly-used signer can never emit a `StampIdMismatch` artefact.
pub fn sign_branch_manifest(
    manifest: &Value,
    private_key: &[u8],
) -> Result<SignedManifest, CoreError> {
    let seed = seed_from_slice("private_key", private_key)?;
    let claimed = stamp_id_of(manifest)?;
    if claimed != derive_creator_stamp_id(&public_key_from_seed(&seed)) {
        return Err(CoreError::StampIdMismatch);
    }
    let manifest_bytes = canonical_json(manifest)?;
    if manifest_bytes.len() > MAX_MANIFEST_LEN {
        return Err(CoreError::TooLarge);
    }
    let signature = crate::__sign_with_domain(MANIFEST_DOMAIN, &manifest_bytes, &seed);
    Ok(SignedManifest {
        manifest_bytes,
        signature,
    })
}

/// Verify stored manifest bytes. The signature is checked **before** the
/// bytes are parsed. The caller separately compares `archive_hash` with a
/// freshly computed [`crate::compute_branch_archive_hash`].
pub fn verify_branch_signature(
    manifest_bytes: &[u8],
    signature: &[u8],
    public_key: &[u8],
) -> ManifestVerdict {
    if manifest_bytes.len() > MAX_MANIFEST_LEN {
        return ManifestVerdict::Malformed;
    }
    if !crate::verify_with_domain(MANIFEST_DOMAIN, manifest_bytes, signature, public_key) {
        return ManifestVerdict::InvalidSignature;
    }
    let Ok(value) = serde_json::from_slice::<Value>(manifest_bytes) else {
        return ManifestVerdict::Malformed;
    };
    // Must be byte-identical to its canonical form (rejects duplicates,
    // whitespace, floats, unsorted keys).
    match canonical_json(&value) {
        Ok(c) if c == manifest_bytes => {}
        _ => return ManifestVerdict::Malformed,
    }
    let Ok(claimed) = stamp_id_of(&value) else {
        return ManifestVerdict::Malformed;
    };
    // verify_with_domain succeeded, so the key is exactly 32 bytes.
    let pk: [u8; 32] = public_key.try_into().expect("checked by verify");
    if claimed != derive_creator_stamp_id(&pk) {
        return ManifestVerdict::StampIdMismatch;
    }
    ManifestVerdict::Valid
}
