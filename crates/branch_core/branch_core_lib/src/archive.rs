//! Order-independent, path-sensitive `.branch` archive hash.
//!
//! `SHA-256("CBG-ARCHIVE-v1\0" ‖ u64be(count) ‖ for each entry sorted by UTF-8
//! path bytes: u64be(len(path)) ‖ path ‖ SHA-256(content))`
use sha2::{Digest, Sha256};

use crate::{CoreError, ARCHIVE_DOMAIN};

/// Reject paths that are empty, absolute, contain `\`, `:`, NUL, or an
/// empty / `.` / `..` segment.
pub fn validate_archive_path(path: &str) -> Result<(), CoreError> {
    let bad = path.is_empty()
        || path.starts_with('/')
        || path.contains(['\\', ':', '\0'])
        || path
            .split('/')
            .any(|seg| seg.is_empty() || seg == "." || seg == "..");
    if bad {
        Err(CoreError::UnsafePath(path.to_owned()))
    } else {
        Ok(())
    }
}

/// Hash the archive entries (excluding the manifest/signature files, which the
/// caller omits). Fails on unsafe or duplicate paths.
pub fn compute_branch_archive_hash<P, C>(entries: &[(P, C)]) -> Result<[u8; 32], CoreError>
where
    P: AsRef<str>,
    C: AsRef<[u8]>,
{
    let digests: Vec<(&str, [u8; 32])> = entries
        .iter()
        .map(|(p, c)| (p.as_ref(), Sha256::digest(c.as_ref()).into()))
        .collect();
    archive_hash_from_digests(&digests)
}

/// The same content root from `(path, SHA-256(content))` pairs, for callers
/// (the sync server) that hold content hashes rather than content.
pub fn archive_hash_from_digests<P: AsRef<str>>(
    entries: &[(P, [u8; 32])],
) -> Result<[u8; 32], CoreError> {
    let mut items: Vec<(&[u8], [u8; 32])> = Vec::with_capacity(entries.len());
    for (path, digest) in entries {
        let path = path.as_ref();
        validate_archive_path(path)?;
        items.push((path.as_bytes(), *digest));
    }
    items.sort_unstable_by(|a, b| a.0.cmp(b.0));
    if let Some(w) = items.windows(2).find(|w| w[0].0 == w[1].0) {
        return Err(CoreError::DuplicatePath(
            String::from_utf8_lossy(w[0].0).into_owned(),
        ));
    }
    let mut h = Sha256::new();
    h.update(ARCHIVE_DOMAIN);
    h.update((items.len() as u64).to_be_bytes());
    for (path, digest) in &items {
        h.update((path.len() as u64).to_be_bytes());
        h.update(path);
        h.update(digest);
    }
    Ok(h.finalize().into())
}
