//! Regenerates `crates/branch_core/test-vectors/*.json`.
//!
//! `cargo run -p branch_core_lib --example gen_test_vectors -- ../test-vectors`
//!
//! Everything is derived from fixed labels, and Ed25519 signatures are
//! deterministic, so re-running produces byte-identical files. `cargo test`
//! fails if the committed vectors drift from what the code produces.
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use base64::Engine;
use branch_core_lib::*;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const T0: i64 = 1_798_761_600; // 2027-01-01T00:00:00Z
const DAY: i64 = 86_400;

fn seed(label: &str) -> [u8; 32] {
    Sha256::digest(format!("cbg-test-vector:{label}")).into()
}

fn payload_json(p: &LeasePayload) -> Value {
    json!({
        "kid": p.kid, "jti": p.jti, "user_id": p.user_id, "app_id": p.app_id,
        "device_id_hash": p.device_id_hash,
        "account_status": p.account_status.as_str(),
        "subscription_status": p.subscription_status.as_str(),
        "issued_at": p.issued_at, "lease_expires_at": p.lease_expires_at,
    })
}

fn base_payload() -> LeasePayload {
    LeasePayload {
        kid: "test-2027-01".into(),
        jti: "00000000-0000-4000-8000-000000000001".into(),
        user_id: "11111111-1111-4111-8111-111111111111".into(),
        app_id: "branch".into(),
        device_id_hash: derive_device_id_hash("branch", "MACHINE-A").unwrap(),
        account_status: AccountStatus::Active,
        subscription_status: SubscriptionStatus::Trial,
        issued_at: T0,
        lease_expires_at: T0 + 14 * DAY,
    }
}

fn tamper_payload(token: &str, edit: impl FnOnce(&mut Value)) -> String {
    let parts: Vec<&str> = token.split('.').collect();
    let mut v: Value = serde_json::from_slice(&URL_SAFE_NO_PAD.decode(parts[1]).unwrap()).unwrap();
    edit(&mut v);
    // serde_json::Map is sorted, so field order differs too — still must fail.
    let b = URL_SAFE_NO_PAD.encode(serde_json::to_vec(&v).unwrap());
    format!("{}.{}.{}", parts[0], b, parts[2])
}

