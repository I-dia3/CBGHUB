//! Phase 04: narration / dialogue splitting and deterministic speaker assignment.
use branch_core_lib::dialogue::{script, Kind, Segment};
use branch_core_lib::rag::utf16_slice;
use serde_json::{json, Value};

fn dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../test-vectors")
}

fn cast() -> Vec<Vec<String>> {
    vec![
        vec!["Mara Vell".into(), "Mara".into()],
        vec!["Tobin".into()],
        vec!["Old Wren".into(), "Wren".into()],
    ]
}

/// (kind, text, speaker) for readable assertions.
fn view(text: &str, segs: &[Segment]) -> Vec<(char, String, Option<usize>)> {
    segs.iter()
        .map(|s| {
            let k = if s.kind == Kind::Dialogue { 'D' } else { 'N' };
            (k, utf16_slice(text, s.start, s.end), s.speaker)
        })
        .collect()
}

fn d(t: &str, who: Option<usize>) -> (char, String, Option<usize>) {
    ('D', t.into(), who)
}
fn n(t: &str) -> (char, String, Option<usize>) {
    ('N', t.into(), None)
}

#[test]
fn tags_after_and_before() {
    let t = "“Stay close,” Tobin said.\nMara said, “I will.”\n“Go,” said Mara Vell.";
    assert_eq!(
        view(t, &script(t, &cast())),
        vec![
            d("“Stay close,”", Some(1)),
            n("Tobin said."),
            n("Mara said,"),
            d("“I will.”", Some(0)),
            d("“Go,”", Some(0)),
            n("said Mara Vell."),
        ]
    );
}

#[test]
fn tag_in_the_middle_and_straight_quotes() {
    let t = "\"Wait,\" Wren whispered, \"the bridge is old.\"";
    assert_eq!(
        view(t, &script(t, &cast())),
        vec![
            d("\"Wait,\"", Some(2)),
            n("Wren whispered,"),
            d("\"the bridge is old.\"", Some(2))
        ]
    );
}

#[test]
fn action_beat_and_unattributed() {
    let t = "Tobin frowned. “Not yet.”\nThe wind rose. “Who's there?”";
    assert_eq!(
        view(t, &script(t, &cast())),
        vec![
            n("Tobin frowned."),
            d("“Not yet.”", Some(1)),
            n("The wind rose."),
            d("“Who's there?”", None)
        ]
    );
}

#[test]
fn two_speaker_alternation() {
    let t = "“Ready?” Mara asked.\n“Always,” said Tobin.\n“Then go.”\n“After you.”\n\nThe bridge creaked.\n“Hello?”";
    let v = view(t, &script(t, &cast()));
    let speakers: Vec<Option<usize>> = v.iter().filter(|x| x.0 == 'D').map(|x| x.2).collect();
    // tagged, tagged, alternates to Mara, then Tobin; a narration line ends the run.
    assert_eq!(speakers, vec![Some(0), Some(1), Some(0), Some(1), None]);
}

#[test]
fn multi_paragraph_quote_keeps_speaker() {
    let t = "Wren said, “It was winter when they came.\n“And nobody stayed.”";
    assert_eq!(
        view(t, &script(t, &cast())),
        vec![
            n("Wren said,"),
            d("“It was winter when they came.", Some(2)),
            d("“And nobody stayed.”", Some(2)),
        ]
    );
}

#[test]
fn em_dash_dialogue() {
    let t = "— Where now? — asked Tobin. — North.";
    assert_eq!(
        view(t, &script(t, &cast())),
        vec![
            d("— Where now?", Some(1)),
            n("— asked Tobin."),
            d("— North.", Some(1))
        ]
    );
}

#[test]
fn apostrophes_and_single_quotes() {
    let t = "Mara’s hands shook. It wasn’t cold.\n‘Hold on,’ said Tobin.\nThe ‘old’ bridge — Wren’s word — held.";
    assert_eq!(
        view(t, &script(t, &cast())),
        vec![
            n("Mara’s hands shook. It wasn’t cold."),
            d("‘Hold on,’", Some(1)),
            n("said Tobin."),
            n("The ‘old’ bridge — Wren’s word — held."),
        ]
    );
    // Double scare quotes too; a short quoted reply at line start is still dialogue.
    let t4 = "The “safe” road was not safe.
“Fine.”";
    assert_eq!(
        view(t4, &script(t4, &cast())),
        vec![n("The “safe” road was not safe."), d("“Fine.”", None)]
    );
    // Nested single quotes inside double quotes stay inside the dialogue.
    let t2 = "“She said ‘run’, so I ran,” Tobin said.";
    assert_eq!(
        view(t2, &script(t2, &cast())),
        vec![d("“She said ‘run’, so I ran,”", Some(1)), n("Tobin said.")]
    );
    // An unclosed single quote is narration.
    let t3 = "Rock ‘n roll never left the harbour.";
    assert_eq!(
        view(t3, &script(t3, &cast())),
        vec![n("Rock ‘n roll never left the harbour.")]
    );
}

