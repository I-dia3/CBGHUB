//! Phase 03: scene chunking (UTF-16 offsets) and the Branch AI ports, validated
//! against vectors generated from Branch's own TypeScript (`branch-ai.json`).
use branch_core_lib::branch_ai::{
    branch_hash, contains_verbatim, create_fingerprint, field_fingerprint, idea_fingerprint,
    js_trim, normalize_str, normalize_value,
};
use branch_core_lib::rag::{chunk_scene, utf16_slice, Chunk, MAX, MIN, TARGET};
use proptest::prelude::*;
use serde_json::{json, Value};

fn dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../test-vectors")
}
fn load(name: &str) -> Value {
    serde_json::from_str(&std::fs::read_to_string(dir().join(name)).unwrap()).unwrap()
}
/// `{"undefined": true}` encodes JavaScript `undefined` in the vectors.
fn js_value(v: &Value) -> Option<&Value> {
    if v == &json!({"undefined": true}) {
        None
    } else {
        Some(v)
    }
}

// ------------------------------------------------------- Branch vectors ---

#[test]
fn branch_normalize_vectors() {
    let v = load("branch-ai.json");
    let cases = v["normalize"].as_array().unwrap();
    assert!(cases.len() >= 20);
    for c in cases {
        assert_eq!(
            normalize_value(js_value(&c["input"])),
            c["normalized"].as_str().unwrap(),
            "{c}"
        );
    }
}

#[test]
fn branch_hash_vectors() {
    let v = load("branch-ai.json");
    for c in v["hash"].as_array().unwrap() {
        assert_eq!(
            branch_hash(c["input"].as_str().unwrap()),
            c["hash"].as_str().unwrap(),
            "{c}"
        );
    }
}

#[test]
fn branch_fingerprint_vectors() {
    let v = load("branch-ai.json");
    let cases = v["fingerprints"].as_array().unwrap();
    let mut kinds = std::collections::BTreeSet::new();
    for c in cases {
        let kind = c["kind"].as_str().unwrap();
        kinds.insert(kind.to_string());
        let got = match kind {
            "field" => field_fingerprint(
                c["type"].as_str().unwrap(),
                c["id"].as_str(),
                c["field"].as_str().unwrap(),
                js_value(&c["value"]),
            ),
            "create" => {
                create_fingerprint(c["type"].as_str().unwrap(), c["name"].as_str().unwrap())
            }
            "idea" => idea_fingerprint(c["text"].as_str().unwrap()),
            other => panic!("unknown kind {other}"),
        };
        assert_eq!(got, c["fingerprint"].as_str().unwrap(), "{c}");
    }
    assert_eq!(kinds.len(), 3);
}

#[test]
fn branch_verbatim_vectors() {
    let v = load("branch-ai.json");
    let cases = v["verbatim"].as_array().unwrap();
    assert!(
        cases.iter().any(|c| c["verbatim"] == true) && cases.iter().any(|c| c["verbatim"] == false)
    );
    for c in cases {
        assert_eq!(
            contains_verbatim(c["prose"].as_str().unwrap(), c["quote"].as_str().unwrap()),
            c["verbatim"].as_bool().unwrap(),
            "{c}"
        );
    }
}

#[test]
fn js_trim_semantics() {
    assert_eq!(js_trim("\u{FEFF}\u{3000} x \u{2028}"), "x");
    // U+0085 (NEL) is NOT JavaScript whitespace.
    assert_eq!(js_trim("\u{85}x"), "\u{85}x");
    assert!(!contains_verbatim("abcdefgh", " abcdefg "));
    assert!(contains_verbatim("abcdefgh", " abcdefgh "));
    // Length counts UTF-16 units: four emoji = 8 units.
    assert!(contains_verbatim("😀😀😀😀!", "😀😀😀😀"));
}

#[test]
fn normalize_runs_and_final_sigma() {
    assert_eq!(normalize_str("--a--b--"), "a b");
    assert_eq!(normalize_str("ΟΔΥΣΣΕΥΣ"), "οδυσσευς");
    assert_eq!(normalize_value(Some(&json!(["x", "Y z"]))), "x y z");
    assert_eq!(normalize_value(Some(&json!(1e21))), "1e 21");
}

// -------------------------------------------------------------- chunker ---

fn utf16_len(s: &str) -> usize {
    s.encode_utf16().count()
}

