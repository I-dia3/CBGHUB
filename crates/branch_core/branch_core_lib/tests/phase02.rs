//! Phase 02: real Branch fixtures, Branch-JSON fidelity, provenance sign /
//! verify / tamper, key rotation, work-for-hire strip, ZIP safety, trees.
use std::io::{Cursor, Write};

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use branch_core_lib::branch::{
    inspect_branch, read_branch, strip_for_work_for_hire, unsigned_strip_plan,
};
use branch_core_lib::jcs::{branch_canonical_json, jcs, record_fingerprint};
use branch_core_lib::provenance::{
    attach_provenance, sign_provenance, verify_branch_file, ProvenanceFacts, ProvenanceStatus,
    SignedProvenance, PROVENANCE_MANIFEST, PROVENANCE_SIGNATURE,
};
use branch_core_lib::stamp_cert::{
    issue_stamp_key_certificate, verify_stamp_key_certificate, AuthorityKey, CertError,
    StampKeyCertificate,
};
use branch_core_lib::tree::{classify, diff, Classification, Tree};
use branch_core_lib::zipio::{read_zip, write_zip, ZipEntry, ZipError, ZipLimits};
use branch_core_lib::*;
use proptest::prelude::*;
use serde_json::Value;
use sha2::{Digest, Sha256};

const T0: i64 = 1_798_761_600;
const DAY: i64 = 86_400;
const FIXTURES: [&str; 3] = [
    "story-schema8.branch",
    "story-schema11.branch",
    "universe-v2.branch",
];

fn dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../test-vectors")
}
fn fixture(name: &str) -> Vec<u8> {
    std::fs::read(dir().join("fixtures").join(name)).unwrap()
}
fn vectors() -> Value {
    serde_json::from_str(&std::fs::read_to_string(dir().join("provenance.json")).unwrap()).unwrap()
}
fn h(v: &Value) -> Vec<u8> {
    hex::decode(v.as_str().unwrap()).unwrap()
}
fn limits() -> ZipLimits {
    ZipLimits::default()
}

struct Keys {
    authority_seed: [u8; 32],
    authorities: Vec<AuthorityKey>,
    stamp_id: String,
    key1: [u8; 32],
    cert1: String,
    key2: [u8; 32],
    cert2: String,
}

fn keys() -> Keys {
    let v = vectors();
    let authority_seed: [u8; 32] = h(&v["authority"]["seed_hex"]).try_into().unwrap();
    Keys {
        authority_seed,
        authorities: vec![AuthorityKey {
            kid: "auth-test-1".into(),
            public_key: public_key_from_seed(&authority_seed),
        }],
        stamp_id: v["stamp"]["creator_stamp_id"].as_str().unwrap().into(),
        key1: h(&v["stamp"]["key1"]["seed_hex"]).try_into().unwrap(),
        cert1: v["stamp"]["key1"]["certificate"].as_str().unwrap().into(),
        key2: h(&v["stamp"]["key2"]["seed_hex"]).try_into().unwrap(),
        cert2: v["stamp"]["key2"]["certificate"].as_str().unwrap().into(),
    }
}

fn facts(bytes: &[u8], k: &Keys, key: u32, signed_at: i64) -> ProvenanceFacts {
    let i = inspect_branch(bytes, &limits()).unwrap();
    ProvenanceFacts {
        app_id: "branch".into(),
        app_version: i.manifest.app_version,
        archive_hash: i.content_root,
        entry_count: i.entries.len() as u64,
        format_version: i.manifest.format_version,
        kind: i.manifest.kind,
        project_id: i.manifest.project_id,
        save_id: i.manifest.save_id,
        schema_version: i.manifest.schema_version,
        creator_stamp_id: k.stamp_id.clone(),
        stamp_key: key,
        pen_name: "Ada Quill".into(),
        signed_at,
    }
}

fn sign(bytes: &[u8], k: &Keys, key: u32, signed_at: i64) -> Vec<u8> {
    let (seed, cert) = if key == 1 {
        (&k.key1, &k.cert1)
    } else {
        (&k.key2, &k.cert2)
    };
    let s = sign_provenance(&facts(bytes, k, key, signed_at), seed, cert).unwrap();
    attach_provenance(bytes, &s, &limits()).unwrap()
}

fn status(bytes: &[u8], k: &Keys) -> ProvenanceStatus {
    verify_branch_file(bytes, &k.authorities, &limits()).status
}

