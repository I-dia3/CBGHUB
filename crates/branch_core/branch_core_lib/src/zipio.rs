//! The one `.branch` ZIP reader/writer, shared by Branch desktop, Branch web
//! (WASM) and the server, so all three agree on exactly which bytes are "in"
//! a file. In memory only; no filesystem access.
use std::collections::HashSet;
use std::io::{Cursor, Read, Write};

use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipArchive, ZipWriter};

use crate::archive::validate_archive_path;

/// Reader limits. Defaults match what Branch itself accepts, so every file
/// Branch can open is readable here.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ZipLimits {
    /// Maximum number of file entries.
    pub max_entries: usize,
    /// Maximum total uncompressed bytes.
    pub max_total: u64,
    /// Maximum uncompressed bytes for one entry.
    pub max_entry: u64,
    /// Maximum compression ratio for an entry larger than `ratio_threshold`.
    pub max_ratio: u64,
    /// Entries at or below this size are exempt from the ratio check.
    pub ratio_threshold: u64,
}

impl Default for ZipLimits {
    fn default() -> Self {
        const GIB: u64 = 1 << 30;
        Self {
            max_entries: 50_000,
            max_total: 2 * GIB,
            max_entry: GIB,
            max_ratio: 1000,
            ratio_threshold: 1 << 20,
        }
    }
}

/// Why an archive was refused.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum ZipError {
    /// Not a readable ZIP.
    #[error("not a readable zip archive: {0}")]
    NotZip(String),
    /// Limits exceeded (count, size or ratio).
    #[error("archive exceeds limits: {0}")]
    TooLarge(String),
    /// Unsafe or non-normalised entry name.
    #[error("unsafe entry name: {0:?}")]
    UnsafePath(String),
    /// Two entries share a name.
    #[error("duplicate entry name: {0:?}")]
    Duplicate(String),
    /// Encrypted, symlink, or unsupported compression.
    #[error("unsupported entry: {0}")]
    Unsupported(String),
    /// Declared and actual sizes differ, or data is corrupt.
    #[error("damaged entry: {0}")]
    Damaged(String),
}

/// One file inside an archive.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ZipEntry {
    /// Normalised relative path.
    pub path: String,
    /// Uncompressed content.
    pub data: Vec<u8>,
}

/// Read every file entry, enforcing `limits`. Directory entries are skipped.
pub fn read_zip(bytes: &[u8], limits: &ZipLimits) -> Result<Vec<ZipEntry>, ZipError> {
    let mut archive =
        ZipArchive::new(Cursor::new(bytes)).map_err(|e| ZipError::NotZip(e.to_string()))?;
    if archive.len() > limits.max_entries {
        return Err(ZipError::TooLarge(format!("{} entries", archive.len())));
    }
    check_entry_count(bytes, archive.len())?;
    let mut seen = HashSet::new();
    let mut entries = Vec::with_capacity(archive.len());
    let mut total: u64 = 0;
    for i in 0..archive.len() {
        let file = archive
            .by_index(i)
            .map_err(|e| ZipError::Damaged(e.to_string()))?;
        let name = file
            .name()
            .map_err(|_| ZipError::UnsafePath("<non-UTF-8 name>".into()))?
            .into_owned();
        if file.is_dir() {
            continue;
        }
        if file.encrypted() {
            return Err(ZipError::Unsupported(format!("{name}: encrypted")));
        }
        if file.is_symlink() {
            return Err(ZipError::Unsupported(format!("{name}: symlink")));
        }
        if !matches!(
            file.compression(),
            CompressionMethod::Stored | CompressionMethod::Deflated
        ) {
            return Err(ZipError::Unsupported(format!("{name}: compression method")));
        }
        validate_archive_path(&name).map_err(|_| ZipError::UnsafePath(name.clone()))?;
        if !seen.insert(name.clone()) {
            return Err(ZipError::Duplicate(name));
        }
        let declared = file.size();
        if declared > limits.max_entry {
            return Err(ZipError::TooLarge(format!("{name}: {declared} bytes")));
        }
        total = total.saturating_add(declared);
        if total > limits.max_total {
            return Err(ZipError::TooLarge("total uncompressed size".into()));
        }
        let compressed = file.compressed_size().max(1);
        if declared > limits.ratio_threshold && declared / compressed > limits.max_ratio {
            return Err(ZipError::TooLarge(format!("{name}: compression ratio")));
        }
        let mut data = Vec::with_capacity(declared.min(1 << 24) as usize);
        file.take(declared + 1)
            .read_to_end(&mut data)
            .map_err(|e| ZipError::Damaged(format!("{name}: {e}")))?;
        if data.len() as u64 != declared {
            return Err(ZipError::Damaged(format!("{name}: size mismatch")));
        }
        entries.push(ZipEntry { path: name, data });
    }
    Ok(entries)
}