fn para(seed: usize, words: usize) -> String {
    const W: [&str; 12] = [
        "the", "bridge", "held", "Mara", "waited", "river", "cold", "light", "Tobin", "said",
        "close", "stone",
    ];
    let mut s = String::new();
    for i in 0..words {
        if i > 0 {
            s.push(' ');
        }
        s.push_str(W[(seed * 7 + i * 5) % W.len()]);
        if i % 11 == 10 {
            s.push('.');
        }
    }
    s.push('.');
    s
}

fn manuscript(paras: &[usize], sep: &str) -> String {
    paras
        .iter()
        .enumerate()
        .map(|(i, w)| para(i, *w))
        .collect::<Vec<_>>()
        .join(sep)
}

fn check_invariants(text: &str, chunks: &[Chunk]) {
    let units: Vec<u16> = text.encode_utf16().collect();
    for (k, c) in chunks.iter().enumerate() {
        assert_eq!(c.index as usize, k);
        assert!(c.start < c.end && c.end <= units.len());
        assert!(
            c.end - c.start <= MAX,
            "chunk {k} too long: {}",
            c.end - c.start
        );
        // Never splits a surrogate pair.
        assert!(!(0xDC00..=0xDFFF).contains(&units[c.start]));
        assert!(c.end == units.len() || !(0xDC00..=0xDFFF).contains(&units[c.end]));
        // Trimmed: no leading / trailing whitespace.
        let s = utf16_slice(text, c.start, c.end);
        assert_eq!(s.trim(), s);
        if k > 0 {
            assert!(c.start >= chunks[k - 1].start, "chunks are ordered");
            assert!(c.end > chunks[k - 1].end, "each chunk adds text");
        }
    }
    // Every non-whitespace unit is covered.
    for (i, u) in units.iter().enumerate() {
        if !char::from_u32(u32::from(*u)).is_some_and(char::is_whitespace) {
            assert!(
                chunks.iter().any(|c| c.start <= i && i < c.end),
                "unit {i} not covered"
            );
        }
    }
}

#[test]
fn chunk_empty_and_blank() {
    assert!(chunk_scene("").is_empty());
    assert!(chunk_scene("  \n\n \r\n\t").is_empty());
    assert_eq!(
        chunk_scene("  Hi.  "),
        vec![Chunk {
            index: 0,
            start: 2,
            end: 5
        }]
    );
}

#[test]
fn chunk_small_scene_is_one_chunk() {
    let text = manuscript(&[30, 40, 20], "\n\n");
    let chunks = chunk_scene(&text);
    assert_eq!(
        chunks,
        vec![Chunk {
            index: 0,
            start: 0,
            end: utf16_len(&text)
        }]
    );
}

#[test]
fn chunk_packs_paragraphs_with_overlap() {
    let text = manuscript(&[60; 20], "\n\n");
    let chunks = chunk_scene(&text);
    check_invariants(&text, &chunks);
    assert!(chunks.len() > 2);
    for w in chunks.windows(2) {
        // One-paragraph overlap: the next chunk starts inside the previous one,
        // exactly at a paragraph start.
        assert!(w[1].start < w[0].end);
        assert!(text.encode_utf16().nth(w[1].start - 1) == Some(u16::from(b'\n')));
    }
    for c in &chunks[..chunks.len() - 1] {
        assert!(c.end - c.start >= MIN && c.end - c.start <= TARGET + 400);
    }
}

#[test]
fn chunk_crlf_matches_lf_shape() {
    let lf = manuscript(&[50, 80, 120, 40, 90, 70, 60], "\n\n");
    let crlf = manuscript(&[50, 80, 120, 40, 90, 70, 60], "\r\n\r\n");
    let a = chunk_scene(&lf);
    let b = chunk_scene(&crlf);
    check_invariants(&crlf, &b);
    assert_eq!(a.len(), b.len());
    for (x, y) in a.iter().zip(&b) {
        assert_eq!(
            utf16_slice(&lf, x.start, x.end),
            utf16_slice(&crlf, y.start, y.end).replace("\r\n", "\n")
        );
    }
    // A single newline is not a paragraph break.
    let soft = "line one\nline two\r\nline three";
    assert_eq!(chunk_scene(soft).len(), 1);
}

