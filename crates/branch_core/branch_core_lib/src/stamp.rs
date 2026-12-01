//! Creator Stamp keypairs and ids.
use rand_core::{OsRng, RngCore};
use sha2::{Digest, Sha256};
use zeroize::Zeroizing;

use crate::{CoreError, STAMP_ID_DOMAIN};

const CROCKFORD: &[u8; 32] = b"0123456789ABCDEFGHJKMNPQRSTVWXYZ";

/// An Ed25519 Creator Stamp keypair. The private seed is zeroed on drop.
pub struct CreatorKeypair {
    /// `CBG-XXXX-XXXX-XXXX-XXXX`, derived from `public_key`.
    pub creator_stamp_id: String,
    /// 32-byte Ed25519 public key.
    pub public_key: [u8; 32],
    /// 32-byte Ed25519 seed (secret).
    pub private_key: Zeroizing<[u8; 32]>,
}

impl std::fmt::Debug for CreatorKeypair {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CreatorKeypair")
            .field("creator_stamp_id", &self.creator_stamp_id)
            .field("public_key", &crate::to_hex(&self.public_key))
            .field("private_key", &"<redacted>")
            .finish()
    }
}

/// Generate a fresh keypair from the OS CSPRNG.
pub fn generate_creator_keypair() -> CreatorKeypair {
    let mut seed = Zeroizing::new([0u8; 32]);
    OsRng.fill_bytes(seed.as_mut());
    keypair_from_seed(&seed)
}

/// Deterministic keypair from a 32-byte seed (tests, vectors, KEK unwrap).
pub fn keypair_from_seed(seed: &[u8; 32]) -> CreatorKeypair {
    let public_key = public_key_from_seed(seed);
    CreatorKeypair {
        creator_stamp_id: derive_creator_stamp_id(&public_key),
        public_key,
        private_key: Zeroizing::new(*seed),
    }
}

/// Ed25519 public key for a 32-byte seed.
pub fn public_key_from_seed(seed: &[u8; 32]) -> [u8; 32] {
    ed25519_dalek::SigningKey::from_bytes(seed)
        .verifying_key()
        .to_bytes()
}

/// `CBG-` + 4 groups of 4 Crockford-base32 chars from the first 80 bits of
/// `SHA-256("CBG-STAMP-ID-v1\0" ‖ public_key)`.
pub fn derive_creator_stamp_id(public_key: &[u8; 32]) -> String {
    let digest = Sha256::new()
        .chain_update(STAMP_ID_DOMAIN)
        .chain_update(public_key)
        .finalize();
    // 80 bits -> 16 symbols of 5 bits, most significant first.
    let mut acc: u128 = 0;
    for b in &digest[..10] {
        acc = (acc << 8) | u128::from(*b);
    }
    let mut out = String::with_capacity(23);
    out.push_str("CBG");
    for i in 0..16 {
        if i % 4 == 0 {
            out.push('-');
        }
        let shift = 5 * (15 - i);
        out.push(CROCKFORD[((acc >> shift) & 0x1f) as usize] as char);
    }
    out
}

/// `^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$`
pub fn is_valid_creator_stamp_id(id: &str) -> bool {
    let b = id.as_bytes();
    if b.len() != 23 || &b[..3] != b"CBG" {
        return false;
    }
    b[3..].chunks(5).all(|group| {
        group.len() == 5 && group[0] == b'-' && group[1..].iter().all(|c| CROCKFORD.contains(c))
    })
}

pub(crate) fn seed_from_slice(what: &'static str, bytes: &[u8]) -> Result<[u8; 32], CoreError> {
    <[u8; 32]>::try_from(bytes).map_err(|_| CoreError::InvalidLength {
        what,
        expected: 32,
        got: bytes.len(),
    })
}
