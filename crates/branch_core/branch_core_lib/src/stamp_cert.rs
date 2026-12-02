//! Creator Stamp key certificates (spec §3.4).
//!
//! `CBGK1.<payload_b64>.<sig_b64>` signed by a CBG Stamp Authority key over
//! `"CBG-STAMPKEY-v1\0" ‖ <payload_b64 bytes as transmitted>`. A certificate
//! binds signing key number *n* to a permanent `creator_stamp_id`, so keys can
//! rotate while the id — derived from the genesis key (n = 1) — never changes.
use serde::{Deserialize, Serialize};

use crate::stamp::{derive_creator_stamp_id, is_valid_creator_stamp_id, seed_from_slice};
use crate::{b64, CoreError};

/// Domain-separation prefix for key certificates.
pub const STAMP_KEY_DOMAIN: &[u8] = b"CBG-STAMPKEY-v1\0";
/// Certificate token prefix.
pub const CERT_PREFIX: &str = "CBGK1";
const MAX_TS: i64 = 253_402_300_799;

/// What a certificate asserts.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StampKeyCertificate {
    /// Authority key id that signed it.
    pub kid: String,
    /// The permanent stamp id.
    pub creator_stamp_id: String,
    /// Signing key number (1 = genesis key).
    pub key_number: u32,
    /// The certified Ed25519 public key.
    pub public_key: [u8; 32],
    /// Unix seconds from which the key may sign.
    pub not_before: i64,
    /// Unix seconds when the certificate was issued.
    pub issued_at: i64,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Wire {
    v: u8,
    kid: String,
    creator_stamp_id: String,
    key_number: u32,
    public_key: String,
    not_before: i64,
    issued_at: i64,
}

/// A trusted Stamp Authority public key.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuthorityKey {
    /// Key id.
    pub kid: String,
    /// Ed25519 public key.
    pub public_key: [u8; 32],
}

/// Why a certificate was rejected.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum CertError {
    /// Malformed token or payload.
    #[error("malformed certificate")]
    Malformed,
    /// No trusted authority key with this kid.
    #[error("unknown authority key")]
    UnknownAuthority,
    /// Signature does not verify.
    #[error("certificate signature invalid")]
    BadSignature,
    /// Key 1 must be the genesis key the stamp id derives from.
    #[error("genesis key does not derive the stamp id")]
    GenesisMismatch,
}

fn validate(c: &StampKeyCertificate) -> Result<(), CoreError> {
    let kid_ok = !c.kid.is_empty()
        && c.kid.len() <= 64
        && c.kid
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b));
    if !kid_ok {
        return Err(CoreError::InvalidField("kid"));
    }
    if !is_valid_creator_stamp_id(&c.creator_stamp_id) {
        return Err(CoreError::InvalidField("creator_stamp_id"));
    }
    if c.key_number == 0 {
        return Err(CoreError::InvalidField("key_number"));
    }
    if !(0..=MAX_TS).contains(&c.not_before) || !(0..=MAX_TS).contains(&c.issued_at) {
        return Err(CoreError::InvalidField("not_before"));
    }
    if c.key_number == 1 && derive_creator_stamp_id(&c.public_key) != c.creator_stamp_id {
        return Err(CoreError::InvalidField("public_key"));
    }
    Ok(())
}

/// Issue a certificate signed with the Stamp Authority's 32-byte seed.
pub fn issue_stamp_key_certificate(
    cert: &StampKeyCertificate,
    authority_seed: &[u8],
) -> Result<String, CoreError> {
    let seed = seed_from_slice("authority_seed", authority_seed)?;
    validate(cert)?;
    let wire = Wire {
        v: 1,
        kid: cert.kid.clone(),
        creator_stamp_id: cert.creator_stamp_id.clone(),
        key_number: cert.key_number,
        public_key: b64::encode(&cert.public_key),
        not_before: cert.not_before,
        issued_at: cert.issued_at,
    };
    let payload = b64::encode(&serde_json::to_vec(&wire).expect("certificate serialises"));
    let sig = crate::__sign_with_domain(STAMP_KEY_DOMAIN, payload.as_bytes(), &seed);
    Ok(format!("{CERT_PREFIX}.{payload}.{}", b64::encode(&sig)))
}

fn split(token: &str) -> Option<(&str, Vec<u8>, Vec<u8>)> {
    if token.len() > 4096 || !token.is_ascii() {
        return None;
    }
    let mut parts = token.split('.');
    let (prefix, payload, sig) = (parts.next()?, parts.next()?, parts.next()?);
    if parts.next().is_some() || prefix != CERT_PREFIX {
        return None;
    }
    Some((payload, b64::decode(payload)?, b64::decode(sig)?))
}

fn parse(json: &[u8]) -> Option<StampKeyCertificate> {
    let w: Wire = serde_json::from_slice(json).ok()?;
    if w.v != 1 {
        return None;
    }
    let pk: [u8; 32] = b64::decode(&w.public_key)?.try_into().ok()?;
    Some(StampKeyCertificate {
        kid: w.kid,
        creator_stamp_id: w.creator_stamp_id,
        key_number: w.key_number,
        public_key: pk,
        not_before: w.not_before,
        issued_at: w.issued_at,
    })
}

/// Read the claims **without verifying** (e.g. to show which authority kid to fetch).
pub fn peek_stamp_key_certificate(token: &str) -> Option<StampKeyCertificate> {
    let (_, payload, _) = split(token)?;
    parse(&payload)
}

/// Verify a certificate against the trusted authority keys.
pub fn verify_stamp_key_certificate(
    token: &str,
    authorities: &[AuthorityKey],
) -> Result<StampKeyCertificate, CertError> {
    let (payload_b64, payload, sig) = split(token).ok_or(CertError::Malformed)?;
    let claims = parse(&payload).ok_or(CertError::Malformed)?;
    let authority = authorities
        .iter()
        .find(|a| a.kid == claims.kid)
        .ok_or(CertError::UnknownAuthority)?;
    if !crate::verify_with_domain(
        STAMP_KEY_DOMAIN,
        payload_b64.as_bytes(),
        &sig,
        &authority.public_key,
    ) {
        return Err(CertError::BadSignature);
    }
    match validate(&claims) {
        Ok(()) => Ok(claims),
        Err(CoreError::InvalidField("public_key")) => Err(CertError::GenesisMismatch),
        Err(_) => Err(CertError::Malformed),
    }
}
