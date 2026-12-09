# Phase 04 — Background Showrunner Audits, Multi-Voice Neural TTS & Visual Studio

**Status:** Complete ✅ 2026-12-02 — exit criteria met (§9.4; target-VPS speech benchmark pending deployment, §12 N16); implementation notes in §12
**Date:** 2026-12-02
**Builds on:** Phase 01 (identity, entitlement, audit), Phase 02 (encrypted vault, device sync tokens), Phase 03 (`phase-03-complete`: AI gateway, `worker`, series RAG, specialists, output guard, fair use, kill switches).
**Binds to:** Branch `c0c8aaf` contracts: Phase 10 `Proposal` / `AssistantResult` wire, Phase 11 `ConsultFinding`, `AssistantMemory` (rejected, intentional, dismissed), `ReadAloud` (`audioSpeaker`, one request per sentence), `openaiSpeech` (`/audio/speech`, `mp3`), `openaiImage` (`/images/generations`, `b64_json` or URL, `1024x1024` / `1536x1024`), `promptCraft` (image prompt from canon), `ProposedImage`, `SceneStatus` (`planned | drafting | completed`).
**Scope in one line:** Three server-side studio pillars behind the same gateway: background continuity reviews delivered as ordinary Proposals and Findings, self-hosted multi-voice read-aloud with no per-character fees, and canon-aware image generation through a zero-retention upstream. None of them writes to the writer's canon or prose.

---

## 0. Goals, non-goals, principles

### Goals

1. **Background reviews:** when a writer completes or revises scenes (or asks for a review), the existing `worker` runs Continuity Showrunner lenses and Story Architect summaries in the background. Results wait, encrypted, until Branch pulls them on the writer's next session, as standard Phase 10 Proposals and Phase 11 Findings.
2. **Read-aloud without fees:** Kokoro-82M (Apache-2.0) runs on the VPS behind an OpenAI-compatible `/audio/speech`, so Branch's Read Aloud and the spoken Assistant work with one provider entry. Narrator and per-character voices let a writer hear dialogue in distinct voices.
3. **Visual Studio:** an OpenAI-compatible `/images/generations` plus a canon-aware endpoint, routed to a zero-data-retention FLUX upstream. Output is only ever a Visual Proposal Preview.
4. **Same guarantees as Phase 03:** entitlement precedence, per-project "Include in AI", rejection memory, invisible fair use, counts-only staff view, zero plaintext in logs, and fully offline deterministic tests.

### Non-goals (deferred)

| Deferred | To / why |
|---|---|
| Server-side transcription (`/audio/transcriptions`, Voice Companion listening) | Branch keeps the browser's speech recognition; revisit with a self-hosted Whisper later (§10, D4-16) |
| Whole-chapter audiobook export (one long file, ID3 chapters) | Later; this phase renders sentence and segment audio on demand |
| Voice cloning or custom voices | Never by default (consent and abuse risk); not planned |
| Image editing / inpainting, image-to-image, upscaling | Later; text-to-image only |
| Storing generated images on the server | Never: the image goes back to Branch, which saves it only if the writer accepts it |
| Billing-tier quotas | Phase 05 |
| Branch-repo UI work (inbox, voice-cast editor, image panels) | Branch repo; this repo defines the contract (§8) |

### Principles

1. **Proposals, never mutations.** Background results, audio and images are suggestions or renditions. The server never writes to the vault, the canon or the prose.
2. **Evidence or silence**, as in Phase 03: every background Finding quote is verbatim at the revision it was made from, and again at the head when it is delivered. Stale results are withdrawn, never shown.
3. **The writer stays in charge of when prose leaves.** Interactive AI is something the writer asks for. Background reviews send prose to the chat upstream without a click each time, so they are opt-in per project (D4-1).
4. **Self-hosted where it is cheap enough.** Embeddings (Phase 03) and speech run on the VPS. Images need a GPU, so they go to a contractually zero-retention provider.
5. **Encrypted at rest, keyed per user.** Background results and cached audio are sealed with the user's Phase 02 vault key, behind row-level security. Logs carry ids and counts only.

---

## 1. Architecture

```
 Branch (web/desktop) ── same auth as Phase 03 (device sync token · cookie + CSRF)
   │
   ▼
 api.createbegreat.com
   ├─ /api/v1/ai/*            Phase 03 gateway  + audits (trigger, results inbox, ack)
   ├─ /api/v1/audio/*         speech (OpenAI-compatible), voices, scene voice script
   ├─ /api/v1/images/*        generations (OpenAI-compatible), entity images
   └─ /api/v1/ai/openai/v1/{audio/speech, images/generations}   aliases: one Branch provider entry
          │                          │                         │
          │ ai_jobs (SKIP LOCKED)    │ tts (Kokoro-FastAPI,    │ image upstream (HTTPS, ZDR):
          ▼                          │  CPU, internal only)    │  Fireworks FLUX · Together FLUX
 worker (Phase 03 image) ────────────┘                         │
   ├─ index jobs (Phase 03)          audio_cache (sealed blobs, per user, LRU)
   └─ audit jobs → specialists → output guard → ai_results (sealed, RLS)
```