fn edit_entries(bytes: &[u8], f: impl FnOnce(&mut Vec<ZipEntry>)) -> Vec<u8> {
    let mut entries = read_zip(bytes, &limits()).unwrap();
    f(&mut entries);
    write_zip(&entries).unwrap()
}

// ------------------------------------------------------------- vectors ----

#[test]
fn vectors_certificates_and_jcs() {
    let v = vectors();
    let k = keys();
    for (n, seed, cert) in [(1u32, k.key1, &k.cert1), (2, k.key2, &k.cert2)] {
        let nb = v["stamp"][format!("key{n}")]["not_before"]
            .as_i64()
            .unwrap();
        let reissued = issue_stamp_key_certificate(
            &StampKeyCertificate {
                kid: "auth-test-1".into(),
                creator_stamp_id: k.stamp_id.clone(),
                key_number: n,
                public_key: public_key_from_seed(&seed),
                not_before: nb,
                issued_at: nb,
            },
            &k.authority_seed,
        )
        .unwrap();
        assert_eq!(&reissued, cert);
        let c = verify_stamp_key_certificate(cert, &k.authorities).unwrap();
        assert_eq!(
            (c.key_number, c.public_key),
            (n, public_key_from_seed(&seed))
        );
    }
    for c in v["jcs_cases"].as_array().unwrap() {
        let parsed: Value = serde_json::from_str(c["input"].as_str().unwrap()).unwrap();
        assert_eq!(jcs(&parsed).unwrap(), c["jcs"].as_str().unwrap().as_bytes());
        assert_eq!(
            record_fingerprint(&parsed).unwrap().to_vec(),
            h(&c["fingerprint_hex"])
        );
    }
}

#[test]
fn vectors_fixtures_and_signed_file() {
    let v = vectors();
    let k = keys();
    for f in v["fixtures"].as_array().unwrap() {
        let bytes = fixture(f["file"].as_str().unwrap());
        let i = inspect_branch(&bytes, &limits()).unwrap();
        assert_eq!(
            hex::encode(i.content_root),
            f["content_root_hex"].as_str().unwrap()
        );
        assert_eq!(i.entries.len() as u64, f["entry_count"].as_u64().unwrap());
        assert_eq!(i.records.len() as u64, f["record_count"].as_u64().unwrap());
        assert_eq!(i.story_count as u64, f["story_count"].as_u64().unwrap());
        assert_eq!(i.manifest.project_id, f["project_id"].as_str().unwrap());
        assert_eq!(status(&bytes, &k).as_str(), f["status"].as_str().unwrap());
    }
    let s = &v["signed"];
    let src = fixture(s["source"].as_str().unwrap());
    let signed = sign_provenance(
        &facts(&src, &k, 2, s["signed_at"].as_i64().unwrap()),
        &k.key2,
        &k.cert2,
    )
    .unwrap();
    assert_eq!(
        signed.manifest_bytes,
        s["manifest"].as_str().unwrap().as_bytes()
    );
    assert_eq!(
        signed.signature_bytes,
        s["signature"].as_str().unwrap().as_bytes()
    );
    let file = fixture(s["file"].as_str().unwrap());
    assert_eq!(status(&file, &k), ProvenanceStatus::SignedValid);
}

// ----------------------------------------------------- Branch fidelity ----

#[test]
fn branch_canonical_json_reproduces_every_fixture_json_byte_for_byte() {
    for name in FIXTURES {
        let entries = read_branch(&fixture(name), &limits()).unwrap();
        let mut checked = 0;
        for e in entries.iter().filter(|e| e.path.ends_with(".json")) {
            let v: Value = serde_json::from_slice(&e.data).unwrap();
            assert_eq!(
                branch_canonical_json(&v).unwrap(),
                e.data,
                "{name}: {}",
                e.path
            );
            checked += 1;
        }
        assert!(checked >= 2, "{name}");
    }
}