#[test]
fn chunk_splits_oversized_paragraph_at_sentences() {
    let text = para(3, 1200);
    assert!(utf16_len(&text) > MAX);
    let chunks = chunk_scene(&text);
    check_invariants(&text, &chunks);
    assert!(chunks.len() >= 3);
    for c in &chunks[..chunks.len() - 1] {
        assert!(utf16_slice(&text, c.start, c.end).ends_with('.'));
    }
}

#[test]
fn chunk_hard_splits_at_whitespace_without_sentences() {
    let text = vec!["word"; 1500].join(" ");
    let chunks = chunk_scene(&text);
    check_invariants(&text, &chunks);
    for c in &chunks {
        let s = utf16_slice(&text, c.start, c.end);
        assert!(s.split(' ').all(|w| w == "word"), "never mid-word");
    }
}

#[test]
fn chunk_emoji_offsets_are_utf16() {
    let p = "😀 é 日本 ".repeat(200);
    let text = format!("{p}\n\n{p}\n\n{p}");
    let chunks = chunk_scene(&text);
    check_invariants(&text, &chunks);
    let total = utf16_len(&text);
    assert_eq!(
        chunks.last().unwrap().end,
        total - 1,
        "trailing space trimmed"
    );
    assert!(total > text.chars().count(), "emoji count as two units");
}

#[test]
fn chunk_vectors_match() {
    let v = load("rag-chunks.json");
    for c in v["cases"].as_array().unwrap() {
        let text = c["text"].as_str().unwrap();
        let got: Vec<Value> = chunk_scene(text)
            .iter()
            .map(|k| json!([k.index, k.start, k.end]))
            .collect();
        assert_eq!(Value::Array(got), c["chunks"], "{}", c["name"]);
    }
}

/// Regenerates `rag-chunks.json`: `CBG_WRITE_VECTORS=1 cargo test -- --ignored write_rag_vectors`.
#[test]
#[ignore]
fn write_rag_vectors() {
    if std::env::var("CBG_WRITE_VECTORS").is_err() {
        return;
    }
    let cases: Vec<(&str, String)> = vec![
        ("empty", String::new()),
        ("blank", " \n\n\t\r\n ".into()),
        ("one_paragraph", para(1, 40)),
        ("many_paragraphs", manuscript(&[60; 20], "\n\n")),
        (
            "mixed_sizes",
            manuscript(&[10, 300, 25, 500, 40, 80, 5, 260], "\n\n"),
        ),
        (
            "crlf",
            manuscript(&[50, 80, 120, 40, 90, 70, 60], "\r\n\r\n"),
        ),
        (
            "blank_line_whitespace",
            manuscript(&[70, 90, 110, 130], "\n  \t\n"),
        ),
        ("oversized_paragraph", para(3, 1200)),
        ("no_sentences", vec!["word"; 1500].join(" ")),
        ("emoji_surrogates", {
            let p = "😀 é 日本 “quote.” ".repeat(150);
            format!("{p}\n\n{p}\n\n{p}")
        }),
        ("dialogue", {
            let line = "“Stay close,” Tobin said. She didn’t answer. ";
            [line.repeat(20), line.repeat(70), line.repeat(10)].join("\n\n")
        }),
    ];
    let out = json!({
        "description": "chunk_scene vectors: [index, start, end] in UTF-16 code units (JS string indices). Generated by branch_core_lib tests/phase03.rs write_rag_vectors.",
        "target": TARGET, "min": MIN, "max": MAX,
        "cases": cases.iter().map(|(name, text)| json!({
            "name": name,
            "text": text,
            "chunks": chunk_scene(text).iter().map(|k| json!([k.index, k.start, k.end])).collect::<Vec<_>>(),
        })).collect::<Vec<_>>(),
    });
    std::fs::write(
        dir().join("rag-chunks.json"),
        serde_json::to_string_pretty(&out).unwrap() + "\n",
    )
    .unwrap();
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(64))]
    #[test]
    fn chunker_invariants(paras in proptest::collection::vec((0usize..400, 0usize..3), 0..30)) {
        let seps = ["\n\n", "\r\n\r\n", "\n \n\n"];
        let text = paras.iter().enumerate()
            .map(|(i, (w, s))| format!("{}{}", if *w % 7 == 0 { "😀 ".repeat(*w) } else { para(i, *w) }, seps[*s]))
            .collect::<String>();
        let chunks = chunk_scene(&text);
        check_invariants(&text, &chunks);
        prop_assert_eq!(chunks, chunk_scene(&text));
    }
}
