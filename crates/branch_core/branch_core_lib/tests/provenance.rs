use branch_core_lib::*;
use proptest::prelude::*;
use serde_json::{json, Value};

fn kp() -> CreatorKeypair {
    keypair_from_seed(&[3u8; 32])
}

fn manifest(stamp: &str) -> Value {
    json!({"format_version": 1, "creator_stamp_id": stamp, "pen_name": "Ada", "archive_hash": "00", "signed_at": 1})
}

#[test]
fn archive_hash_properties() {
    let a: Vec<(&str, &[u8])> = vec![("a.md", b"1"), ("b/c.md", b"2")];
    let b: Vec<(&str, &[u8])> = vec![("b/c.md", b"2"), ("a.md", b"1")];
    assert_eq!(
        compute_branch_archive_hash(&a).unwrap(),
        compute_branch_archive_hash(&b).unwrap()
    );
    let renamed: Vec<(&str, &[u8])> = vec![("a2.md", b"1"), ("b/c.md", b"2")];
    assert_ne!(
        compute_branch_archive_hash(&a).unwrap(),
        compute_branch_archive_hash(&renamed).unwrap()
    );
    let edited: Vec<(&str, &[u8])> = vec![("a.md", b"X"), ("b/c.md", b"2")];
    assert_ne!(
        compute_branch_archive_hash(&a).unwrap(),
        compute_branch_archive_hash(&edited).unwrap()
    );
    // Moving content between files changes the hash.
    let swapped: Vec<(&str, &[u8])> = vec![("a.md", b"2"), ("b/c.md", b"1")];
    assert_ne!(
        compute_branch_archive_hash(&a).unwrap(),
        compute_branch_archive_hash(&swapped).unwrap()
    );
    // Length-prefixing: path/content boundary can't be shifted.
    let x: Vec<(&str, &[u8])> = vec![("ab", b"")];
    let y: Vec<(&str, &[u8])> = vec![("a", b"b")];
    assert_ne!(
        compute_branch_archive_hash(&x).unwrap(),
        compute_branch_archive_hash(&y).unwrap()
    );
    assert!(matches!(
        compute_branch_archive_hash(&[("a", b"1".as_slice()), ("a", b"1".as_slice())]),
        Err(CoreError::DuplicatePath(_))
    ));
    for bad in [
        "", "/a", "a/../b", "..", "a\\b", "C:/a", "a//b", "./a", "a/", "a\0b",
    ] {
        assert!(
            matches!(
                compute_branch_archive_hash(&[(bad, b"".as_slice())]),
                Err(CoreError::UnsafePath(_))
            ),
            "{bad:?}"
        );
    }
}

#[test]
fn manifest_round_trip_and_tamper() {
    let k = kp();
    let m = manifest(&k.creator_stamp_id);
    let s = sign_branch_manifest(&m, k.private_key.as_ref()).unwrap();
    assert_eq!(
        verify_branch_signature(&s.manifest_bytes, &s.signature, &k.public_key),
        ManifestVerdict::Valid
    );

    let mut tampered = s.manifest_bytes.clone();
    let pos = tampered.iter().position(|b| *b == b'A').unwrap();
    tampered[pos] = b'B';
    assert_eq!(
        verify_branch_signature(&tampered, &s.signature, &k.public_key),
        ManifestVerdict::InvalidSignature
    );

    // Tampered archive hash inside the manifest -> signature fails.
    let mut m2 = m.clone();
    m2["archive_hash"] = json!("ff");
    let bytes2 = canonical_json(&m2).unwrap();
    assert_eq!(
        verify_branch_signature(&bytes2, &s.signature, &k.public_key),
        ManifestVerdict::InvalidSignature
    );

    let other = keypair_from_seed(&[4u8; 32]);
    assert_eq!(
        verify_branch_signature(&s.manifest_bytes, &s.signature, &other.public_key),
        ManifestVerdict::InvalidSignature
    );
    assert_eq!(
        verify_branch_signature(&s.manifest_bytes, &s.signature[..10], &k.public_key),
        ManifestVerdict::InvalidSignature
    );
}