#[test]
fn our_entry_digests_match_branch_manifest_checksums() {
    for name in FIXTURES {
        let bytes = fixture(name);
        let entries = read_branch(&bytes, &limits()).unwrap();
        let manifest: Value = serde_json::from_slice(
            &entries
                .iter()
                .find(|e| e.path == "manifest.json")
                .unwrap()
                .data,
        )
        .unwrap();
        let listed = manifest["entries"].as_object().unwrap();
        let insp = inspect_branch(&bytes, &limits()).unwrap();
        for (path, meta) in listed {
            let d = insp.entries.iter().find(|d| &d.path == path).unwrap();
            assert_eq!(hex::encode(d.sha256), meta["sha256"].as_str().unwrap());
            assert_eq!(d.size, meta["bytes"].as_u64().unwrap());
        }
        // Content root covers manifest.json, mimetype and README.txt too.
        assert_eq!(insp.entries.len(), listed.len() + 3, "{name}");
    }
}

#[test]
fn map_pin_doubles_fingerprint_like_javascript() {
    let insp = inspect_branch(&fixture("story-schema11.branch"), &limits()).unwrap();
    let raw = &read_branch(&fixture("story-schema11.branch"), &limits()).unwrap();
    let story = raw.iter().find(|e| e.path == "data/story.json").unwrap();
    assert!(std::str::from_utf8(&story.data)
        .unwrap()
        .contains("33.333333333333336"));
    let v: Value = serde_json::from_slice(&story.data).unwrap();
    let (key, loc) = v["tables"]["locations"]
        .as_object()
        .unwrap()
        .iter()
        .next()
        .unwrap();
    let jcs_text = String::from_utf8(jcs(loc).unwrap()).unwrap();
    assert!(
        jcs_text.contains("\"xPercent\":33.333333333333336"),
        "{jcs_text}"
    );
    assert!(jcs_text.contains("\"yPercent\":0.30000000000000004"));
    let rec = insp
        .records
        .iter()
        .find(|r| r.key == format!("data/story.json#locations/{key}"))
        .unwrap();
    assert_eq!(rec.fingerprint, record_fingerprint(loc).unwrap());
}

#[test]
fn record_keys_follow_table_specific_keys() {
    let insp = inspect_branch(&fixture("story-schema11.branch"), &limits()).unwrap();
    let story_id = insp.manifest.project_id.clone();
    let keys: Vec<&str> = insp.records.iter().map(|r| r.key.as_str()).collect();
    assert!(keys.contains(&format!("data/story.json#export_settings/{story_id}").as_str()));
    assert!(keys
        .iter()
        .any(|k| k.starts_with("data/story.json#map_images/world_")));
    assert!(keys
        .iter()
        .any(|k| k.starts_with("data/story.json#image_assets/img_")));
    let u = inspect_branch(&fixture("universe-v2.branch"), &limits()).unwrap();
    assert_eq!(u.story_count, 2);
    assert!(u
        .records
        .iter()
        .any(|r| r.key.starts_with("data/universe.json#universes/")));
    assert!(u.records.iter().any(|r| r.key.starts_with("stories/")));
}

// ---------------------------------------------------------- provenance ----

#[test]
fn every_fixture_signs_and_verifies_and_survives_rezip() {
    let k = keys();
    for name in FIXTURES {
        let signed = sign(&fixture(name), &k, 1, T0 + DAY);
        let r = verify_branch_file(&signed, &k.authorities, &limits());
        assert_eq!(
            r.status,
            ProvenanceStatus::SignedValid,
            "{name}: {:?}",
            r.detail
        );
        let f = r.facts.unwrap();
        assert_eq!((f.stamp_key, f.pen_name.as_str()), (1, "Ada Quill"));
        // Re-zipping (other order, other compression) keeps the signature valid.
        let reordered = edit_entries(&signed, |e| e.reverse());
        assert_eq!(status(&reordered, &k), ProvenanceStatus::SignedValid);
    }
}

#[test]
fn any_content_change_is_tampered() {
    let k = keys();
    let signed = sign(&fixture("story-schema11.branch"), &k, 2, T0 + 31 * DAY);
    let paths: Vec<String> = read_zip(&signed, &limits())
        .unwrap()
        .into_iter()
        .map(|e| e.path)
        .filter(|p| !p.starts_with("cbg-provenance/"))
        .collect();
    for p in &paths {
        // (Branch trims `mimetype`, so a trailing space keeps the file readable.)
        let t = edit_entries(&signed, |e| {
            e.iter_mut().find(|x| &x.path == p).unwrap().data.push(b' ')
        });
        assert_eq!(status(&t, &k), ProvenanceStatus::SignedTampered, "{p}");
    }
    let added = edit_entries(&signed, |e| {
        e.push(ZipEntry {
            path: "manuscript/extra.txt".into(),
            data: b"x".to_vec(),
        })
    });
    assert_eq!(status(&added, &k), ProvenanceStatus::SignedTampered);
    let removed = edit_entries(&signed, |e| {
        e.retain(|x| !x.path.starts_with("manuscript/"))
    });
    assert_eq!(status(&removed, &k), ProvenanceStatus::SignedTampered);
}