Compose grows from 5 to 6 services: `postgres`, `api`, `nginx`, `worker`, `embedder`, **`tts`** (D4-14). Image generation adds no service.

---

## 2. Background Showrunner audits

### 2.1 Triggers

| Trigger | When | Limits |
|---|---|---|
| **Auto (push)** | After the Phase 03 index job for a revision finishes, if the revision **made a scene `completed`** or **changed the prose of a `completed` scene** (from `manuscript_scenes.status` and the scene's blob hash) | Only for projects with `ai_index = true` **and** `ai_background = true` (D4-1). Debounced: the job runs 15 min after the last qualifying push (pushes in between coalesce into one job). Cooldown: 1 auto run per project per 6 h. Cap: 6 auto runs per user per day (D4-2). |
| **Manual** | `POST /api/v1/ai/audits {project_id, scope, lenses}` from Branch ("Review in the background") | Counts against the Phase 03 consult cap (30/day). `ai_background` is not required: the writer asked. |

`scope`: `{"scene_ids": [...]}`, `{"chapter_id": ...}`, `{"story_id": ...}` or `"project"`. Auto runs use the changed scenes. `lenses`: any of Branch's five, default all.

### 2.2 What a job does

The job runs in the existing `worker` (same claim loop; a new `ai_jobs` table, D4-3). It runs at the lowest priority: index jobs first, and at most `CBG_AUDIT_CONCURRENCY` (default 2) background generations across all users, so interactive requests never queue behind them.

1. **Gate at run time:** the project is still active, `ai_index` is on, and the user's entitlement is evaluated now (no device context). `locked_out`, `frozen` or `paused` → the job is skipped as `deferred` and nothing is sent upstream. Kill switches (global, per app, `CBG_AUDITS_ENABLED`) apply.
2. **Subjects:** the characters, locations, events and plot nodes the changed scenes touch (scene → plot node → linked records, plus records named in the scene's chunks via retrieval).
3. **Continuity Showrunner:** for each lens, retrieve passages across **all books**, in book and chapter order (Phase 03 retriever), call `cbg-review`, and run the Phase 03 Findings guard: `check`/`gap` only, verbatim quotes, scope, dismissed and intentional marks.
4. **Story Architect:** for each plot node whose linked scenes are all `completed` and changed, propose `plot_nodes.actual_summary` (Phase 03 route `manuscript_sync/summary`), through the wire guard with rejection memory.
5. **Dedupe:** drop a result whose fingerprint is already pending for the project, or appears in synced rejected/dismissed memory. Findings keep Branch's fingerprint and evidence hash (Phase 03 N13).
6. **Store:** each surviving item is one `ai_results` row, sealed (§2.4). The job records counts only.

### 2.3 Delivery to Branch (pull)

| Method & path | Purpose |
|---|---|
| `POST /api/v1/ai/audits` | Queue a manual background review → `202 {job_id}` |
| `GET /api/v1/ai/audits?project_id=` | Recent jobs: state, trigger, counts. No content. |
| `GET /api/v1/ai/results?project_id=&after=` | Pending results, decrypted, re-validated at the head, oldest first, paged |
| `POST /api/v1/ai/results/ack` | `{ids, outcome: seen \| accepted \| rejected \| dismissed \| intentional}` → status only |

- **Shapes:** a `proposal` result is one Phase 10 wire proposal plus `request_id` (the job id), `feature` and `rationale`, so Branch feeds it through `OutputValidator` exactly like a live one. A `finding` result is the Phase 03 Finding draft (fingerprint, evidence, lens, rule, certainty, title, explanation, subjects, sources with verbatim excerpts and UTF-16 offsets).
- **Re-validated at the head on every pull:** quotes must still be verbatim in the current prose, subjects and entity ids must still exist, and the fingerprint must not be in synced rejected or dismissed memory. A result that fails is marked `superseded` and never sent (principle 2).
- **Decisions stay in Branch.** `ack` only moves the server row (`delivered → accepted | rejected | dismissed | intentional`). Branch records the decision in its own `assistant_memory`, which syncs back and keeps the same suggestion from returning.
- **Branch inbox:** Branch shows them as "While you were away: 3 notes, 1 summary". The copy and placement are Branch's (§8).
- **Paused accounts** may still pull results made before the pause (read-only rule). No new jobs run while paused.

### 2.4 Storage and lifecycle

```
ai_jobs      id, user_id, project_id FK→projects ON DELETE CASCADE, kind audit|summary, trigger auto|manual,
             target_revision, scope jsonb (ids only), lenses text[], status queued|running|done|failed|superseded|deferred,
             attempts, run_after, locked_by, locked_at, error_code, results int, created_at, finished_at
             UNIQUE (project_id, kind) WHERE status = 'queued'
ai_results   id uuid, user_id, project_id FK ON DELETE CASCADE, job_id, kind finding|proposal, revision int,
             fingerprint text, evidence text, payload_enc bytea, vault_key_id int,
             status pending|delivered|accepted|rejected|dismissed|intentional|superseded|expired,
             created_at, delivered_at, decided_at, expires_at              -- RLS: owner only (cbg.user_id)
projects     + ai_background boolean NOT NULL DEFAULT false
```

- `payload_enc` = AES-256-GCM under the user's vault key, AAD `"cbg-result-v1" ‖ user_id ‖ project_id ‖ result id`. Fingerprints and evidence hashes are one-way (Branch's own hashes); they contain no text.
- Pending results expire after 30 days. Decided rows lose their payload after 7 days and keep counts only.
- Purged in the same transaction as project soft-delete, `ai_index=false` or `ai_background=false`; a hard purge cascades.

---

## 3. Multi-voice neural TTS (Kokoro-82M)

### 3.1 Service

- **`tts`** = Kokoro-FastAPI, CPU image, pinned release tag (latest is v0.8.1 at the time of writing; re-verified and pinned by digest at M4). It runs on the internal network only (port 8880, never published) with a model volume. Kokoro-82M is Apache-2.0, with 54 voices in 8 languages (American and British English, Spanish, French, Hindi, Italian, Brazilian Portuguese, Japanese, Mandarin). Voice ids carry the language (`af_`, `bm_`, …), and weighted voice blends are supported.
- The API reaches it as an OpenAI-compatible upstream (`CBG_TTS_BASE_URL`). It could be swapped for another self-hosted engine by URL, but only self-hosted: no prose goes to a third party for speech.
- No upstream keys, no per-character fees. The cost is VPS CPU (§7).

### 3.2 Endpoints

| Method & path | Purpose |
|---|---|
| `POST /api/v1/audio/speech` (alias `/api/v1/ai/openai/v1/audio/speech`) | OpenAI shape: `{model: "cbg-voice", input ≤ 4096 chars, voice, response_format: mp3\|opus\|wav\|flac (default mp3), speed 0.5–2.0}` → audio bytes. `voice` is a curated Kokoro id or a blend (`af_heart+bf_emma`, at most 2 parts). OpenAI names (`alloy`, …) map to defaults, so an unconfigured Branch still works. |
| `GET /api/v1/audio/voices` | Curated voice list (`CBG_TTS_VOICES` allowlist): id, label, language, gender, and a quality note. No user data. |
| `GET /api/v1/audio/voices/{id}/preview` | A fixed sample sentence in that voice (static text, cached globally) for auditioning |
| `POST /api/v1/audio/script` | `{project_id, scene_id, cast?}` → the scene split into narration and dialogue segments, each with UTF-16 offsets, `speaker` (entity id or null) and `voice`. Reads the prose from the vault head; returns offsets and voice ids only. |

Branch keeps its pipeline: Read Aloud asks for `/audio/script` for a scene, then calls `/audio/speech` per sentence of each segment (two queued ahead, as today), with the segment's voice.

### 3.3 Voices for characters (cast and attribution)

- **The cast is Branch data** (D4-5): a narrator voice and `{character_id → voice}` live in the Branch project (a new Branch table, synced like any other). `/audio/script` uses the `cast` sent in the request, or the synced one from the head, or defaults (narrator `af_heart`, unattributed dialogue in a second neutral voice). The server stores no cast.
- **Attribution v1 is deterministic** (D4-6), ported once in Rust `branch_core` (`dialogue` module, shared with Branch through WASM so browser voices can use the same cast offline):
  1. dialogue spans = matched quotation marks (`“…”`, `"…"`, `‘…’` where unambiguous), em-dash dialogue lines, and multi-paragraph quotes (an opening quote with no close until the next paragraph's opener);
  2. speaker = a speech tag in the same sentence or the adjacent narration (`said Mara`, `Mara said`, `Mara asked`, …, with an allowlist of speech verbs), matched against the cast's character names and aliases (normalised with the Phase 03 `normalize`);
  3. a two-person exchange alternates speakers when tags stop (only when exactly two speakers are attributed in that run);
  4. anything else → the "unattributed dialogue" voice. It never guesses beyond these rules.
- Vectors cover curly and straight quotes, nested quotes, tags before, after and in the middle, em-dash dialogue, two-speaker alternation, and emoji/surrogates in offsets.

### 3.4 Rendering and caching (D4-7)

- **On demand, per sentence:** `/audio/speech` synthesises one short input (≤ 4096 chars; Branch sends a sentence). First audio arrives quickly and nothing waits on a whole chapter.
- **Encrypted per-user sentence cache:** key = `HMAC-SHA256(user vault key, engine_version ‖ voice ‖ speed ‖ format ‖ text)`. Audio is sealed with the vault key (the Phase 02 `CBGB1` format with a distinct AAD label) in the blob store under `audio/`. An unchanged sentence is never re-rendered, even after the scene around it is edited. Re-listening to a revised chapter re-renders only the changed sentences.
  ```
  audio_cache  user_id, cache_key bytea, object_key, byte_size, voice text, project_id NULL, created_at, last_used_at
               PK (user_id, cache_key)                                   -- RLS: owner only
  ```
- Limits: 1 GiB per user (LRU eviction) and 60 days since last use. Purged with the project when `project_id` is known (sent by `/audio/script`-driven playback), and with the account.
- Prose sent for speech is never logged. Cache keys reveal nothing (keyed HMAC); object keys are vault HMACs (Phase 02).
- Concurrency: a global semaphore (`CBG_TTS_CONCURRENCY`, default 2) protects the CPU. When it is full, a request waits up to 10 s, then gets `503 ai_unavailable` with the calm message.

### 3.5 Entitlement and fair use

- Speech is a generation: it requires *entitled*, with the Phase 01 precedence. Paused → `403 paused`. Cache hits are served under the same rule (D4-8).
- Fair use (characters, invisible): a bucket of 8,000 characters refilling 150 per second per user. Past a daily soft ceiling of 300,000 characters (about 5 hours of audio), the refill slows 4×. Cache hits are free. Voice listing, previews and `/audio/script` draw from the request bucket only.

---

## 4. Visual Studio (images)

### 4.1 Endpoints

| Method & path | Purpose |
|---|---|
| `POST /api/v1/images/generations` (alias `/api/v1/ai/openai/v1/images/generations`) | OpenAI shape: `{model: "cbg-image" \| "cbg-image-fast", prompt ≤ 2000 chars, n: 1, size: 1024x1024 \| 1536x1024 \| 1024x1536, response_format: "b64_json"}` → `{created, data: [{b64_json}]}`. Always a **PNG** with all metadata stripped; `url` output is never offered (D4-10). |
| `POST /api/v1/images/entity` | `{project_id, entity_type, entity_id, slot: image\|map, style, setting?, mood?, writer_prompt?}` → crafts the prompt from the canon at head with the Branch `promptCraft` rules, then generates. Returns `{image_b64, prompt, style, seed, width, height, mime_type, byte_size, generator: "provider"}`, the fields of Branch's `ProposedImage`, so Branch shows its Visual Proposal Preview and saves the asset only if the writer accepts it. |

- Entity types: character, world (and world map), location, event, plot node (scene), faction, artifact (Branch's `ImageSlotType`). Styles: Branch's `IMAGE_STYLES` only (Painterly, Ink & wash, Engraving, Cinematic, Heraldic, Parchment map); size follows Branch's `aspectOf`.
- `promptCraft` is ported to Python with vectors generated from Branch's TypeScript, as in Phase 03 (D4-11).
- The server stores no image. Nothing is written to the canon. The image is returned once and forgotten.

### 4.2 Upstream (swappable, zero retention)

Adapters (`CBG_IMAGE_PROVIDER`, `CBG_IMAGE_BASE_URL`, `CBG_IMAGE_API_KEY`, `CBG_IMAGE_MODELS` alias → model):

| Provider | Adapter | Retention status (from provider docs; contract check at M6) |
|---|---|---|
| **Fireworks** (FLUX.1 schnell / dev) | Fireworks FLUX text-to-image API (returns the image directly) | Zero data retention is the **default** for open models; prompt caching may hold data in memory for minutes |
| **Together** (FLUX.1 / FLUX.2) | OpenAI-style `/images/generations` with base64 output | ZDR is an **organisation setting, off by default**: "Store prompts and model responses" must be set to No before production |
| fal | — (not at launch) | Stores request inputs and outputs for 30 days by default; storage can be disabled per request, but media is served from its CDN with expiry rules. Excluded at launch (D4-9). |
| vLLM / self-hosted diffusion | OpenAI-style | Possible later on a GPU host, config only |

- Prod start-up guard: with images enabled, the provider must be allowlisted, use HTTPS, have a key, and `CBG_IMAGE_ZDR_ATTESTED=true` (the operator confirms the provider-side ZDR setting).
- Timeouts of 60 s, one retry on 429/5xx, the Phase 03 circuit breaker, and `503 ai_unavailable`. Provider model names, URLs and keys never reach clients or logs.
- Branch's one-time disclosure names the image processor before first use (D3-13 pattern).

### 4.3 Prompt and output handling (D4-12)

- Input: length caps, control characters stripped, style allowlist, `n = 1`, sizes allowlisted. The entity endpoint uses canon only from the caller's project (RLS, scope checks).
- The provider's own safety checker applies. A blocked or empty result → `422 image_refused` with a calm message (counted as a drop, no content logged).
- Output: decoded, verified as an image, re-encoded to PNG (so no provider metadata, EXIF or hidden text chunks survive), and size-checked.

### 4.4 Entitlement and fair use

Entitled only (generation). Invisible limits: a burst of 6 images with a refill of 1 per minute, and past a daily soft ceiling of 60 images the refill slows 4×. Counted in `ai_usage` (`images`).

---

## 5. Gateway-wide rules (all three pillars)

| Rule | Applies as |
|---|---|
| Auth & gate | Phase 03 order: 401 → 503 kill switch → 403 entitlement (`locked_out > frozen > device_revoked > paused`). New kill switches: `CBG_AUDITS_ENABLED`, `CBG_TTS_ENABLED`, `CBG_IMAGES_ENABLED`, plus per-app `ai_enabled`. |
| "Include in AI" | `ai_index=false` blocks audits, `/audio/script` and `/images/entity` for that project (`409 ai_excluded`) and purges its pending results. Raw `/audio/speech` and `/images/generations` carry no project and are not affected. |
| Memory | Background results are filtered by rejected, dismissed and intentional memory when made **and** when delivered. |
| Never mutates | Tested for every new endpoint and job: vault head, blobs and records are byte-identical before and after. |
| Privacy | No prompts, prose, sentences, image prompts or images in logs, `ai_usage`, audit or error bodies (sentinel tests). |
| Staff | Counts only (§7.2). |

---

## 6. Rust core additions (`crates/branch_core`)

| Module | Adds |
|---|---|
| `dialogue` | `segment_dialogue(text) → [Span{start, end, kind, tag_start?, tag_end?}]` and `attribute(spans, text, cast_names) → [speaker index \| none]`. UTF-16 offsets, deterministic; WASM and Python bindings. |

Vectors: hand-written edge cases plus scenes from the Branch fixtures; Python and WASM must reproduce them byte for byte. (`promptCraft` is ported in Python, not Rust: it runs only on the server, and Branch keeps its own copy.)

---

## 7. Infrastructure, resources & staff

### 7.1 Compose and the VPS

| Service | Image | Resources (guide; benchmarked at M4/M8 on the target VPS) |
|---|---|---|
| `tts` | Kokoro-FastAPI CPU (pinned) | ~1.5–2 GB RAM; `cpus: 4` limit. One public CPU benchmark reports roughly 7–8× real time for Kokoro on a fast desktop CPU; plan for **2–4× real time per stream on VPS cores** with 2 concurrent streams. |
| `embedder` (Phase 03) | TEI CPU | ~1.5–2 GB RAM; `cpus: 2` limit |
| `worker` | API image | ~300 MB; audits are I/O-bound (upstream calls) |
| `api`, `postgres`, `nginx` | as before | unchanged |

- **Recommended VPS:** 8 vCPU and 16 GB RAM. Minimum 4 vCPU / 8 GB, with `CBG_TTS_CONCURRENCY=1`.
- **Exit benchmark** (recorded in the close-out, not in CI): a 300-word scene gets its first audio in under 1.5 s and sustains at least 1.5× real time with 2 concurrent readers on the target VPS.
- **Nginx:** `/api/v1/audio/` (16 KiB bodies, 60 s reads, unbuffered) and `/api/v1/images/` (16 KiB bodies, 90 s reads), in the Compose templates and host vhosts.
- `.env.example`, README and CI are updated. CI never pulls the TTS image: tests use the fakes (§9).

### 7.2 Staff view (counts only)

The admin AI tab adds, per day:
- background jobs (queued, done, deferred, failed) and results by status (pending, delivered, accepted, rejected, superseded, expired);
- speech characters, audio seconds, cache hits and cache bytes;
- images generated and refused.

There are no titles, prompts, voices per character, images or text. Staff can't trigger, read or delete a writer's results.

---

## 8. Contract with the Branch repo

- **Provider preset:** one `openai-compatible` provider at `https://api.createbegreat.com/api/v1/ai/openai/v1` with the device token, with capabilities `text`, `image`, `speech` and models `cbg-standard`, `cbg-image`, `cbg-voice`. Branch needs no new provider kind.
- **Read Aloud:** call `/api/v1/audio/script` per scene when the CBG engine is selected, then `/audio/speech` per sentence of each segment. With browser voices it can segment locally with `branch_core_wasm` (`dialogue`).
- **Voice cast:** a new Branch table (narrator plus character → voice), synced; an editor with audition via `/audio/voices/{id}/preview`.
- **Background reviews:** a per-project toggle (maps to `ai_background`, PATCH on the Phase 02 project); an inbox pulling `/api/v1/ai/results`; decisions go through Branch's existing flows, then `ack`.
- **Images:** the "Generate with CBG" path calls `/api/v1/images/entity` (canon-aware) or `/images/generations` (writer-edited prompt). The result goes to `VisualProposalPreview`.
- **New v1 codes:** `image_refused`. Existing: `fair_use_limited`, `ai_unavailable`, `unsupported_request`, `ai_excluded`, Phase 01 denials.

---

## 9. Testing & exit criteria

Everything runs offline and deterministically, as in Phase 03: the Phase 03 socket guard, cassettes for audit LLM calls, `FakeEmbedder`, and new fakes:
- **`FakeTts`:** deterministic WAV/MP3 bytes derived from `sha256(voice ‖ speed ‖ text)`, with duration proportional to length, plus a fake `/v1/audio/voices`;
- **`FakeImageUpstream`:** a deterministic PNG drawn from the prompt hash, with a refusal mode.

CI never pulls the Kokoro image or calls an image provider.

### 9.1 Rust
`dialogue` vectors (quotes, tags, em-dash, alternation, surrogates, empty), with UTF-16 offsets that slice back exactly. Python and WASM parity.

### 9.2 Python (`pytest`, real PostgreSQL + pgvector)
- **Audits:**
  - auto trigger only on `completed` scenes and only with `ai_background`; debounce coalesces pushes; cooldown and daily cap; manual trigger counts against the consult cap;
  - entitlement deferral (paused, frozen and locked out send nothing upstream);
  - results sealed (no plaintext in the DB dump); RLS cross-user isolation; head re-validation supersedes stale quotes and deleted ids;
  - rejected, dismissed and intentional memory honoured at creation and delivery; ack transitions; expiry;
  - purge on delete, `ai_index=false` and `ai_background=false`; never mutates.
- **TTS:**
  - OpenAI shape, formats and voice validation (blends, OpenAI name mapping);
  - cache hit means no TTS call; an edited scene re-renders only the changed sentences (call counter);
  - cache sealed and HMAC-keyed; LRU and TTL eviction; per-user isolation;
  - concurrency semaphore → 503;
  - `/audio/script` offsets slice back to the head prose and use the request or synced cast;
  - entitlement matrix; fair use in characters.
- **Images:**
  - OpenAI shape; PNG output with metadata stripped; no `url` mode;
  - entity endpoint prompt equals the Branch-generated `promptCraft` vectors; scope and `ai_excluded` checks;
  - refusal → 422; timeouts, 5xx and the breaker → 503; provider swap is config-only; ZDR attestation guard in prod;
  - entitlement matrix; fair use.
- **Privacy:** sentinel prose, sentence and prompt never appear in logs, the DB, error bodies, `ai_usage` or the staff view.
- **Infra and contract:** migration `0004` up/down/check; OpenAPI snapshot; all Phase 01–03 suites stay green.

### 9.3 Playwright
- The account page shows a per-project "Background reviews" toggle (only when "Include in AI" is on) and a pending-results count.
- The admin AI tab shows audit, speech and image counts for support and billing roles, with no content.

### 9.4 Exit criteria — Phase 04 is DONE when
- [x] Background audits run in the worker on qualifying pushes (opt-in) and on request; results are sealed, RLS-isolated, re-validated at delivery, and pulled and acknowledged as standard Proposals and Findings.
- [x] `/audio/speech` (OpenAI-compatible, Kokoro self-hosted) serves Read Aloud with narrator and per-character voices through `/audio/script`; the sentence cache prevents re-rendering unchanged prose; a local benchmark is recorded (§12 N16) — **the target-VPS benchmark is still to be recorded at deployment**.
- [x] `/images/generations` and `/images/entity` return PNG Visual Proposal payloads from a ZDR upstream; nothing is stored and canon is never mutated.
- [x] The entitlement matrix, kill switches, "Include in AI", rejection memory and invisible fair use hold for every new endpoint and job.
- [x] Rust, pytest, Playwright and CI are green and offline (CI-identical local runs, including CI's database-port configuration; GitHub CI runs when `main` is pushed after review). Docs, `.env.example` and the staff counts view are updated. Decisions are resolved and recorded here.

---

## 10. Decisions (all recommendations approved 2026-12-02)

| # | Decision | Recommendation |
|---|---|---|
| D4-1 | Background reviews on by default, or opt-in per project? | **Opt-in per project** (`ai_background`, default off): they send prose to the chat upstream without a click each time. |
| D4-2 | Auto-trigger rule | A scene became `completed` or a completed scene's prose changed; 15 min debounce; 1 run per project per 6 h; 6 auto runs per user per day. Manual runs share the consult cap (30/day). |
| D4-3 | Job storage | A new `ai_jobs` table (not extending `index_jobs`), same worker and claim loop; background jobs run below index jobs; `CBG_AUDIT_CONCURRENCY=2` globally. |
| D4-4 | Delivery model | **Pull + ack** (`/ai/results`). The server never writes results into the synced project (that would mutate the vault). |
| D4-5 | Where the voice cast lives | **Branch project data** (synced), with an inline request override. The server stores no cast. |
| D4-6 | Dialogue attribution | **Deterministic Rust rules** in v1 (shared WASM). LLM-assisted attribution can come later as an opt-in background job. |
| D4-7 | Audio rendering and caching | **On demand per sentence**, with an **encrypted per-user sentence cache** (HMAC key; 1 GiB LRU; 60 days). Finer than a scene-hash cache, so small edits re-render only what changed. |
| D4-8 | Speech for paused accounts | Entitled only, cache hits included (speech is a generation). |
| D4-9 | Image providers at launch | **Fireworks** (ZDR by default) as primary, **Together** with organisation ZDR on as alternate; **fal excluded** at launch. A prod guard requires `CBG_IMAGE_ZDR_ATTESTED`. |
| D4-10 | Image output | Always PNG `b64_json`, metadata stripped, never stored, never a URL. |
| D4-11 | Canon-aware images | Add `/images/entity` with a Python `promptCraft` port validated by vectors from Branch's TypeScript. |
| D4-12 | Prompt policy | Length, control-character, style and size limits, plus the provider's safety checker; no extra classifier at launch. |
| D4-13 | Fair-use defaults | Speech: 8,000-character burst, 150 chars/s refill, 300k chars/day soft ceiling. Images: burst 6, 1/min refill, 60/day soft ceiling. All invisible, `429 fair_use_limited`. |
| D4-14 | Compose and sizing | +1 service `tts` (6 total); recommended VPS 8 vCPU / 16 GB; CPU limits per service; benchmark recorded at close-out. |
| D4-15 | Paths | Canonical `/api/v1/audio/*` and `/api/v1/images/*`, plus aliases under `/api/v1/ai/openai/v1/`, so one Branch provider entry covers text, image and speech. |
| D4-16 | Transcription | Deferred (Branch keeps browser speech recognition). |

---

## 11. Milestones

1. **M1** Migration `0004` (`ai_jobs`, `ai_results`, `audio_cache`, `projects.ai_background`, `ai_usage` speech/image columns), RLS, sealing helpers.
2. **M2** Audit jobs: triggers, debounce and cooldown, specialists reuse, guard, dedupe, sealed results.
3. **M3** Results inbox (pull, head re-validation, ack, expiry, purge) and the account-page toggle.
4. **M4** `tts` service, `/audio/speech`, voices and previews, sentence cache, semaphore, fair use; VPS benchmark.
5. **M5** Rust `dialogue` + bindings and vectors; `/audio/script` with cast resolution.
6. **M6** Image adapters (Fireworks, Together, OpenAI-style), `/images/generations`, `promptCraft` port and vectors, `/images/entity`, PNG re-encode, prod ZDR guard.
7. **M7** Staff counts, nginx, Compose, `.env.example`, README, CI.
8. **M8** Exit-criteria walkthrough, close-out notes, tag `phase-04-complete`.

---

## 12. Implementation notes (recorded at close-out)

Where the build resolved an ambiguity or refined the text above. None changes a Phase 01–03 contract.

| # | Topic | What was built, and why |
|---|---|---|
| N1 | Dialogue rules | As §3.3, plus two refinements found by the vectors: a short quoted run (≤ 3 words, no punctuation inside) in the middle of a line is a **scare quote** and stays narration (`the “safe” road`), and an unclosed single quote is narration (`rock ‘n roll`). The "adjacent narration" rule includes an **action beat**: narration on the same line that names exactly one cast member (`Tobin frowned. “Not yet.”`). |
| N2 | Voice cast contract | Branch table `voice_casts`, keyed by story id: `{narrator, unattributed, characters: {character_id: voice}}`. Characters without a voice get a stable default (hash of the id) that is never the narrator's or the unattributed voice. A character's first name is an alias when it is unique and at least 3 letters. |
| N3 | Auto trigger | Detected from the index job's changed sources, so no extra diffing: a scene's prose (blob hash) or its record card. The `manuscript_scenes` card now includes its status, so `drafting → completed` is a card change (one-time re-embed of scene cards). A project's first full index never triggers: turning reviews on doesn't re-review history; a manual review covers that. |
| N4 | Background summaries | The Story Architect proposes `plot_nodes.actual_summary` only for plot nodes whose linked scenes are **all** `completed`. |
| N5 | Fingerprints and dedupe | Findings keep Branch's fingerprint and evidence hash; proposals use the sorted Branch field fingerprints. A result already pending or delivered for the project is not stored twice. |
| N6 | Delivery | A pull marks results `delivered`; delivered but undecided results are offered again until acknowledged (crash-safe). `seen` keeps them offered. Decided payloads are wiped after 7 days. Expiry runs lazily on pull and in the worker's hourly housekeeping, user by user (RLS applies to the worker too). |
| N7 | Scheduling | The global `CBG_AUDIT_CONCURRENCY` cap holds across workers through a transaction advisory lock in the claim. Reviews run only when no index job is due. Upstream failure → retry after 10 min × attempts; `failed` after 3. |
| N8 | Run-time gate | `evaluate(user, no device, app "branch")`. Not entitled, app disabled, or any kill switch → `deferred` with nothing sent upstream. |
| N9 | Speech cache | Key = HMAC-SHA256 under the vault key of `[engine version, voice, speed, format, text]`; objects under `audio/` with vault-HMAC names, sealed `CBGA1`. An optional `project_id` in the speech body (ignored by OpenAI clients) links entries to a project for purge on delete; a hard purge sets it NULL and the 60-day expiry removes the audio. |
| N10 | Speech input | Accepted models: `cbg-voice`, `tts-1`, `tts-1-hd`; OpenAI voice names map to Kokoro voices; blends of at most 2 curated voices. Voice previews use fixed text and are cached in memory for everyone (no user data). |
| N11 | Images default off | `CBG_IMAGES_ENABLED` defaults to false so existing production configurations keep starting. Turning it on in prod requires Fireworks or Together, HTTPS, a key and `CBG_IMAGE_ZDR_ATTESTED=true`. fal is not implemented (D4-9). |
| N12 | Image adapters | Built to each provider's documented API: Fireworks FLUX workflow `text_to_image` (image bytes or base64), Together and OpenAI-style `/images/generations` (base64), with one retry on 429/5xx and refusal detection. Tested offline with mock transports; the first live call happens at deployment. Output is decoded and re-encoded with Pillow (new dependency) as a PNG with no metadata. |
| N13 | promptCraft port | Ported to Python with Branch's `Intl.Segmenter('en')` sentence rules (UAX #29: `Mr.` ends a sentence; `e.g. the`, `2.5`, `U.S.A.` don't; `…` isn't a terminator). It reproduces all Branch-generated vectors: 18 first-sentence, 18 trim, 40 style, 8 aspect and 24 prompt cases. Generator committed at `test-vectors/fixtures/generate/branch-image-vectors.test.ts`. `/images/entity` mirrors Branch's `draft()` (world for setting and mood, map places, profile visual style). |
| N14 | Fair use | Speech and image buckets live alongside the request bucket in `ai_buckets`. Speech, images and background-review requests don't count towards the daily chat-generation ceiling; the background generations themselves (`audit:*`) do. |
| N15 | Kokoro image | Pinned to `v0.8.2` by digest (newer than the release page's v0.8.1 when the spec was written). Verified locally: 68 voices served, including all 22 curated ids; MP3 and voice blends work with the exact request the API sends. |
| N16 | Benchmark | Local, indicative only (Docker Desktop, `tts` limited to 4 CPUs on a 16-core host): a short sentence in 0.9 s; 320 words read sentence by sentence at **2.3× real time** on one stream; the first, longer sentence took 2.6 s. The §7.1 target-VPS benchmark (first audio < 1.5 s, ≥ 1.5× real time with 2 concurrent readers) is **still to be recorded on the server**; if first-audio latency misses, lower `CBG_TTS_CONCURRENCY`, give `tts` more CPUs, or have Branch request the first sentence while splitting long ones. |
| N17 | E2E | The E2E API runs fake speech and images; background reviews run via `POST /__test__/ai/run-audits`. |
| N18 | Staff | The AI tab adds daily speech characters, cache hits and images, background jobs and results by status, and the speech-cache size. Counts only. |

**Amendment (9 Dec 2026): image generation retired from Branch.** Branch no longer generates images (hosted or Built-in illustration); creators upload their own images to a story Gallery. Production runs `CBG_IMAGES_ENABLED=false` (`check-config` reports SKIP), the `/api/v1/images/*` routes stay behind the 503 gate for one release and are then removed with `images.py`, `promptcraft.py` and the image fair-use bucket. Image generation moves to a separate future CBG Hub Image Studio app. Together AI was never contracted and is not a processor.
