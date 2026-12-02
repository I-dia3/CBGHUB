//! `branch_core_lib` — pure CBG licensing and provenance primitives.
//!
//! * No clock reads: every time is an `i64` Unix-seconds argument.
//! * No file or network I/O.
//! * Randomness only inside [`generate_creator_keypair`].
//!
//! Every signature is domain-separated (`CBG-LEASE-v1\0`, `CBG-MANIFEST-v1\0`),
//! so a signature made for one primitive can never validate in another.
#![forbid(unsafe_code)]
#![deny(missing_docs)]

mod archive;
mod b64;
pub mod branch;
pub mod branch_ai;
mod canonical;
mod device;
pub mod dialogue;
mod error;
pub mod jcs;
mod lease;
mod manifest;
pub mod provenance;
pub mod rag;
mod stamp;
pub mod stamp_cert;
pub mod tree;
pub mod zipio;

pub use archive::{archive_hash_from_digests, compute_branch_archive_hash, validate_archive_path};
pub use canonical::canonical_json;
pub use device::derive_device_id_hash;
pub use error::CoreError;
pub use lease::{
    issue_denial_notice, issue_device_license_lease, lease_key_id, verify_device_license_lease,
    AccountStatus, LeasePayload, LeaseStatus, LeaseVerdict, SubscriptionStatus, LEASE_PREFIX,
    MAX_TOKEN_LEN,
};
pub use manifest::{
    sign_branch_manifest, verify_branch_signature, ManifestVerdict, SignedManifest,
    MAX_MANIFEST_LEN,
};
pub use stamp::{
    derive_creator_stamp_id, generate_creator_keypair, is_valid_creator_stamp_id,
    keypair_from_seed, public_key_from_seed, CreatorKeypair,
};

/// Domain-separation prefix for license lease signatures.
pub const LEASE_DOMAIN: &[u8] = b"CBG-LEASE-v1\0";
/// Domain-separation prefix for `.branch` manifest signatures.
pub const MANIFEST_DOMAIN: &[u8] = b"CBG-MANIFEST-v1\0";
/// Domain-separation prefix for `.branch` archive hashes.
pub const ARCHIVE_DOMAIN: &[u8] = b"CBG-ARCHIVE-v1\0";
/// Domain-separation prefix for Creator Stamp id derivation.
pub const STAMP_ID_DOMAIN: &[u8] = b"CBG-STAMP-ID-v1\0";
/// Domain-separation prefix for device id hashing.
pub const DEVICE_DOMAIN: &[u8] = b"CBG-DEVICE-v1\0";

/// Internal: sign arbitrary bytes under a domain prefix. Exposed (hidden) so
/// tests and vector generation can build deliberately-wrong artefacts.
#[doc(hidden)]
pub fn __sign_with_domain(domain: &[u8], msg: &[u8], seed: &[u8; 32]) -> [u8; 64] {
    use ed25519_dalek::Signer;
    let key = ed25519_dalek::SigningKey::from_bytes(seed);
    let mut buf = Vec::with_capacity(domain.len() + msg.len());
    buf.extend_from_slice(domain);
    buf.extend_from_slice(msg);
    key.sign(&buf).to_bytes()
}

/// Internal: verify `sig` over `domain ‖ msg`. Never panics on bad input.
pub(crate) fn verify_with_domain(domain: &[u8], msg: &[u8], sig: &[u8], public_key: &[u8]) -> bool {
    let Ok(pk_bytes) = <[u8; 32]>::try_from(public_key) else {
        return false;
    };
    let Ok(sig_bytes) = <[u8; 64]>::try_from(sig) else {
        return false;
    };
    let Ok(vk) = ed25519_dalek::VerifyingKey::from_bytes(&pk_bytes) else {
        return false;
    };
    let sig = ed25519_dalek::Signature::from_bytes(&sig_bytes);
    let mut buf = Vec::with_capacity(domain.len() + msg.len());
    buf.extend_from_slice(domain);
    buf.extend_from_slice(msg);
    vk.verify_strict(&buf, &sig).is_ok()
}

/// Lower-case hex encoding (no external dependency in the lib).
pub(crate) fn to_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push(HEX[(b >> 4) as usize] as char);
        s.push(HEX[(b & 0x0f) as usize] as char);
    }
    s
}
