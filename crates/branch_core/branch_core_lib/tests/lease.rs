use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use branch_core_lib::*;
use proptest::prelude::*;

const T0: i64 = 1_798_761_600;
const SEED: [u8; 32] = [42u8; 32];

fn pk() -> [u8; 32] {
    public_key_from_seed(&SEED)
}

fn dev(m: &str) -> String {
    derive_device_id_hash("branch", m).unwrap()
}

fn payload() -> LeasePayload {
    LeasePayload {
        kid: "k1".into(),
        jti: "0f8fad5b-d9cb-469f-a165-70867728950e".into(),
        user_id: "7c9e6679-7425-40de-944b-e07fc1f90ae7".into(),
        app_id: "branch".into(),
        device_id_hash: dev("A"),
        account_status: AccountStatus::Active,
        subscription_status: SubscriptionStatus::Active,
        issued_at: T0,
        lease_expires_at: T0 + 100,
    }
}

fn token() -> String {
    issue_device_license_lease(&payload(), &SEED).unwrap()
}

fn verify(t: &str, now: i64) -> LeaseStatus {
    verify_device_license_lease(t, &dev("A"), &pk(), now, Some("branch")).status
}

#[test]
fn happy_path() {
    let t = token();
    assert!(t.starts_with("CBGL1."));
    let v = verify_device_license_lease(&t, &dev("A"), &pk(), T0, Some("branch"));
    assert_eq!(v.status, LeaseStatus::Valid);
    assert_eq!(v.claims.unwrap(), payload());
    assert_eq!(lease_key_id(&t).as_deref(), Some("k1"));
}

#[test]
fn payload_json_has_fixed_field_order() {
    let t = token();
    let json = URL_SAFE_NO_PAD
        .decode(t.split('.').nth(1).unwrap())
        .unwrap();
    let s = String::from_utf8(json).unwrap();
    let order = [
        "\"v\":1",
        "\"kid\"",
        "\"jti\"",
        "\"user_id\"",
        "\"app_id\"",
        "\"device_id_hash\"",
        "\"account_status\"",
        "\"subscription_status\"",
        "\"issued_at\"",
        "\"lease_expires_at\"",
    ];
    let positions: Vec<usize> = order.iter().map(|k| s.find(k).unwrap()).collect();
    assert!(positions.windows(2).all(|w| w[0] < w[1]), "{s}");
    assert!(!s.contains(' '));
}

#[test]
fn every_single_character_flip_is_rejected() {
    let t = token();
    let bytes = t.as_bytes();
    for i in 0..bytes.len() {
        for repl in [b'A', b'_', b'.', b'z'] {
            if bytes[i] == repl {
                continue;
            }
            let mut b = bytes.to_vec();
            b[i] = repl;
            let s = String::from_utf8(b).unwrap();
            assert_eq!(
                verify(&s, T0),
                LeaseStatus::InvalidSignature,
                "pos {i} -> {}",
                repl as char
            );
        }
    }
}

#[test]
fn wrong_or_malformed_public_key() {
    let t = token();
    let other = public_key_from_seed(&[1u8; 32]);
    assert_eq!(
        verify_device_license_lease(&t, &dev("A"), &other, T0, None).status,
        LeaseStatus::InvalidSignature
    );
    for bad in [&[][..], &[0u8; 31][..], &[0u8; 33][..], &[0xffu8; 32][..]] {
        assert_eq!(
            verify_device_license_lease(&t, &dev("A"), bad, T0, None).status,
            LeaseStatus::InvalidSignature
        );
    }
}

#[test]
fn domain_separation_lease_vs_manifest() {
    // A manifest signature over the payload bytes is not a lease signature.
    let t = token();
    let payload_b64 = t.split('.').nth(1).unwrap();
    let msig = __sign_with_domain(MANIFEST_DOMAIN, payload_b64.as_bytes(), &SEED);
    let forged = format!("CBGL1.{payload_b64}.{}", URL_SAFE_NO_PAD.encode(msig));
    assert_eq!(verify(&forged, T0), LeaseStatus::InvalidSignature);

    // And a lease signature over manifest bytes is not a manifest signature.
    let kp = keypair_from_seed(&SEED);
    let m = serde_json::json!({"creator_stamp_id": kp.creator_stamp_id});
    let signed = sign_branch_manifest(&m, &SEED).unwrap();
    let lsig = __sign_with_domain(LEASE_DOMAIN, &signed.manifest_bytes, &SEED);
    assert_eq!(
        verify_branch_signature(&signed.manifest_bytes, &lsig, &kp.public_key),
        ManifestVerdict::InvalidSignature
    );
    assert_eq!(
        verify_branch_signature(&signed.manifest_bytes, &signed.signature, &kp.public_key),
        ManifestVerdict::Valid
    );
}

