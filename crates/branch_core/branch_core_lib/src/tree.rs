//! Revision trees and deterministic conflict classification (spec §4.4).
//!
//! Keys: `file:<path>` for every entry, `record:<source>#<table>/<key>` for
//! every entity record. Volatile files (Branch's manifest and table files,
//! which change on every save) are compared record by record, never as files.
use std::collections::{BTreeMap, BTreeSet};

use crate::branch::is_volatile_file;

/// A revision: entry hashes and record fingerprints.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Tree {
    /// `path -> SHA-256(content)`.
    pub files: BTreeMap<String, [u8; 32]>,
    /// `<source>#<table>/<key> -> fingerprint`.
    pub records: BTreeMap<String, [u8; 32]>,
}

/// Value of a key on one side (`None` = absent / deleted).
pub type Side = Option<[u8; 32]>;

impl Tree {
    fn keyed(&self) -> BTreeMap<String, [u8; 32]> {
        let mut out = BTreeMap::new();
        for (p, h) in &self.files {
            out.insert(format!("file:{p}"), *h);
        }
        for (k, h) in &self.records {
            out.insert(format!("record:{k}"), *h);
        }
        out
    }
}

/// Keys whose value differs between `from` and `to`, with both sides.
pub fn diff(from: &Tree, to: &Tree) -> BTreeMap<String, (Side, Side)> {
    let a = from.keyed();
    let b = to.keyed();
    let keys: BTreeSet<&String> = a.keys().chain(b.keys()).collect();
    keys.into_iter()
        .filter_map(|k| {
            let (x, y) = (a.get(k).copied(), b.get(k).copied());
            (x != y).then(|| (k.clone(), (x, y)))
        })
        .collect()
}

/// A key both sides changed, differently.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Conflict {
    /// The key.
    pub key: String,
    /// Value at the common base.
    pub base: Side,
    /// Value the pusher has.
    pub ours: Side,
    /// Value the server head has.
    pub theirs: Side,
}

/// Outcome of a push whose base is behind the head.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Classification {
    /// Disjoint changes: pull `theirs`, merge trivially, push again.
    StaleBase {
        /// Server-side changes since the base.
        theirs: BTreeMap<String, (Side, Side)>,
    },
    /// Overlapping, different changes.
    Conflict {
        /// Server-side changes since the base.
        theirs: BTreeMap<String, (Side, Side)>,
        /// Conflicting keys.
        conflicts: Vec<Conflict>,
    },
}

fn overlap_candidate(key: &str) -> bool {
    key.strip_prefix("file:")
        .is_none_or(|p| !is_volatile_file(p))
}

/// Classify a push from `base` (`ours`) against the server head (`theirs`).
pub fn classify(base: &Tree, ours: &Tree, theirs: &Tree) -> Classification {
    let mine = diff(base, ours);
    let server = diff(base, theirs);
    let conflicts: Vec<Conflict> = mine
        .iter()
        .filter(|(k, _)| overlap_candidate(k))
        .filter_map(|(k, (b, o))| {
            let (_, t) = server.get(k)?;
            (o != t).then(|| Conflict {
                key: k.clone(),
                base: *b,
                ours: *o,
                theirs: *t,
            })
        })
        .collect();
    if conflicts.is_empty() {
        Classification::StaleBase { theirs: server }
    } else {
        Classification::Conflict {
            theirs: server,
            conflicts,
        }
    }
}