/// Number of entries the central directory declares (EOCD, or ZIP64 EOCD).
/// The `zip` crate silently keeps one of several same-named entries, which
/// would let two readers disagree about a file's content; comparing against
/// the raw count closes that gap.
fn central_directory_count(bytes: &[u8]) -> Option<u64> {
    const EOCD: [u8; 4] = [0x50, 0x4b, 0x05, 0x06];
    const LOC64: [u8; 4] = [0x50, 0x4b, 0x06, 0x07];
    const EOCD64: [u8; 4] = [0x50, 0x4b, 0x06, 0x06];
    let start = bytes.len().saturating_sub(22 + 65_535);
    let pos = (start..=bytes.len().checked_sub(22)?)
        .rev()
        .find(|&i| bytes[i..i + 4] == EOCD)?;
    let total = u16::from_le_bytes([bytes[pos + 10], bytes[pos + 11]]);
    if total != 0xFFFF {
        return Some(u64::from(total));
    }
    let loc = pos.checked_sub(20)?;
    if bytes[loc..loc + 4] != LOC64 {
        return None;
    }
    let off = u64::from_le_bytes(bytes[loc + 8..loc + 16].try_into().ok()?) as usize;
    let rec = bytes.get(off..off + 56)?;
    if rec[0..4] != EOCD64 {
        return None;
    }
    Some(u64::from_le_bytes(rec[32..40].try_into().ok()?))
}

fn check_entry_count(bytes: &[u8], parsed: usize) -> Result<(), ZipError> {
    match central_directory_count(bytes) {
        Some(n) if n == parsed as u64 => Ok(()),
        Some(_) => Err(ZipError::Duplicate("(central directory)".into())),
        None => Err(ZipError::NotZip("end of central directory".into())),
    }
}

fn is_stored(path: &str) -> bool {
    path == "mimetype" || path.starts_with("assets/")
}

/// Write a `.branch` ZIP the way Branch does: `mimetype` first and stored,
/// assets stored, everything else Deflate. Entry order otherwise preserved.
/// ZIP timestamps are fixed (they are not part of any hash).
pub fn write_zip(entries: &[ZipEntry]) -> Result<Vec<u8>, ZipError> {
    let mut ordered: Vec<&ZipEntry> = entries.iter().filter(|e| e.path == "mimetype").collect();
    ordered.extend(entries.iter().filter(|e| e.path != "mimetype"));
    let mut w = ZipWriter::new(Cursor::new(Vec::new()));
    for e in ordered {
        validate_archive_path(&e.path).map_err(|_| ZipError::UnsafePath(e.path.clone()))?;
        let method = if is_stored(&e.path) {
            CompressionMethod::Stored
        } else {
            CompressionMethod::Deflated
        };
        let opts = SimpleFileOptions::default()
            .compression_method(method)
            .last_modified_time(zip::DateTime::default());
        w.start_file(e.path.as_str(), opts)
            .map_err(|err| ZipError::Damaged(err.to_string()))?;
        w.write_all(&e.data)
            .map_err(|err| ZipError::Damaged(err.to_string()))?;
    }
    let cursor = w.finish().map_err(|e| ZipError::Damaged(e.to_string()))?;
    Ok(cursor.into_inner())
}