fn main() {
    let out = std::env::args()
        .nth(1)
        .expect("usage: gen_test_vectors <dir>");
    let out = std::path::Path::new(&out);
    let write = |name: &str, v: &Value| {
        let mut s = serde_json::to_string_pretty(v).unwrap();
        s.push('\n');
        std::fs::write(out.join(name), s).unwrap();
    };

    let server_seed = seed("server-signing-key");
    let server_pk = public_key_from_seed(&server_seed);
    let other_seed = seed("other-server-key");
    let other_pk = public_key_from_seed(&other_seed);

    // ---- keys ---------------------------------------------------------------
    let creators: Vec<Value> = (0..3)
        .map(|i| {
            let s = seed(&format!("creator-{i}"));
            let kp = keypair_from_seed(&s);
            json!({
                "seed_hex": hex::encode(s),
                "public_key_hex": hex::encode(kp.public_key),
                "creator_stamp_id": kp.creator_stamp_id,
            })
        })
        .collect();
    write(
        "keys.json",
        &json!({
            "description": "Fixed-seed Ed25519 keys. seed = SHA-256('cbg-test-vector:<label>').",
            "server": {"kid": "test-2027-01", "seed_hex": hex::encode(server_seed), "public_key_hex": hex::encode(server_pk)},
            "other_server": {"kid": "test-other", "seed_hex": hex::encode(other_seed), "public_key_hex": hex::encode(other_pk)},
            "creators": creators,
        }),
    );

    // ---- device ids ---------------------------------------------------------
    let dev_cases: Vec<Value> = [
        ("branch", "MACHINE-A"),
        ("branch", "MACHINE-B"),
        ("other-app", "MACHINE-A"),
        ("branch", "4c4c4544-0042-3510-8051-b4c04f4e3632"),
    ]
    .iter()
    .map(|(a, m)| json!({"app_id": a, "machine_id": m, "device_id_hash": derive_device_id_hash(a, m).unwrap()}))
    .collect();
    write("device-ids.json", &json!({"cases": dev_cases}));

    // ---- leases -------------------------------------------------------------
    let dev_a = derive_device_id_hash("branch", "MACHINE-A").unwrap();
    let dev_b = derive_device_id_hash("branch", "MACHINE-B").unwrap();
    let exp = T0 + 14 * DAY;

    let mut leases = Vec::new();
    let mut add_lease = |name: &str, p: LeasePayload, checks: Vec<Value>| {
        let token = issue_device_license_lease(&p, &server_seed).unwrap();
        leases.push(
            json!({"name": name, "payload": payload_json(&p), "token": token, "checks": checks}),
        );
        token
    };
    let chk = |name: &str, dev: &str, now: i64, app: Option<&str>, key: &str, status: &str| json!({"name": name, "device_id_hash": dev, "now": now, "expected_app_id": app, "key": key, "status": status});

    let base = base_payload();
    let base_token = add_lease(
        "trial-active",
        base.clone(),
        vec![
            chk("valid-at-issue", &dev_a, T0, None, "server", "valid"),
            chk(
                "valid-with-app",
                &dev_a,
                T0,
                Some("branch"),
                "server",
                "valid",
            ),
            chk(
                "valid-one-second-before-expiry",
                &dev_a,
                exp - 1,
                None,
                "server",
                "valid",
            ),
            chk("expired-at-expiry", &dev_a, exp, None, "server", "expired"),
            chk(
                "expired-after",
                &dev_a,
                exp + 3600,
                None,
                "server",
                "expired",
            ),
            chk(
                "other-device",
                &dev_b,
                T0,
                None,
                "server",
                "device_mismatch",
            ),
            chk(
                "other-device-beats-expiry",
                &dev_b,
                exp + 1,
                None,
                "server",
                "device_mismatch",
            ),
            chk(
                "other-app",
                &dev_a,
                T0,
                Some("other-app"),
                "server",
                "device_mismatch",
            ),
            chk(
                "other-app-beats-expiry",
                &dev_a,
                exp + 1,
                Some("other-app"),
                "server",
                "device_mismatch",
            ),
            chk("wrong-key", &dev_a, T0, None, "other", "invalid_signature"),
        ],
    );
    for (i, st) in [
        AccountStatus::Paused,
        AccountStatus::Frozen,
        AccountStatus::LockedOut,
    ]
    .into_iter()
    .enumerate()
    {
        let mut p = base.clone();
        p.jti = format!("00000000-0000-4000-8000-00000000001{i}");
        p.account_status = st;
        add_lease(
            &format!("account-{}", st.as_str()),
            p,
            vec![
                chk(
                    "paused-beats-expiry",
                    &dev_a,
                    exp + 1,
                    None,
                    "server",
                    "account_paused",
                ),
                chk(
                    "mismatch-beats-paused",
                    &dev_b,
                    T0,
                    None,
                    "server",
                    "device_mismatch",
                ),
            ],
        );
    }
    for (i, st) in [
        SubscriptionStatus::Active,
        SubscriptionStatus::PastDue,
        SubscriptionStatus::Comped,
        SubscriptionStatus::Canceled,
    ]
    .into_iter()
    .enumerate()
    {
        let mut p = base.clone();
        p.jti = format!("00000000-0000-4000-8000-00000000002{i}");
        p.subscription_status = st;
        let s = if st == SubscriptionStatus::Canceled {
            "account_paused"
        } else {
            "valid"
        };
        add_lease(
            &format!("subscription-{}", st.as_str()),
            p,
            vec![chk("at-issue", &dev_a, T0, Some("branch"), "server", s)],
        );
    }

    // Invalid tokens: all must verify as invalid_signature with dev_a/server key.
    let parts: Vec<&str> = base_token.split('.').collect();
    let flip = |s: &str, idx: usize| -> String {
        let mut b = s.as_bytes().to_vec();
        b[idx] = if b[idx] == b'A' { b'B' } else { b'A' };
        String::from_utf8(b).unwrap()
    };
    let other_token = {
        let mut p = base.clone();
        p.jti = "00000000-0000-4000-8000-000000000099".into();
        issue_device_license_lease(&p, &server_seed).unwrap()
    };
    let other_sig = other_token.split('.').nth(2).unwrap();
    let mut invalid = vec![
        ("empty", String::new()),
        ("prefix-only", "CBGL1".into()),
        ("wrong-prefix", format!("CBGL2.{}.{}", parts[1], parts[2])),
        (
            "lowercase-prefix",
            format!("cbgl1.{}.{}", parts[1], parts[2]),
        ),
        ("two-parts", format!("CBGL1.{}", parts[1])),
        ("four-parts", format!("{base_token}.AAAA")),
        (
            "payload-byte-flipped",
            format!("CBGL1.{}.{}", flip(parts[1], 10), parts[2]),
        ),
        (
            "signature-byte-flipped",
            format!("CBGL1.{}.{}", parts[1], flip(parts[2], 5)),
        ),
        (
            "signature-truncated",
            format!("CBGL1.{}.{}", parts[1], &parts[2][..parts[2].len() - 4]),
        ),
        (
            "signature-from-other-lease",
            format!("CBGL1.{}.{}", parts[1], other_sig),
        ),
        ("bad-base64", format!("CBGL1.{}!.{}", parts[1], parts[2])),
        ("padded-base64", format!("CBGL1.{}=.{}", parts[1], parts[2])),
        ("non-ascii", format!("CBGL1.{}é.{}", parts[1], parts[2])),
        (
            "truncated-token",
            base_token[..base_token.len() / 2].to_string(),
        ),
        (
            "oversized",
            format!("CBGL1.{}.{}", "A".repeat(MAX_TOKEN_LEN), parts[2]),
        ),
        ("whitespace", format!(" {base_token}")),
        ("manifest-signature-as-lease", {
            let sig = __sign_with_domain(MANIFEST_DOMAIN, parts[1].as_bytes(), &server_seed);
            format!("CBGL1.{}.{}", parts[1], URL_SAFE_NO_PAD.encode(sig))
        }),
        ("not-json-but-signed", {
            let b = URL_SAFE_NO_PAD.encode(b"not json");
            let sig = __sign_with_domain(LEASE_DOMAIN, b.as_bytes(), &server_seed);
            format!("CBGL1.{b}.{}", URL_SAFE_NO_PAD.encode(sig))
        }),
        ("unknown-version-but-signed", {
            let mut v = payload_json(&base);
            let obj = v.as_object_mut().unwrap();
            obj.insert("v".into(), json!(2));
            let b = URL_SAFE_NO_PAD.encode(serde_json::to_vec(&v).unwrap());
            let sig = __sign_with_domain(LEASE_DOMAIN, b.as_bytes(), &server_seed);
            format!("CBGL1.{b}.{}", URL_SAFE_NO_PAD.encode(sig))
        }),
    ]
    .into_iter()
    .map(|(n, t)| json!({"name": n, "token": t}))
    .collect::<Vec<_>>();
    for (field, value) in [
        ("lease_expires_at", json!(exp + 365 * DAY)),
        ("account_status", json!("active")),
        ("subscription_status", json!("comped")),
        ("device_id_hash", json!(dev_b)),
        ("user_id", json!("22222222-2222-4222-8222-222222222222")),
        ("app_id", json!("other-app")),
        ("kid", json!("test-other")),
    ] {
        let t = tamper_payload(&base_token, |v| {
            v[field] = value;
        });
        invalid.push(json!({"name": format!("edited-{field}-not-resigned"), "token": t}));
    }

    // Issue-time validation errors.
    let bad_issue: Vec<Value> = [
        ("expiry-equals-issue", {
            let mut p = base.clone();
            p.lease_expires_at = p.issued_at;
            p
        }),
        ("expiry-before-issue", {
            let mut p = base.clone();
            p.lease_expires_at = p.issued_at - 1;
            p
        }),
        ("uppercase-device-hash", {
            let mut p = base.clone();
            p.device_id_hash = p.device_id_hash.to_uppercase();
            p
        }),
        ("short-device-hash", {
            let mut p = base.clone();
            p.device_id_hash.truncate(63);
            p
        }),
        ("jti-not-uuid", {
            let mut p = base.clone();
            p.jti = "lease-1".into();
            p
        }),
        ("empty-kid", {
            let mut p = base.clone();
            p.kid = String::new();
            p
        }),
        ("bad-app-id", {
            let mut p = base.clone();
            p.app_id = "Branch App".into();
            p
        }),
    ]
    .into_iter()
    .map(|(n, p)| json!({"name": n, "payload": payload_json(&p)}))
    .collect();

    // Denial notices.
    let notices: Vec<Value> = [
        ("staff-pause", AccountStatus::Paused, SubscriptionStatus::Active, "account_paused"),
        ("staff-freeze", AccountStatus::Frozen, SubscriptionStatus::Active, "account_paused"),
        ("staff-lockout", AccountStatus::LockedOut, SubscriptionStatus::Trial, "account_paused"),
        ("subscription-canceled", AccountStatus::Active, SubscriptionStatus::Canceled, "account_paused"),
        ("trial-ended", AccountStatus::Active, SubscriptionStatus::Trial, "expired"),
        ("device-revoked", AccountStatus::Active, SubscriptionStatus::Active, "expired"),
    ]
    .into_iter()
    .enumerate()
    .map(|(i, (n, a, s, verdict))| {
        let mut p = base.clone();
        p.jti = format!("00000000-0000-4000-8000-00000000003{i}");
        p.account_status = a;
        p.subscription_status = s;
        p.issued_at = T0 + 30 * DAY;
        let token = issue_denial_notice(&p, &server_seed).unwrap();
        let mut pj = payload_json(&p);
        pj.as_object_mut().unwrap().remove("lease_expires_at");
        json!({"name": n, "payload": pj, "token": token, "device_id_hash": dev_a, "now": p.issued_at, "status": verdict})
    })
    .collect();

    write(
        "leases.json",
        &json!({
            "description": "Lease issue/verify vectors. Tokens are byte-exact (Ed25519 is deterministic).",
            "server_kid": "test-2027-01",
            "server_seed_hex": hex::encode(server_seed),
            "server_public_key_hex": hex::encode(server_pk),
            "other_public_key_hex": hex::encode(other_pk),
            "leases": leases,
            "invalid_tokens": invalid,
            "invalid_tokens_device_id_hash": dev_a,
            "invalid_tokens_now": T0,
            "issue_errors": bad_issue,
            "denial_notices": notices,
        }),
    );

    // ---- manifests ----------------------------------------------------------
    let c0 = keypair_from_seed(&seed("creator-0"));
    let c1 = keypair_from_seed(&seed("creator-1"));
    let files: Vec<(&str, &[u8])> = vec![
        ("story.json", b"{\"title\":\"The Long Branch\"}"),
        ("chapters/001.md", b"# Chapter One\n\nIt began with a seed."),
        ("assets/cover.png", &[0x89, b'P', b'N', b'G', 0, 1, 2, 3]),
    ];
    let archive_hash = compute_branch_archive_hash(&files).unwrap();
    let manifest = json!({
        "format_version": 1,
        "app_id": "branch",
        "creator_stamp_id": c0.creator_stamp_id,
        "pen_name": "Ada Quill",
        "story_id": "33333333-3333-4333-8333-333333333333",
        "signed_at": T0,
        "archive_hash": hex::encode(archive_hash),
        "unicode": "naïve — ✓",
        "nested": {"b": [3, -1, true, null], "a": {"z": 0, "y": "x"}},
    });
    let signed = sign_branch_manifest(&manifest, c0.private_key.as_ref()).unwrap();
    let mb = String::from_utf8(signed.manifest_bytes.clone()).unwrap();
    let sig_hex = hex::encode(signed.signature);

    let mismatch_manifest = {
        let mut m = manifest.clone();
        m["creator_stamp_id"] = json!(c1.creator_stamp_id);
        canonical_json(&m).unwrap()
    };
    let mismatch_sig = __sign_with_domain(MANIFEST_DOMAIN, &mismatch_manifest, &c0.private_key);
    let non_canonical = br#"{"creator_stamp_id": "X"}"#.to_vec();
    let non_canonical_sig = __sign_with_domain(MANIFEST_DOMAIN, &non_canonical, &c0.private_key);
    let lease_domain_sig =
        __sign_with_domain(LEASE_DOMAIN, &signed.manifest_bytes, &c0.private_key);
    let tampered = mb.replace("Ada Quill", "Bob Quill");

    let case = |name: &str, bytes: &[u8], sig: &[u8], pk: &[u8], verdict: &str| json!({"name": name, "manifest_bytes_b64": STANDARD.encode(bytes), "signature_hex": hex::encode(sig), "public_key_hex": hex::encode(pk), "verdict": verdict});
    let verify_cases = vec![
        case(
            "valid",
            &signed.manifest_bytes,
            &signed.signature,
            &c0.public_key,
            "valid",
        ),
        case(
            "tampered-bytes",
            tampered.as_bytes(),
            &signed.signature,
            &c0.public_key,
            "invalid_signature",
        ),
        case(
            "wrong-key",
            &signed.manifest_bytes,
            &signed.signature,
            &c1.public_key,
            "invalid_signature",
        ),
        case(
            "short-signature",
            &signed.manifest_bytes,
            &signed.signature[..63],
            &c0.public_key,
            "invalid_signature",
        ),
        case(
            "lease-domain-signature",
            &signed.manifest_bytes,
            &lease_domain_sig,
            &c0.public_key,
            "invalid_signature",
        ),
        case(
            "stamp-id-mismatch",
            &mismatch_manifest,
            &mismatch_sig,
            &c0.public_key,
            "stamp_id_mismatch",
        ),
        case(
            "non-canonical-but-signed",
            &non_canonical,
            &non_canonical_sig,
            &c0.public_key,
            "malformed",
        ),
    ];

    let canonical_cases: Vec<Value> = [
        r#"{"b":1,"a":2}"#,
        r#"{ "a" : 2 , "b" : 1 }"#,
        r#"{"z":{"d":[1,{"y":2,"x":1}],"c":null},"a":"é"}"#,
        r#"{"n":-9007199254740993,"m":18446744073709551615}"#,
    ]
    .iter()
    .map(|s| {
        let v: Value = serde_json::from_str(s).unwrap();
        json!({"input": s, "canonical": String::from_utf8(canonical_json(&v).unwrap()).unwrap()})
    })
    .collect();

    write(
        "manifests.json",
        &json!({
            "description": "Manifest signing vectors. Fields are provisional (Phase 02); mechanics are locked.",
            "creator_seed_hex": hex::encode(seed("creator-0")),
            "creator_public_key_hex": hex::encode(c0.public_key),
            "manifest": manifest,
            "manifest_bytes": mb,
            "signature_hex": sig_hex,
            "verify_cases": verify_cases,
            "canonical_cases": canonical_cases,
            "sign_errors": [
                {"name": "float", "manifest": {"creator_stamp_id": c0.creator_stamp_id, "x": 1.5}, "error": "float"},
                {"name": "not-object", "manifest": [1, 2], "error": "not_object"},
                {"name": "missing-stamp-id", "manifest": {"pen_name": "x"}, "error": "missing_stamp_id"},
                {"name": "stamp-id-of-other-key", "manifest": {"creator_stamp_id": c1.creator_stamp_id}, "error": "stamp_id_mismatch"},
            ],
        }),
    );

    // ---- archive ------------------------------------------------------------
    let e = |p: &str, c: &[u8]| json!({"path": p, "content_b64": STANDARD.encode(c)});
    let reordered: Vec<(&str, &[u8])> = files.iter().rev().cloned().collect();
    let renamed: Vec<(&str, &[u8])> = vec![files[0], ("chapters/002.md", files[1].1), files[2]];
    let edited: Vec<(&str, &[u8])> = vec![
        files[0],
        ("chapters/001.md", b"# Chapter One\n\nIt began with a tree."),
        files[2],
    ];
    let as_entries = |fs: &[(&str, &[u8])]| fs.iter().map(|(p, c)| e(p, c)).collect::<Vec<_>>();
    let hash_case = |name: &str, fs: &[(&str, &[u8])]| json!({"name": name, "entries": as_entries(fs), "hash_hex": hex::encode(compute_branch_archive_hash(fs).unwrap())});
    let empty: Vec<(&str, &[u8])> = vec![];
    let unicode: Vec<(&str, &[u8])> = vec![("Zed.md", b"z"), ("a.md", b"a"), ("ä.md", b"u")];
    write(
        "archive.json",
        &json!({
            "description": "Archive hash vectors. 'reordered' must equal 'base'.",
            "cases": [
                hash_case("base", &files),
                hash_case("reordered", &reordered),
                hash_case("renamed", &renamed),
                hash_case("content-edited", &edited),
                hash_case("empty", &empty),
                hash_case("utf8-byte-order", &unicode),
            ],
            "rejects": [
                {"name": "duplicate", "entries": [e("a.md", b"1"), e("a.md", b"2")], "error": "duplicate_path"},
                {"name": "dotdot", "entries": [e("../evil", b"x")], "error": "unsafe_path"},
                {"name": "inner-dotdot", "entries": [e("a/../b", b"x")], "error": "unsafe_path"},
                {"name": "absolute", "entries": [e("/etc/passwd", b"x")], "error": "unsafe_path"},
                {"name": "backslash", "entries": [e("a\\b", b"x")], "error": "unsafe_path"},
                {"name": "drive", "entries": [e("C:/x", b"x")], "error": "unsafe_path"},
                {"name": "empty-segment", "entries": [e("a//b", b"x")], "error": "unsafe_path"},
                {"name": "dot-segment", "entries": [e("./a", b"x")], "error": "unsafe_path"},
                {"name": "trailing-slash", "entries": [e("a/", b"x")], "error": "unsafe_path"},
                {"name": "empty", "entries": [e("", b"x")], "error": "unsafe_path"},
            ],
        }),
    );

    phase02_vectors(out, &write);
}

