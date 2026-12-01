//! Shared cross-language test vectors (`../test-vectors/*.json`). The same
//! files are loaded by `server/tests/test_branch_core_vectors.py`, proving the
//! Python binding is byte-identical to the pure-Rust lib.
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use branch_core_lib::*;
use serde_json::Value;

fn load(name: &str) -> Value {
    let path = format!("{}/../test-vectors/{name}", env!("CARGO_MANIFEST_DIR"));
    serde_json::from_str(&std::fs::read_to_string(&path).expect(&path)).unwrap()
}

fn h(v: &Value) -> Vec<u8> {
    hex::decode(v.as_str().unwrap()).unwrap()
}

fn payload(v: &Value) -> LeasePayload {
    let s = |k: &str| v[k].as_str().unwrap().to_owned();
    LeasePayload {
        kid: s("kid"),
        jti: s("jti"),
        user_id: s("user_id"),
        app_id: s("app_id"),
        device_id_hash: s("device_id_hash"),
        account_status: AccountStatus::parse(&s("account_status")).unwrap(),
        subscription_status: SubscriptionStatus::parse(&s("subscription_status")).unwrap(),
        issued_at: v["issued_at"].as_i64().unwrap(),
        lease_expires_at: v["lease_expires_at"]
            .as_i64()
            .unwrap_or(v["issued_at"].as_i64().unwrap()),
    }
}

#[test]
fn keys_and_stamp_ids() {
    let k = load("keys.json");
    for c in k["creators"].as_array().unwrap() {
        let seed: [u8; 32] = h(&c["seed_hex"]).try_into().unwrap();
        let kp = keypair_from_seed(&seed);
        assert_eq!(kp.public_key.to_vec(), h(&c["public_key_hex"]));
        assert_eq!(kp.creator_stamp_id, c["creator_stamp_id"].as_str().unwrap());
        assert_eq!(derive_creator_stamp_id(&kp.public_key), kp.creator_stamp_id);
    }
    let seed: [u8; 32] = h(&k["server"]["seed_hex"]).try_into().unwrap();
    assert_eq!(
        public_key_from_seed(&seed).to_vec(),
        h(&k["server"]["public_key_hex"])
    );
}

#[test]
fn device_ids() {
    for c in load("device-ids.json")["cases"].as_array().unwrap() {
        let got = derive_device_id_hash(
            c["app_id"].as_str().unwrap(),
            c["machine_id"].as_str().unwrap(),
        )
        .unwrap();
        assert_eq!(got, c["device_id_hash"].as_str().unwrap());
    }
}

#[test]
fn leases_byte_exact_and_verdicts() {
    let v = load("leases.json");
    let seed = h(&v["server_seed_hex"]);
    let server_pk = h(&v["server_public_key_hex"]);
    let other_pk = h(&v["other_public_key_hex"]);
    for lease in v["leases"].as_array().unwrap() {
        let p = payload(&lease["payload"]);
        let token = issue_device_license_lease(&p, &seed).unwrap();
        assert_eq!(token, lease["token"].as_str().unwrap(), "{}", lease["name"]);
        assert_eq!(lease_key_id(&token).as_deref(), Some(p.kid.as_str()));
        for c in lease["checks"].as_array().unwrap() {
            let pk = if c["key"] == "server" {
                &server_pk
            } else {
                &other_pk
            };
            let verdict = verify_device_license_lease(
                &token,
                c["device_id_hash"].as_str().unwrap(),
                pk,
                c["now"].as_i64().unwrap(),
                c["expected_app_id"].as_str(),
            );
            assert_eq!(
                verdict.status.as_str(),
                c["status"].as_str().unwrap(),
                "{} / {}",
                lease["name"],
                c["name"]
            );
            if verdict.status == LeaseStatus::InvalidSignature {
                assert!(verdict.claims.is_none());
            } else {
                assert_eq!(verdict.claims.as_ref(), Some(&p));
            }
        }
    }
}

#[test]
fn invalid_tokens_never_validate() {
    let v = load("leases.json");
    let pk = h(&v["server_public_key_hex"]);
    let dev = v["invalid_tokens_device_id_hash"].as_str().unwrap();
    let now = v["invalid_tokens_now"].as_i64().unwrap();
    for t in v["invalid_tokens"].as_array().unwrap() {
        let verdict =
            verify_device_license_lease(t["token"].as_str().unwrap(), dev, &pk, now, None);
        assert_eq!(
            verdict.status,
            LeaseStatus::InvalidSignature,
            "{}",
            t["name"]
        );
        assert!(verdict.claims.is_none());
    }
}