#[test]
fn precedence_table() {
    use AccountStatus as A;
    use LeaseStatus as L;
    use SubscriptionStatus as S;
    // (account, subscription, device ok, app ok, now offset vs expiry, expected)
    let exp = T0 + 100;
    let rows: &[(A, S, bool, bool, i64, L)] = &[
        (A::Active, S::Active, true, true, exp - 1, L::Valid),
        (A::Active, S::Active, true, true, exp, L::Expired),
        (A::Active, S::Trial, true, true, exp - 1, L::Valid),
        (A::Active, S::PastDue, true, true, exp - 1, L::Valid),
        (A::Active, S::Comped, true, true, exp - 1, L::Valid),
        (
            A::Active,
            S::Canceled,
            true,
            true,
            exp - 1,
            L::AccountPaused,
        ),
        (A::Paused, S::Active, true, true, exp - 1, L::AccountPaused),
        (A::Frozen, S::Active, true, true, exp - 1, L::AccountPaused),
        (
            A::LockedOut,
            S::Active,
            true,
            true,
            exp - 1,
            L::AccountPaused,
        ),
        // paused beats expired
        (A::Paused, S::Active, true, true, exp + 10, L::AccountPaused),
        (
            A::Active,
            S::Canceled,
            true,
            true,
            exp + 10,
            L::AccountPaused,
        ),
        // device / app mismatch beat paused and expired
        (
            A::LockedOut,
            S::Canceled,
            false,
            true,
            exp + 10,
            L::DeviceMismatch,
        ),
        (
            A::LockedOut,
            S::Canceled,
            true,
            false,
            exp + 10,
            L::DeviceMismatch,
        ),
        (
            A::Active,
            S::Active,
            false,
            true,
            exp + 10,
            L::DeviceMismatch,
        ),
        (
            A::Active,
            S::Active,
            true,
            false,
            exp + 10,
            L::DeviceMismatch,
        ),
    ];
    for (i, (a, s, dev_ok, app_ok, now, want)) in rows.iter().enumerate() {
        let mut p = payload();
        p.account_status = *a;
        p.subscription_status = *s;
        let t = issue_device_license_lease(&p, &SEED).unwrap();
        let d = if *dev_ok { dev("A") } else { dev("B") };
        let app = if *app_ok { "branch" } else { "other-app" };
        let got = verify_device_license_lease(&t, &d, &pk(), *now, Some(app)).status;
        assert_eq!(got, *want, "row {i}");
    }
}

#[test]
fn expected_app_id_none_skips_app_check() {
    let mut p = payload();
    p.app_id = "other-app".into();
    let t = issue_device_license_lease(&p, &SEED).unwrap();
    assert_eq!(
        verify_device_license_lease(&t, &dev("A"), &pk(), T0, None).status,
        LeaseStatus::Valid
    );
    assert_eq!(
        verify_device_license_lease(&t, &dev("A"), &pk(), T0, Some("branch")).status,
        LeaseStatus::DeviceMismatch
    );
}

#[test]
fn denial_notice_forces_zero_ttl() {
    let mut p = payload();
    p.account_status = AccountStatus::Frozen;
    p.lease_expires_at = T0 + 10_000; // ignored
    let t = issue_denial_notice(&p, &SEED).unwrap();
    let v = verify_device_license_lease(&t, &dev("A"), &pk(), T0 - 1000, None);
    assert_eq!(v.status, LeaseStatus::AccountPaused);
    assert_eq!(v.claims.unwrap().lease_expires_at, T0);

    let mut p = payload();
    p.subscription_status = SubscriptionStatus::Trial;
    let t = issue_denial_notice(&p, &SEED).unwrap();
    assert_eq!(verify(&t, T0), LeaseStatus::Expired);
    // Even with the clock rolled far back, a notice is never valid.
    assert_eq!(verify(&t, 0), LeaseStatus::Expired);
    assert_eq!(verify(&t, T0 - 1), LeaseStatus::Expired);
}

#[test]
fn normal_lease_tolerates_client_clock_behind_issue_time() {
    // A client whose clock is behind the server still sees a valid lease.
    assert_eq!(verify(&token(), T0 - 300), LeaseStatus::Valid);
}

#[test]
fn edge_tokens_do_not_panic() {
    let max = "A".repeat(MAX_TOKEN_LEN + 1);
    let cases = [
        "",
        ".",
        "..",
        "...",
        "CBGL1",
        "CBGL1.",
        "CBGL1..",
        "CBGL1...",
        "CBGL1.e30.",
        "\u{0}",
        "CBGL1.\u{ff}.\u{ff}",
        max.as_str(),
        "CBGL1.////.////",
        "CBGL1.====.====",
    ];
    for c in cases {
        assert_eq!(verify(c, T0), LeaseStatus::InvalidSignature, "{c:?}");
        let _ = lease_key_id(c);
    }
}

proptest! {
    #![proptest_config(ProptestConfig { cases: 2000, .. ProptestConfig::default() })]

    #[test]
    fn random_strings_are_invalid(s in ".{0,400}") {
        prop_assert_eq!(verify(&s, T0), LeaseStatus::InvalidSignature);
        let _ = lease_key_id(&s);
    }

    #[test]
    fn random_bytes_as_token_parts_are_invalid(a in proptest::collection::vec(any::<u8>(), 0..300),
                                                b in proptest::collection::vec(any::<u8>(), 0..80)) {
        let t = format!("CBGL1.{}.{}", URL_SAFE_NO_PAD.encode(&a), URL_SAFE_NO_PAD.encode(&b));
        prop_assert_eq!(verify(&t, T0), LeaseStatus::InvalidSignature);
    }

    #[test]
    fn random_mutations_of_valid_token_never_validate(idx in 0usize..400, byte in any::<u8>()) {
        let t = token();
        let mut b = t.clone().into_bytes();
        let i = idx % b.len();
        prop_assume!(b[i] != byte);
        b[i] = byte;
        let s = String::from_utf8_lossy(&b).into_owned();
        prop_assert_eq!(verify(&s, T0), LeaseStatus::InvalidSignature);
    }
}
