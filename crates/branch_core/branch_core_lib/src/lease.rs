//! Signed offline license leases.
//!
//! Wire format: `CBGL1.<payload_json_b64>.<signature_b64>` (URL-safe base64,
//! no padding). The signature is Ed25519 over
//! `"CBG-LEASE-v1\0" ‖ <payload_json_b64 bytes exactly as transmitted>`, so the
//! verifier never re-serialises JSON.
use serde::{Deserialize, Serialize};
use subtle::ConstantTimeEq;

use crate::stamp::seed_from_slice;
use crate::{b64, CoreError, LEASE_DOMAIN};

/// Token prefix (format + version).
pub const LEASE_PREFIX: &str = "CBGL1";
/// Tokens longer than this are rejected before any decoding work.
pub const MAX_TOKEN_LEN: usize = 8192;
/// Largest accepted timestamp (9999-12-31T23:59:59Z).
const MAX_TS: i64 = 253_402_300_799;

/// Customer account status (staff-controlled).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AccountStatus {
    /// Normal.
    Active,
    /// Non-punitive hold.
    Paused,
    /// Investigation hold.
    Frozen,
    /// Abuse / fraud / piracy.
    LockedOut,
}

/// Subscription status.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SubscriptionStatus {
    /// Trial period.
    Trial,
    /// Paid and current.
    Active,
    /// Payment failed; grace window applies.
    PastDue,
    /// Access ended.
    Canceled,
    /// Complimentary.
    Comped,
}

impl AccountStatus {
    /// Wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Active => "active",
            Self::Paused => "paused",
            Self::Frozen => "frozen",
            Self::LockedOut => "locked_out",
        }
    }
    /// Parse a wire name.
    pub fn parse(s: &str) -> Option<Self> {
        Some(match s {
            "active" => Self::Active,
            "paused" => Self::Paused,
            "frozen" => Self::Frozen,
            "locked_out" => Self::LockedOut,
            _ => return None,
        })
    }
}

impl SubscriptionStatus {
    /// Wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Trial => "trial",
            Self::Active => "active",
            Self::PastDue => "past_due",
            Self::Canceled => "canceled",
            Self::Comped => "comped",
        }
    }
    /// Parse a wire name.
    pub fn parse(s: &str) -> Option<Self> {
        Some(match s {
            "trial" => Self::Trial,
            "active" => Self::Active,
            "past_due" => Self::PastDue,
            "canceled" => Self::Canceled,
            "comped" => Self::Comped,
            _ => return None,
        })
    }
}

/// Lease claims. Also the input to [`issue_device_license_lease`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeasePayload {
    /// Server signing-key id.
    pub kid: String,
    /// Unique lease id (canonical lower-case UUID).
    pub jti: String,
    /// Customer id (canonical lower-case UUID).
    pub user_id: String,
    /// App slug, e.g. `branch`.
    pub app_id: String,
    /// 64 lower-case hex chars.
    pub device_id_hash: String,
    /// Account status at issue time.
    pub account_status: AccountStatus,
    /// Subscription status at issue time.
    pub subscription_status: SubscriptionStatus,
    /// Unix seconds.
    pub issued_at: i64,
    /// Unix seconds; the lease is expired *at* this instant.
    pub lease_expires_at: i64,
}

/// Fixed field order on the wire (serde derives serialise in declaration order).
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Wire {
    v: u8,
    kid: String,
    jti: String,
    user_id: String,
    app_id: String,
    device_id_hash: String,
    account_status: AccountStatus,
    subscription_status: SubscriptionStatus,
    issued_at: i64,
    lease_expires_at: i64,
}

/// Verification outcome (first match wins, see [`verify_device_license_lease`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LeaseStatus {
    /// Authentic, bound to this device/app, account active, not expired.
    Valid,
    /// Authentic and bound, but `now >= lease_expires_at`.
    Expired,
    /// Authentic, but for another device or app.
    DeviceMismatch,
    /// Malformed, forged, or signed by another key.
    InvalidSignature,
    /// Authentic, but account not active or subscription canceled.
    AccountPaused,
}