#[test]
fn utf16_offsets_with_emoji_and_crlf() {
    let t = "😀 Night.\r\n“Hush 😀,” Mara said.";
    let segs = script(t, &cast());
    assert_eq!(
        view(t, &segs),
        vec![n("😀 Night."), d("“Hush 😀,”", Some(0)), n("Mara said.")]
    );
    assert_eq!(segs[0].start, 0);
    assert_eq!(segs[0].end, 9); // emoji is 2 units
}

#[test]
fn empty_and_narration_only() {
    assert!(script("", &cast()).is_empty());
    assert!(script(" \n\n ", &cast()).is_empty());
    let t = "Dawn came grey.";
    assert_eq!(view(t, &script(t, &[])), vec![n("Dawn came grey.")]);
}

fn cases() -> Vec<(&'static str, String)> {
    vec![
        ("tags", "“Stay close,” Tobin said.\nMara said, “I will.”\n“Go,” said Mara Vell.".into()),
        ("middle_tag", "\"Wait,\" Wren whispered, \"the bridge is old.\"".into()),
        ("beat", "Tobin frowned. “Not yet.”\nThe wind rose. “Who's there?”".into()),
        (
            "alternation",
            "“Ready?” Mara asked.\n“Always,” said Tobin.\n“Then go.”\n“After you.”\n\nThe bridge creaked.\n“Hello?”".into(),
        ),
        ("multi_paragraph", "Wren said, “It was winter when they came.\n“And nobody stayed.”".into()),
        ("em_dash", "— Where now? — asked Tobin. — North.".into()),
        (
            "single_quotes",
            "Mara’s hands shook. It wasn’t cold.\n‘Hold on,’ said Tobin.\nThe ‘old’ bridge — Wren’s word — held.".into(),
        ),
        ("scare_quotes", "The “safe” road was not safe.
“Fine.”".into()),
        ("emoji_crlf", "😀 Night.\r\n“Hush 😀,” Mara said.".into()),
        ("fixture_scene", "“Stay close,” Tobin said.\n\n# Not a heading\n\n1. Not a list either.".into()),
        ("empty", String::new()),
    ]
}

fn encode(segs: &[Segment]) -> Value {
    Value::Array(
        segs.iter()
            .map(|s| {
                json!([
                    if s.kind == Kind::Dialogue {
                        "dialogue"
                    } else {
                        "narration"
                    },
                    s.start,
                    s.end,
                    s.speaker
                ])
            })
            .collect(),
    )
}

#[test]
fn dialogue_vectors_match() {
    let v: Value =
        serde_json::from_str(&std::fs::read_to_string(dir().join("dialogue.json")).unwrap())
            .unwrap();
    let cast: Vec<Vec<String>> = serde_json::from_value(v["cast"].clone()).unwrap();
    assert_eq!(cast, self::cast());
    for c in v["cases"].as_array().unwrap() {
        let text = c["text"].as_str().unwrap();
        assert_eq!(encode(&script(text, &cast)), c["segments"], "{}", c["name"]);
    }
}

/// Regenerates `dialogue.json`: `CBG_WRITE_VECTORS=1 cargo test --test phase04 -- --ignored`.
#[test]
#[ignore]
fn write_dialogue_vectors() {
    if std::env::var("CBG_WRITE_VECTORS").is_err() {
        return;
    }
    let out = json!({
        "description": "dialogue::script vectors: [kind, start, end, speaker] with UTF-16 offsets. Generated by branch_core_lib tests/phase04.rs.",
        "cast": cast(),
        "cases": cases().iter().map(|(name, text)| json!({
            "name": name, "text": text, "segments": encode(&script(text, &cast())),
        })).collect::<Vec<_>>(),
    });
    std::fs::write(
        dir().join("dialogue.json"),
        serde_json::to_string_pretty(&out).unwrap() + "\n",
    )
    .unwrap();
}

#[test]
fn segments_are_ordered_trimmed_and_in_bounds() {
    for (_, text) in cases() {
        let segs = script(&text, &cast());
        let len = text.encode_utf16().count();
        let mut prev = 0;
        for s in &segs {
            assert!(s.start >= prev && s.start < s.end && s.end <= len);
            let piece = utf16_slice(&text, s.start, s.end);
            assert_eq!(piece.trim(), piece);
            prev = s.end;
        }
    }
}