fn with_provenance(signed: &[u8], f: impl FnOnce(&mut Vec<u8>, &mut Vec<u8>)) -> Vec<u8> {
    edit_entries(signed, |entries| {
        let mut m = entries
            .iter()
            .find(|e| e.path == PROVENANCE_MANIFEST)
            .unwrap()
            .data
            .clone();
        let mut s = entries
            .iter()
            .find(|e| e.path == PROVENANCE_SIGNATURE)
            .unwrap()
            .data
            .clone();
        f(&mut m, &mut s);
        for e in entries.iter_mut() {
            if e.path == PROVENANCE_MANIFEST {
                e.data = m.clone();
            } else if e.path == PROVENANCE_SIGNATURE {
                e.data = s.clone();
            }
        }
    })
}

#[test]
fn forged_or_broken_provenance_is_invalid() {
    let k = keys();
    let signed = sign(&fixture("story-schema8.branch"), &k, 1, T0 + DAY);
    let invalid = |b: &[u8]| assert_eq!(status(b, &k), ProvenanceStatus::SignedInvalid);

    // Edit a signed field and re-canonicalise, without re-signing.
    invalid(&with_provenance(&signed, |m, _| {
        let mut v: Value = serde_json::from_slice(m).unwrap();
        v["pen_name"] = "Someone Else".into();
        *m = canonical_json(&v).unwrap();
    }));
    // Swap in a signature over other bytes.
    invalid(&with_provenance(&signed, |_, s| {
        let mut v: Value = serde_json::from_slice(s).unwrap();
        let other = __sign_with_domain(MANIFEST_DOMAIN, b"other", &k.key1);
        v["signature"] = URL_SAFE_NO_PAD.encode(other).into();
        *s = serde_json::to_vec(&v).unwrap();
    }));
    // A lease-domain signature over the manifest bytes.
    invalid(&with_provenance(&signed, |m, s| {
        let mut v: Value = serde_json::from_slice(s).unwrap();
        v["signature"] = URL_SAFE_NO_PAD
            .encode(__sign_with_domain(LEASE_DOMAIN, m, &k.key1))
            .into();
        *s = serde_json::to_vec(&v).unwrap();
    }));
    // Certificate swapped for key 2's (public key no longer matches).
    invalid(&with_provenance(&signed, |_, s| {
        let mut v: Value = serde_json::from_slice(s).unwrap();
        v["key_certificate"] = k.cert2.clone().into();
        *s = serde_json::to_vec(&v).unwrap();
    }));
    // Garbage signature.json, missing signature.json, extra file.
    invalid(&with_provenance(&signed, |_, s| *s = b"{".to_vec()));
    invalid(&edit_entries(&signed, |e| {
        e.retain(|x| x.path != PROVENANCE_SIGNATURE)
    }));
    invalid(&edit_entries(&signed, |e| {
        e.push(ZipEntry {
            path: "cbg-provenance/note.txt".into(),
            data: vec![],
        })
    }));
    // Unknown authority.
    let stranger = [AuthorityKey {
        kid: "auth-test-1".into(),
        public_key: public_key_from_seed(&[9; 32]),
    }];
    assert_eq!(
        verify_branch_file(&signed, &stranger, &limits()).status,
        ProvenanceStatus::SignedInvalid
    );
    assert_eq!(
        verify_branch_file(&signed, &[], &limits()).status,
        ProvenanceStatus::SignedInvalid
    );
}