impl LeaseStatus {
    /// Wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Valid => "valid",
            Self::Expired => "expired",
            Self::DeviceMismatch => "device_mismatch",
            Self::InvalidSignature => "invalid_signature",
            Self::AccountPaused => "account_paused",
        }
    }
}

/// Status plus the authenticated claims (absent only for `invalid_signature`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeaseVerdict {
    /// Outcome.
    pub status: LeaseStatus,
    /// Claims, present on every verdict past signature verification.
    pub claims: Option<LeasePayload>,
}

fn is_uuid(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 36
        && b.iter().enumerate().all(|(i, c)| match i {
            8 | 13 | 18 | 23 => *c == b'-',
            _ => c.is_ascii_digit() || (b'a'..=b'f').contains(c),
        })
}

fn is_hex64(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

fn is_app_id(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= 64
        && b[0].is_ascii_lowercase()
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_' || *c == b'-')
}

fn is_kid(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'.' || c == b'_' || c == b'-')
}

/// Field validation shared by issue and verify. `allow_zero_ttl` admits
/// `lease_expires_at == issued_at` (denial notices).
fn validate(p: &LeasePayload, allow_zero_ttl: bool) -> Result<(), CoreError> {
    if !is_kid(&p.kid) {
        return Err(CoreError::InvalidField("kid"));
    }
    if !is_uuid(&p.jti) {
        return Err(CoreError::InvalidField("jti"));
    }
    if !is_uuid(&p.user_id) {
        return Err(CoreError::InvalidField("user_id"));
    }
    if !is_app_id(&p.app_id) {
        return Err(CoreError::InvalidField("app_id"));
    }
    if !is_hex64(&p.device_id_hash) {
        return Err(CoreError::InvalidField("device_id_hash"));
    }
    if !(0..=MAX_TS).contains(&p.issued_at) {
        return Err(CoreError::InvalidField("issued_at"));
    }
    if !(0..=MAX_TS).contains(&p.lease_expires_at) {
        return Err(CoreError::InvalidField("lease_expires_at"));
    }
    let ok = if allow_zero_ttl {
        p.lease_expires_at >= p.issued_at
    } else {
        p.lease_expires_at > p.issued_at
    };
    if !ok {
        return Err(CoreError::InvalidField("lease_expires_at"));
    }
    Ok(())
}

fn encode_and_sign(p: &LeasePayload, seed: &[u8; 32]) -> String {
    let wire = Wire {
        v: 1,
        kid: p.kid.clone(),
        jti: p.jti.clone(),
        user_id: p.user_id.clone(),
        app_id: p.app_id.clone(),
        device_id_hash: p.device_id_hash.clone(),
        account_status: p.account_status,
        subscription_status: p.subscription_status,
        issued_at: p.issued_at,
        lease_expires_at: p.lease_expires_at,
    };
    // Serialising a struct of strings/ints/unit enums cannot fail.
    let json = serde_json::to_vec(&wire).expect("lease payload serialises");
    let payload_b64 = b64::encode(&json);
    let sig = crate::__sign_with_domain(LEASE_DOMAIN, payload_b64.as_bytes(), seed);
    format!("{LEASE_PREFIX}.{payload_b64}.{}", b64::encode(&sig))
}

/// Issue a lease signed with the server's 32-byte Ed25519 seed.
pub fn issue_device_license_lease(
    payload: &LeasePayload,
    server_signing_key: &[u8],
) -> Result<String, CoreError> {
    let seed = seed_from_slice("server_signing_key", server_signing_key)?;
    validate(payload, false)?;
    Ok(encode_and_sign(payload, &seed))
}

/// Issue a signed **denial notice**: an ordinary lease token whose
/// `lease_expires_at` equals `issued_at` (the payload's own expiry is ignored).
/// Verified offline it yields `account_paused` (status not active / canceled)
/// or `expired`, never `valid` — an authentic "access withdrawn" record.
pub fn issue_denial_notice(
    payload: &LeasePayload,
    server_signing_key: &[u8],
) -> Result<String, CoreError> {
    let seed = seed_from_slice("server_signing_key", server_signing_key)?;
    let mut p = payload.clone();
    p.lease_expires_at = p.issued_at;
    validate(&p, true)?;
    Ok(encode_and_sign(&p, &seed))
}