#[test]
fn issue_errors() {
    let v = load("leases.json");
    let seed = h(&v["server_seed_hex"]);
    for c in v["issue_errors"].as_array().unwrap() {
        assert!(
            issue_device_license_lease(&payload(&c["payload"]), &seed).is_err(),
            "{}",
            c["name"]
        );
    }
    let p = payload(&v["leases"][0]["payload"]);
    assert!(matches!(
        issue_device_license_lease(&p, &seed[..31]),
        Err(CoreError::InvalidLength { .. })
    ));
}

#[test]
fn denial_notices() {
    let v = load("leases.json");
    let seed = h(&v["server_seed_hex"]);
    let pk = h(&v["server_public_key_hex"]);
    for n in v["denial_notices"].as_array().unwrap() {
        let p = payload(&n["payload"]);
        let token = issue_denial_notice(&p, &seed).unwrap();
        assert_eq!(token, n["token"].as_str().unwrap(), "{}", n["name"]);
        let verdict = verify_device_license_lease(
            &token,
            n["device_id_hash"].as_str().unwrap(),
            &pk,
            n["now"].as_i64().unwrap(),
            Some("branch"),
        );
        assert_eq!(
            verdict.status.as_str(),
            n["status"].as_str().unwrap(),
            "{}",
            n["name"]
        );
        let claims = verdict.claims.unwrap();
        assert_eq!(claims.lease_expires_at, claims.issued_at);
        // A notice is never valid, at any time.
        for now in [0, p.issued_at - 1, p.issued_at, i64::MAX] {
            assert_ne!(
                verify_device_license_lease(&token, &p.device_id_hash, &pk, now, None).status,
                LeaseStatus::Valid
            );
        }
    }
}

#[test]
fn manifests() {
    let v = load("manifests.json");
    let seed = h(&v["creator_seed_hex"]);
    let signed = sign_branch_manifest(&v["manifest"], &seed).unwrap();
    assert_eq!(
        signed.manifest_bytes,
        v["manifest_bytes"].as_str().unwrap().as_bytes()
    );
    assert_eq!(signed.signature.to_vec(), h(&v["signature_hex"]));
    for c in v["verify_cases"].as_array().unwrap() {
        let bytes = STANDARD
            .decode(c["manifest_bytes_b64"].as_str().unwrap())
            .unwrap();
        let verdict =
            verify_branch_signature(&bytes, &h(&c["signature_hex"]), &h(&c["public_key_hex"]));
        assert_eq!(
            verdict.as_str(),
            c["verdict"].as_str().unwrap(),
            "{}",
            c["name"]
        );
    }
    for c in v["canonical_cases"].as_array().unwrap() {
        let parsed: Value = serde_json::from_str(c["input"].as_str().unwrap()).unwrap();
        assert_eq!(
            canonical_json(&parsed).unwrap(),
            c["canonical"].as_str().unwrap().as_bytes()
        );
    }
    for c in v["sign_errors"].as_array().unwrap() {
        let e = sign_branch_manifest(&c["manifest"], &seed).unwrap_err();
        let want = match c["error"].as_str().unwrap() {
            "float" => CoreError::FloatNotAllowed,
            "not_object" => CoreError::NotAnObject,
            "missing_stamp_id" => CoreError::MissingStampId,
            "stamp_id_mismatch" => CoreError::StampIdMismatch,
            other => panic!("unknown {other}"),
        };
        assert_eq!(e, want, "{}", c["name"]);
    }
}

#[test]
fn archive() {
    let v = load("archive.json");
    let entries = |c: &Value| -> Vec<(String, Vec<u8>)> {
        c["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| {
                (
                    e["path"].as_str().unwrap().to_owned(),
                    STANDARD.decode(e["content_b64"].as_str().unwrap()).unwrap(),
                )
            })
            .collect()
    };
    let mut by_name = std::collections::HashMap::new();
    for c in v["cases"].as_array().unwrap() {
        let got = compute_branch_archive_hash(&entries(c)).unwrap();
        assert_eq!(got.to_vec(), h(&c["hash_hex"]), "{}", c["name"]);
        by_name.insert(c["name"].as_str().unwrap().to_owned(), got);
    }
    assert_eq!(by_name["base"], by_name["reordered"]);
    assert_ne!(by_name["base"], by_name["renamed"]);
    assert_ne!(by_name["base"], by_name["content-edited"]);
    for c in v["rejects"].as_array().unwrap() {
        let e = compute_branch_archive_hash(&entries(c)).unwrap_err();
        let ok = match c["error"].as_str().unwrap() {
            "duplicate_path" => matches!(e, CoreError::DuplicatePath(_)),
            "unsafe_path" => matches!(e, CoreError::UnsafePath(_)),
            _ => false,
        };
        assert!(ok, "{}: {e:?}", c["name"]);
    }
}