#[test]
fn self_issued_certificates_and_stamp_spoofing_fail() {
    let k = keys();
    // An attacker with their own "authority" certifying a key for the victim's stamp id.
    let rogue_seed = [7u8; 32];
    let attacker_key = [8u8; 32];
    let rogue_cert = issue_stamp_key_certificate(
        &StampKeyCertificate {
            kid: "auth-test-1".into(),
            creator_stamp_id: k.stamp_id.clone(),
            key_number: 2,
            public_key: public_key_from_seed(&attacker_key),
            not_before: T0,
            issued_at: T0,
        },
        &rogue_seed,
    )
    .unwrap();
    assert_eq!(
        verify_stamp_key_certificate(&rogue_cert, &k.authorities),
        Err(CertError::BadSignature)
    );
    // Key 1 must be the genesis key: the stamp id derives from it.
    let bad_genesis = StampKeyCertificate {
        kid: "auth-test-1".into(),
        creator_stamp_id: k.stamp_id.clone(),
        key_number: 1,
        public_key: public_key_from_seed(&attacker_key),
        not_before: T0,
        issued_at: T0,
    };
    assert!(issue_stamp_key_certificate(&bad_genesis, &k.authority_seed).is_err());
    // sign_provenance refuses a certificate for another key or stamp.
    let f = facts(&fixture("story-schema8.branch"), &k, 2, T0 + 31 * DAY);
    assert!(sign_provenance(&f, &k.key1, &k.cert2).is_err());
}

#[test]
fn key_rotation_keeps_old_files_valid() {
    let k = keys();
    let old = sign(&fixture("story-schema8.branch"), &k, 1, T0 + DAY);
    let new = sign(&fixture("story-schema8.branch"), &k, 2, T0 + 31 * DAY);
    assert_eq!(status(&old, &k), ProvenanceStatus::SignedValid);
    assert_eq!(status(&new, &k), ProvenanceStatus::SignedValid);
    // Key 2 can't sign before its certificate's not_before.
    let early = sign(&fixture("story-schema8.branch"), &k, 2, T0 + DAY);
    assert_eq!(status(&early, &k), ProvenanceStatus::SignedInvalid);
}

#[test]
fn signature_block_is_minimal_and_deterministic() {
    let k = keys();
    let f = facts(&fixture("story-schema8.branch"), &k, 1, T0 + DAY);
    let a: SignedProvenance = sign_provenance(&f, &k.key1, &k.cert1).unwrap();
    let b = sign_provenance(&f, &k.key1, &k.cert1).unwrap();
    assert_eq!(a, b);
    let v: Value = serde_json::from_slice(&a.signature_bytes).unwrap();
    let mut keys: Vec<&String> = v.as_object().unwrap().keys().collect();
    keys.sort();
    assert_eq!(keys, ["alg", "key_certificate", "public_key", "signature"]);
}

// ------------------------------------------------------ work for hire ----

#[test]
fn work_for_hire_strip() {
    let k = keys();
    let src = fixture("story-schema11.branch");
    assert_eq!(status(&src, &k), ProvenanceStatus::UnsignedClaim);
    let plan = unsigned_strip_plan(&src, &limits()).unwrap();
    assert_eq!(plan.len(), 3, "{plan:?}");
    let stripped = strip_for_work_for_hire(&src, &limits()).unwrap();
    assert_eq!(status(&stripped, &k), ProvenanceStatus::Unsigned);
    // Idempotent; stripping a signed file removes its signature too.
    assert_eq!(
        status(&strip_for_work_for_hire(&stripped, &limits()).unwrap(), &k),
        ProvenanceStatus::Unsigned
    );
    let signed = sign(&src, &k, 2, T0 + 31 * DAY);
    assert_eq!(
        status(&strip_for_work_for_hire(&signed, &limits()).unwrap(), &k),
        ProvenanceStatus::Unsigned
    );
    // Branch's manifest checksums still match every listed entry (Branch would open it).
    let entries = read_branch(&stripped, &limits()).unwrap();
    let manifest: Value = serde_json::from_slice(
        &entries
            .iter()
            .find(|e| e.path == "manifest.json")
            .unwrap()
            .data,
    )
    .unwrap();
    for (path, meta) in manifest["entries"].as_object().unwrap() {
        let e = entries.iter().find(|e| &e.path == path).expect(path);
        assert_eq!(
            hex::encode(Sha256::digest(&e.data)),
            meta["sha256"].as_str().unwrap(),
            "{path}"
        );
        assert_eq!(e.data.len() as u64, meta["bytes"].as_u64().unwrap());
    }
    assert!(!entries.iter().any(|e| e.path == "data/writer-profile.json"));
    let story = entries
        .iter()
        .find(|e| e.path == "data/story.json")
        .unwrap();
    let v: Value = serde_json::from_slice(&story.data).unwrap();
    for es in v["tables"]["export_settings"].as_object().unwrap().values() {
        assert_eq!(
            (es["byline"].as_str(), es["contact_block"].as_str()),
            (Some(""), Some(""))
        );
    }
    // Everything else in the story is untouched (only export_settings changed).
    let before: Value = serde_json::from_slice(
        &read_branch(&src, &limits())
            .unwrap()
            .iter()
            .find(|e| e.path == "data/story.json")
            .unwrap()
            .data,
    )
    .unwrap();
    for (t, rows) in before["tables"].as_object().unwrap() {
        if t != "export_settings" {
            assert_eq!(rows, &v["tables"][t], "{t}");
        }
    }
}