/// Split and base64-decode the token. `None` on any structural problem.
fn split(token: &str) -> Option<(&str, Vec<u8>, Vec<u8>)> {
    if token.len() > MAX_TOKEN_LEN || !token.is_ascii() {
        return None;
    }
    let mut parts = token.split('.');
    let (prefix, payload_b64, sig_b64) = (parts.next()?, parts.next()?, parts.next()?);
    if parts.next().is_some() || prefix != LEASE_PREFIX {
        return None;
    }
    let payload = b64::decode(payload_b64)?;
    let sig = b64::decode(sig_b64)?;
    Some((payload_b64, payload, sig))
}

fn parse_payload(json: &[u8]) -> Option<LeasePayload> {
    let w: Wire = serde_json::from_slice(json).ok()?;
    if w.v != 1 {
        return None;
    }
    let p = LeasePayload {
        kid: w.kid,
        jti: w.jti,
        user_id: w.user_id,
        app_id: w.app_id,
        device_id_hash: w.device_id_hash,
        account_status: w.account_status,
        subscription_status: w.subscription_status,
        issued_at: w.issued_at,
        lease_expires_at: w.lease_expires_at,
    };
    validate(&p, true).ok()?;
    Some(p)
}

/// Verify a lease. Order (first match wins):
///
/// 1. malformed / bad signature / wrong key → `InvalidSignature`
/// 2. `device_id_hash` differs (constant-time) → `DeviceMismatch`
/// 3. `expected_app_id` given and differs → `DeviceMismatch`
/// 4. account not active, or subscription canceled → `AccountPaused`
/// 5. `now_utc >= lease_expires_at` (or a zero-TTL denial notice) → `Expired`
/// 6. otherwise `Valid`
///
/// Never panics. Clock-rollback protection is the caller's job (pass
/// `max(wall_clock, persisted_high_water)`).
pub fn verify_device_license_lease(
    token: &str,
    device_id_hash: &str,
    server_public_key: &[u8],
    now_utc: i64,
    expected_app_id: Option<&str>,
) -> LeaseVerdict {
    let invalid = LeaseVerdict {
        status: LeaseStatus::InvalidSignature,
        claims: None,
    };
    let Some((payload_b64, payload, sig)) = split(token) else {
        return invalid;
    };
    if !crate::verify_with_domain(
        LEASE_DOMAIN,
        payload_b64.as_bytes(),
        &sig,
        server_public_key,
    ) {
        return invalid;
    }
    let Some(claims) = parse_payload(&payload) else {
        return invalid;
    };
    let device_ok = bool::from(
        claims
            .device_id_hash
            .as_bytes()
            .ct_eq(device_id_hash.as_bytes()),
    );
    // Steps 2 and 3: wrong machine, or a lease minted for another CBG app.
    let app_ok = expected_app_id.is_none_or(|a| a == claims.app_id);
    let status = if !device_ok || !app_ok {
        LeaseStatus::DeviceMismatch
    } else if claims.account_status != AccountStatus::Active
        || claims.subscription_status == SubscriptionStatus::Canceled
    {
        LeaseStatus::AccountPaused
    } else if now_utc >= claims.lease_expires_at || claims.lease_expires_at == claims.issued_at {
        // Zero-TTL tokens are denial notices: expired at every instant, so a
        // rolled-back clock can never turn a notice into a valid lease.
        LeaseStatus::Expired
    } else {
        LeaseStatus::Valid
    };
    LeaseVerdict {
        status,
        claims: Some(claims),
    }
}

/// Read `kid` **without verifying** so the host can pick the right public key.
/// Never trust anything else from an unverified token.
pub fn lease_key_id(token: &str) -> Option<String> {
    let (_, payload, _) = split(token)?;
    #[derive(Deserialize)]
    struct KidOnly {
        kid: String,
    }
    let k: KidOnly = serde_json::from_slice(&payload).ok()?;
    is_kid(&k.kid).then_some(k.kid)
}
