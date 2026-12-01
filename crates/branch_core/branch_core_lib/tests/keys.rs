use std::collections::HashSet;

use branch_core_lib::*;

fn matches_stamp_regex(id: &str) -> bool {
    // ^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$ written out by hand (no regex dep).
    const ALPHABET: &str = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
    let parts: Vec<&str> = id.split('-').collect();
    parts.len() == 5
        && parts[0] == "CBG"
        && parts[1..]
            .iter()
            .all(|p| p.len() == 4 && p.chars().all(|c| ALPHABET.contains(c)))
}

#[test]
fn generated_keypair_round_trips() {
    let kp = generate_creator_keypair();
    assert!(
        matches_stamp_regex(&kp.creator_stamp_id),
        "{}",
        kp.creator_stamp_id
    );
    assert!(is_valid_creator_stamp_id(&kp.creator_stamp_id));
    assert_eq!(derive_creator_stamp_id(&kp.public_key), kp.creator_stamp_id);
    assert_eq!(public_key_from_seed(&kp.private_key), kp.public_key);
    let again = keypair_from_seed(&kp.private_key);
    assert_eq!(again.public_key, kp.public_key);
    assert_eq!(again.creator_stamp_id, kp.creator_stamp_id);
}

#[test]
fn keypair_from_seed_is_deterministic() {
    let a = keypair_from_seed(&[7u8; 32]);
    let b = keypair_from_seed(&[7u8; 32]);
    let c = keypair_from_seed(&[8u8; 32]);
    assert_eq!(a.public_key, b.public_key);
    assert_eq!(a.creator_stamp_id, b.creator_stamp_id);
    assert_ne!(a.public_key, c.public_key);
    assert_ne!(a.creator_stamp_id, c.creator_stamp_id);
}

#[test]
fn ten_thousand_ids_are_unique_and_well_formed() {
    let mut seen = HashSet::new();
    for _ in 0..10_000 {
        let kp = generate_creator_keypair();
        assert!(matches_stamp_regex(&kp.creator_stamp_id));
        assert!(seen.insert(kp.creator_stamp_id));
    }
}

#[test]
fn debug_output_redacts_private_key() {
    let kp = keypair_from_seed(&[9u8; 32]);
    let dbg = format!("{kp:?}");
    assert!(dbg.contains("<redacted>"));
    assert!(!dbg.contains(&hex::encode([9u8; 32])));
}

#[test]
fn stamp_id_validator_rejects_lookalikes() {
    for bad in [
        "",
        "CBG-0000-0000-0000",
        "CBG-0000-0000-0000-000I",
        "CBG-0000-0000-0000-000O",
        "CBG-0000-0000-0000-000U",
        "cbg-0000-0000-0000-0000",
        "CBG-0000-0000-0000-00000",
        "CBG_0000-0000-0000-0000",
        "CBG-0000-0000-0000-0000\n",
    ] {
        assert!(!is_valid_creator_stamp_id(bad), "{bad:?}");
    }
    assert!(is_valid_creator_stamp_id("CBG-0123-4567-89AB-CDEZ"));
}

#[test]
fn device_id_hash_rejects_bad_input() {
    assert!(derive_device_id_hash("", "m").is_err());
    assert!(derive_device_id_hash("branch", "").is_err());
    assert!(derive_device_id_hash("branch", "  ").is_err());
    assert!(derive_device_id_hash("bra\0nch", "m").is_err());
    let a = derive_device_id_hash("branch", "m").unwrap();
    assert_eq!(a.len(), 64);
    assert_ne!(a, derive_device_id_hash("branchm", "").unwrap_or_default());
}