#[test]
fn stamp_id_mismatch_and_signer_guard() {
    let k = kp();
    let other = keypair_from_seed(&[4u8; 32]);
    let m = manifest(&other.creator_stamp_id);
    assert_eq!(
        sign_branch_manifest(&m, k.private_key.as_ref()).unwrap_err(),
        CoreError::StampIdMismatch
    );
    let bytes = canonical_json(&m).unwrap();
    let sig = __sign_with_domain(MANIFEST_DOMAIN, &bytes, &k.private_key);
    assert_eq!(
        verify_branch_signature(&bytes, &sig, &k.public_key),
        ManifestVerdict::StampIdMismatch
    );
}

#[test]
fn malformed_but_authentic_bytes() {
    let k = kp();
    for bytes in [
        &b"not json"[..],
        b"[1]",
        b"{}",
        br#"{"creator_stamp_id":1}"#,
        br#"{"b":1,"a":2}"#,
        br#"{"a":1.0}"#,
    ] {
        let sig = __sign_with_domain(MANIFEST_DOMAIN, bytes, &k.private_key);
        assert_eq!(
            verify_branch_signature(bytes, &sig, &k.public_key),
            ManifestVerdict::Malformed,
            "{}",
            String::from_utf8_lossy(bytes)
        );
    }
}

#[test]
fn floats_rejected_everywhere() {
    let k = kp();
    for bad in [
        json!(1.5),
        json!([1, 2.0]),
        json!({"x": {"y": 0.1}}),
        json!(1e300),
    ] {
        let mut m = manifest(&k.creator_stamp_id);
        m["bad"] = bad;
        assert_eq!(
            sign_branch_manifest(&m, k.private_key.as_ref()).unwrap_err(),
            CoreError::FloatNotAllowed
        );
        assert_eq!(canonical_json(&m).unwrap_err(), CoreError::FloatNotAllowed);
    }
}

#[test]
fn depth_limit() {
    let mut v = json!(0);
    for _ in 0..100 {
        v = json!([v]);
    }
    assert_eq!(canonical_json(&v).unwrap_err(), CoreError::TooDeep);
}

proptest! {
    #[test]
    fn canonical_json_is_stable_under_key_reordering(
        keys in proptest::collection::btree_set("[a-zA-Z0-9_é]{1,8}", 1..12),
        vals in proptest::collection::vec(any::<i64>(), 12),
        rot in 0usize..12,
    ) {
        let keys: Vec<String> = keys.into_iter().collect();
        let mut fwd = String::from("{");
        for (i, k) in keys.iter().enumerate() {
            if i > 0 { fwd.push(','); }
            fwd.push_str(&format!("{}:{}", serde_json::to_string(k).unwrap(), vals[i]));
        }
        fwd.push('}');
        let mut rotated = keys.clone();
        rotated.rotate_left(rot % keys.len());
        rotated.reverse();
        let idx = |k: &String| keys.iter().position(|x| x == k).unwrap();
        let mut rev = String::from("{ ");
        for (i, k) in rotated.iter().enumerate() {
            if i > 0 { rev.push_str(" , "); }
            rev.push_str(&format!("{} : {}", serde_json::to_string(k).unwrap(), vals[idx(k)]));
        }
        rev.push_str(" }");
        let a: Value = serde_json::from_str(&fwd).unwrap();
        let b: Value = serde_json::from_str(&rev).unwrap();
        prop_assert_eq!(canonical_json(&a).unwrap(), canonical_json(&b).unwrap());
    }

    #[test]
    fn random_manifest_bytes_never_verify(bytes in proptest::collection::vec(any::<u8>(), 0..200),
                                          sig in proptest::collection::vec(any::<u8>(), 0..80)) {
        let k = kp();
        prop_assert_eq!(verify_branch_signature(&bytes, &sig, &k.public_key), ManifestVerdict::InvalidSignature);
    }
}