/// Phase 02: certificates, JCS, Branch fixtures, signed provenance.
fn phase02_vectors(out: &std::path::Path, write: &dyn Fn(&str, &Value)) {
    use branch_core_lib::branch::{inspect_branch, strip_for_work_for_hire};
    use branch_core_lib::jcs::{jcs, record_fingerprint};
    use branch_core_lib::provenance::{
        attach_provenance, sign_provenance, verify_branch_file, ProvenanceFacts,
    };
    use branch_core_lib::stamp_cert::{
        issue_stamp_key_certificate, AuthorityKey, StampKeyCertificate,
    };
    use branch_core_lib::zipio::ZipLimits;

    let limits = ZipLimits::default();
    let authority_seed = seed("stamp-authority-1");
    let authority_pk = public_key_from_seed(&authority_seed);
    let genesis = keypair_from_seed(&seed("creator-0"));
    let key2_seed = seed("creator-0-key-2");
    let key2_pk = public_key_from_seed(&key2_seed);
    let cert = |n: u32, pk: [u8; 32], nb: i64| {
        issue_stamp_key_certificate(
            &StampKeyCertificate {
                kid: "auth-test-1".into(),
                creator_stamp_id: genesis.creator_stamp_id.clone(),
                key_number: n,
                public_key: pk,
                not_before: nb,
                issued_at: nb,
            },
            &authority_seed,
        )
        .unwrap()
    };
    let cert1 = cert(1, genesis.public_key, T0);
    let cert2 = cert(2, key2_pk, T0 + 30 * DAY);

    let jcs_cases: Vec<Value> = [
        r#"[333333333.33333329, 1E30, 4.50, 2e-3, 0.000000000000000000000000001]"#,
        r#"{"€":"Euro Sign","\r":"Carriage Return","דּ":"Hebrew Letter Dalet With Dagesh","1":"One","😀":"Emoji: Grinning Face","\u0080":"Control","ö":"Latin Small Letter O With Diaeresis"}"#,
        r#"{"xPercent": 33.333333333333336, "yPercent": 0.30000000000000004, "n": 1.0, "neg": -0.0, "big": 1e21, "small": 1e-7}"#,
        r#"{"s":"tab\there \u0001 \"q\" \\ \u2028 \u00e9","nested":{"b":[true,false,null],"a":{}}}"#,
    ]
    .iter()
    .map(|input| {
        let v: Value = serde_json::from_str(input).unwrap();
        json!({"input": input, "jcs": String::from_utf8(jcs(&v).unwrap()).unwrap(), "fingerprint_hex": hex::encode(record_fingerprint(&v).unwrap())})
    })
    .collect();

    let fixtures_dir = out.join("fixtures");
    let mut fixtures = Vec::new();
    for name in [
        "story-schema8.branch",
        "story-schema11.branch",
        "universe-v2.branch",
    ] {
        let bytes = std::fs::read(fixtures_dir.join(name)).unwrap();
        let insp = inspect_branch(&bytes, &limits).unwrap();
        let stripped = strip_for_work_for_hire(&bytes, &limits).unwrap();
        let stripped_insp = inspect_branch(&stripped, &limits).unwrap();
        let authorities = [AuthorityKey {
            kid: "auth-test-1".into(),
            public_key: authority_pk,
        }];
        fixtures.push(json!({
            "file": name,
            "kind": insp.manifest.kind,
            "format_version": insp.manifest.format_version,
            "schema_version": insp.manifest.schema_version,
            "project_id": insp.manifest.project_id,
            "save_id": insp.manifest.save_id,
            "content_root_hex": hex::encode(insp.content_root),
            "entry_count": insp.entries.len(),
            "record_count": insp.records.len(),
            "story_count": insp.story_count,
            "residue": insp.residue,
            "status": verify_branch_file(&bytes, &authorities, &limits).status.as_str(),
            "stripped_residue": stripped_insp.residue,
            "stripped_status": verify_branch_file(&stripped, &authorities, &limits).status.as_str(),
        }));
    }

    // A signed fixture: story-schema11 signed with key 2.
    let bytes = std::fs::read(fixtures_dir.join("story-schema11.branch")).unwrap();
    let insp = inspect_branch(&bytes, &limits).unwrap();
    let facts = ProvenanceFacts {
        app_id: "branch".into(),
        app_version: insp.manifest.app_version.clone(),
        archive_hash: insp.content_root,
        entry_count: insp.entries.len() as u64,
        format_version: insp.manifest.format_version,
        kind: insp.manifest.kind.clone(),
        project_id: insp.manifest.project_id.clone(),
        save_id: insp.manifest.save_id.clone(),
        schema_version: insp.manifest.schema_version,
        creator_stamp_id: genesis.creator_stamp_id.clone(),
        stamp_key: 2,
        pen_name: "Ada Quill".into(),
        signed_at: T0 + 31 * DAY,
    };
    let signed = sign_provenance(&facts, &key2_seed, &cert2).unwrap();
    let signed_file = attach_provenance(&bytes, &signed, &limits).unwrap();
    std::fs::write(
        fixtures_dir
            .join("generated")
            .join("story-schema11.signed.branch"),
        &signed_file,
    )
    .unwrap();

    write(
        "provenance.json",
        &json!({
            "description": "Phase 02: Stamp Authority certificates, JCS, Branch fixtures (generated by Branch's own packer), signed provenance.",
            "authority": {"kid": "auth-test-1", "seed_hex": hex::encode(authority_seed), "public_key_hex": hex::encode(authority_pk)},
            "stamp": {
                "creator_stamp_id": genesis.creator_stamp_id,
                "key1": {"seed_hex": hex::encode(genesis.private_key.as_ref()), "public_key_hex": hex::encode(genesis.public_key), "not_before": T0, "certificate": cert1},
                "key2": {"seed_hex": hex::encode(key2_seed), "public_key_hex": hex::encode(key2_pk), "not_before": T0 + 30 * DAY, "certificate": cert2},
            },
            "jcs_cases": jcs_cases,
            "fixtures": fixtures,
            "signed": {
                "source": "story-schema11.branch",
                "stamp_key": 2,
                "pen_name": "Ada Quill",
                "signed_at": T0 + 31 * DAY,
                "manifest": String::from_utf8(signed.manifest_bytes).unwrap(),
                "signature": String::from_utf8(signed.signature_bytes).unwrap(),
                "file": "generated/story-schema11.signed.branch",
            },
        }),
    );
}