// -------------------------------------------------------- ZIP safety ----

fn raw_zip(files: &[(&str, &[u8])], method: zip::CompressionMethod) -> Vec<u8> {
    let mut w = zip::ZipWriter::new(Cursor::new(Vec::new()));
    for (name, data) in files {
        w.start_file(
            *name,
            zip::write::SimpleFileOptions::default().compression_method(method),
        )
        .unwrap();
        w.write_all(data).unwrap();
    }
    w.finish().unwrap().into_inner()
}

#[test]
fn zip_reader_rejects_unsafe_archives() {
    let l = limits();
    for bad in ["../evil", "/abs", "a\\b", "C:/x", "a//b", "./a"] {
        let z = raw_zip(&[(bad, b"x")], zip::CompressionMethod::Stored);
        assert!(
            matches!(read_zip(&z, &l), Err(ZipError::UnsafePath(_))),
            "{bad}"
        );
    }
    // Duplicate names: patch the second name to equal the first (same length).
    let mut z = raw_zip(
        &[("aa.txt", b"1"), ("bb.txt", b"2")],
        zip::CompressionMethod::Stored,
    );
    while let Some(pos) = z.windows(6).position(|w| w == b"bb.txt") {
        z[pos..pos + 6].copy_from_slice(b"aa.txt");
    }
    assert!(matches!(read_zip(&z, &l), Err(ZipError::Duplicate(_))));
    // ...and a .branch carrying a hidden duplicate is unreadable, never "valid".
    let k0 = keys();
    let mut dup = sign(&fixture("story-schema8.branch"), &k0, 1, T0 + DAY);
    let first = read_zip(&dup, &l)
        .unwrap()
        .into_iter()
        .find(|e| e.path.starts_with("manuscript/"))
        .unwrap();
    let mut entries = read_zip(&dup, &l).unwrap();
    // A same-length sibling ("....txu"), then renamed onto the real name in both headers.
    let sibling = format!("{}u", &first.path[..first.path.len() - 1]);
    entries.push(ZipEntry {
        path: sibling.clone(),
        data: b"forged".to_vec(),
    });
    dup = write_zip(&entries).unwrap();
    while let Some(pos) = dup
        .windows(sibling.len())
        .position(|w| w == sibling.as_bytes())
    {
        dup[pos..pos + sibling.len()].copy_from_slice(first.path.as_bytes());
    }
    assert_eq!(status(&dup, &k0), ProvenanceStatus::Unreadable);
    // Zip bomb: 64 MiB of zeros compresses far beyond 1000:1.
    let zeros = vec![0u8; 64 << 20];
    let bomb = raw_zip(&[("bomb.txt", &zeros)], zip::CompressionMethod::Deflated);
    assert!(matches!(read_zip(&bomb, &l), Err(ZipError::TooLarge(_))));
    // Entry count and total size limits.
    let small = ZipLimits {
        max_entries: 1,
        ..l
    };
    let two = raw_zip(&[("a", b"1"), ("b", b"2")], zip::CompressionMethod::Stored);
    assert!(matches!(read_zip(&two, &small), Err(ZipError::TooLarge(_))));
    let tiny_total = ZipLimits { max_total: 1, ..l };
    assert!(matches!(
        read_zip(&two, &tiny_total),
        Err(ZipError::TooLarge(_))
    ));
    // Not a Branch project.
    let k = keys();
    assert_eq!(status(&two, &k), ProvenanceStatus::Unreadable);
    assert_eq!(status(b"not a zip", &k), ProvenanceStatus::Unreadable);
    assert_eq!(status(&[], &k), ProvenanceStatus::Unreadable);
}

proptest! {
    #![proptest_config(ProptestConfig { cases: 300, .. ProptestConfig::default() })]

    #[test]
    fn random_bytes_never_panic(bytes in proptest::collection::vec(any::<u8>(), 0..2000)) {
        let k = keys();
        prop_assert_eq!(status(&bytes, &k), ProvenanceStatus::Unreadable);
    }

    #[test]
    fn mutated_signed_files_never_verify_as_valid(pos in 0usize..10_000, byte in any::<u8>()) {
        let k = keys();
        let mut b = fixture("generated/story-schema11.signed.branch");
        let i = pos % b.len();
        prop_assume!(b[i] != byte);
        b[i] = byte;
        let st = status(&b, &k);
        // A mutation may land in ZIP metadata (still valid) but never forges content.
        if st == ProvenanceStatus::SignedValid {
            let orig = inspect_branch(&fixture("generated/story-schema11.signed.branch"), &limits()).unwrap();
            let now = inspect_branch(&b, &limits()).unwrap();
            prop_assert_eq!(orig.content_root, now.content_root);
        }
    }
}

// --------------------------------------------------------------- trees ----

fn t(files: &[(&str, u8)], records: &[(&str, u8)]) -> Tree {
    Tree {
        files: files
            .iter()
            .map(|(p, b)| (p.to_string(), [*b; 32]))
            .collect(),
        records: records
            .iter()
            .map(|(k, b)| (k.to_string(), [*b; 32]))
            .collect(),
    }
}

#[test]
fn conflict_classification_table() {
    let base = t(
        &[
            ("manifest.json", 1),
            ("manuscript/s1.txt", 1),
            ("manuscript/s2.txt", 1),
        ],
        &[
            ("data/story.json#characters/c1", 1),
            ("data/story.json#characters/c2", 1),
        ],
    );
    // Disjoint: ours edits s1 + c1, theirs edits s2 + c2 (both rewrote manifest.json).
    let ours = t(
        &[
            ("manifest.json", 2),
            ("manuscript/s1.txt", 2),
            ("manuscript/s2.txt", 1),
        ],
        &[
            ("data/story.json#characters/c1", 2),
            ("data/story.json#characters/c2", 1),
        ],
    );
    let theirs = t(
        &[
            ("manifest.json", 3),
            ("manuscript/s1.txt", 1),
            ("manuscript/s2.txt", 3),
        ],
        &[
            ("data/story.json#characters/c1", 1),
            ("data/story.json#characters/c2", 3),
        ],
    );
    assert!(matches!(
        classify(&base, &ours, &theirs),
        Classification::StaleBase { .. }
    ));
    // Same scene edited differently -> conflict (manifest.json never conflicts).
    let theirs2 = t(
        &[
            ("manifest.json", 3),
            ("manuscript/s1.txt", 9),
            ("manuscript/s2.txt", 1),
        ],
        &[
            ("data/story.json#characters/c1", 1),
            ("data/story.json#characters/c2", 1),
        ],
    );
    match classify(&base, &ours, &theirs2) {
        Classification::Conflict { conflicts, .. } => {
            assert_eq!(
                conflicts.iter().map(|c| c.key.as_str()).collect::<Vec<_>>(),
                ["file:manuscript/s1.txt"]
            );
        }
        other => panic!("{other:?}"),
    }
    // Same record edited differently, and delete vs edit.
    let theirs3 = t(
        &[
            ("manifest.json", 3),
            ("manuscript/s1.txt", 1),
            ("manuscript/s2.txt", 1),
        ],
        &[("data/story.json#characters/c2", 1)],
    );
    match classify(&base, &ours, &theirs3) {
        Classification::Conflict { conflicts, .. } => {
            assert_eq!(conflicts[0].key, "record:data/story.json#characters/c1");
            assert_eq!(conflicts[0].theirs, None);
        }
        other => panic!("{other:?}"),
    }
    // Identical change on both sides is not a conflict.
    assert!(matches!(
        classify(&base, &ours, &ours),
        Classification::StaleBase { .. }
    ));
    // Add/add of the same new path with different content conflicts.
    let mut a = base.clone();
    a.files.insert("assets/images/x.png".into(), [5; 32]);
    let mut b = base.clone();
    b.files.insert("assets/images/x.png".into(), [6; 32]);
    assert!(matches!(
        classify(&base, &a, &b),
        Classification::Conflict { .. }
    ));
    assert_eq!(diff(&base, &base).len(), 0);
}
