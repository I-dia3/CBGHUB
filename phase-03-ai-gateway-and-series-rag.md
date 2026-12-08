# Phase 03 — Server-Side AI Gateway & Full-Series Semantic RAG

**Status:** Complete ✅ 2026-12-02 — exit criteria met (§9.4); decisions in §10; implementation notes in §12
**Date:** 2026-12-01
**Builds on:** Phase 01 (identity, entitlement, devices, audit) and Phase 02 (encrypted vault: `projects`, `project_entries`, `project_records`, `blobs`; device sync tokens).
**Binds to:** Branch `c0c8aaf` Phase 10/11 contracts: `PERSONA` v1, `WIRE_SCHEMA` / `AssistantResult`, `FINDINGS_SCHEMA` / `ConsultFinding`, `OutputValidator`, `AssistantMemory`, `WriterProfile`.
**Scope in one line:** One server-side AI gateway (OpenAI-compatible plus Branch-native) on a swappable open-weight upstream, grounded by per-user, incrementally indexed, full-series semantic retrieval over the synced vault. It returns only validated Proposals, Ideas and Findings, never canon writes or manuscript prose.

---

## 0. Goals, non-goals, principles

### Goals

1. **Gateway:** all AI calls for CBG apps go through `api.createbegreat.com`, and upstream keys never reach a client. It offers an OpenAI-compatible tier (so Branch's existing `openai-compatible` provider path works with only an auth change) and a Branch-native tier that adds retrieval, specialists and server-side validation.
2. **Swappable upstream:** one OpenAI-compatible upstream layer with model aliases (`cbg-standard`, `cbg-fast`, `cbg-review`). Moving from a hosted open-weight provider to a dedicated flat-rate vLLM server later is a **config change only**.
3. **Fair use without meters:** invisible, server-side abuse limits. Writers never see token counts; at worst they see a friendly "give it a minute".
4. **Full-series RAG:** synced Stories and multi-book Universes are indexed into `pgvector`, strictly per user and project, incrementally on every pushed revision. Retrieval returns verbatim excerpts and canonical ids that Branch's quote verification and "Jump to Source" can rely on.
5. **Specialists, one voice:** Developmental Editor, Continuity Showrunner, Story Architect and Brainstorm Partner all speak as Branch's single "Assistant" persona, honour the `WriterProfile` and `assistant_memory`, and emit only contract-valid output.
6. **Offline, deterministic tests:** fake embeddings, recorded upstream responses, and a hard network block in tests.

### Non-goals (deferred)

| Deferred | To |
|---|---|
| Background continuity *audits* that run unprompted, TTS, Visual Studio, image generation through the gateway | Phase 04 |
| Billing-plan-based AI tiers, paid overage | Phase 05 |
| Fine-tuning or training on user content (**never** without explicit opt-in; not planned) | — |
| Indexing local-only `.branch` files (only cloud-synced projects are indexed) | — |
| Hybrid lexical (full-text) search — would require storing plaintext lexemes (§6, D3-10) | Later, if needed |
| Branch-repo UI and engine work (a new `cbg` engine, disclosure copy) — this repo defines the contract (§8) | Branch repo |

### Principles

1. **Proposals, never mutations.** The server reads the vault and writes nothing to it. Every AI output is a Proposal, Idea or Finding draft for the writer to decide on. Branch's `OutputValidator` stays the final gate; the server pre-validates so bad output never even leaves.
2. **Evidence or silence.** A quote that isn't verbatim in the named scene is stripped (and a Finding resting on it is dropped). A cited id that isn't in the project's scope is dropped. Model Findings are never `contradiction`.
3. **Per-user isolation in depth.** Query filters, Postgres row-level security, separate per-project indexes, and tests that try to break them.
4. **Prose is transient.** Plaintext exists only in memory while chunking, embedding or prompting. Chunk text is **not stored**; excerpts are re-read from the encrypted blob at query time. Prompts, completions and prose are never logged.
5. **One implementation of shared rules.** Branch's fingerprint, normalisation and quote rules are ported once (Rust `branch_core`, with vectors generated from Branch's own TypeScript), exactly as the `.branch` format was in Phase 02.

---

## 1. Architecture

```
 Branch (web/desktop)
   │  cookie session (web) · device sync token (desktop, Phase 02)
   ▼
 api.createbegreat.com ── /api/v1/ai/*
   ├─ entitlement gate (Phase 01 evaluate) ── fair-use limiter (Postgres buckets)
   ├─ OpenAI-compatible tier  /api/v1/ai/openai/v1/{chat/completions, models}
   ├─ Branch-native tier      /api/v1/ai/{assist, consult, retrieve, index-status}
   │     ├─ specialist router → prompt builder (PERSONA v1 + WriterProfile brief + memory)
   │     ├─ retriever ──────────► pgvector (rag_chunks, per user/project, RLS)
   │     │                         └─ excerpts re-read from encrypted blobs (Phase 02)
   │     └─ output guard (schema · scope · verbatim quotes · rejected fingerprints · no-prose)
   └─ Upstream layer (OpenAI-compatible): CBG_LLM_BASE_URL, CBG_EMBED_BASE_URL
                                          (hosted open-weight → later flat-rate vLLM)
 worker (same image, `python -m app.worker`)
   └─ index_jobs (SKIP LOCKED) ── diff revision vs index ── chunk ── embed ── upsert / delete
```

---

## 2. AI Gateway

### 2.1 Authentication & entitlement

- **Desktop:** `Authorization: Bearer <device sync token>` (Phase 02 §4.1). This is the token Branch's provider code already sends as an "API key", so the OpenAI-compatible tier works with Branch's existing provider path.
- **Web:** cookie session + CSRF/Origin (Phase 01).
- **Gate:** every AI endpoint requires `evaluate()` → **entitled**. `paused` (staff pause or subscription ended), `frozen`, `locked_out`, `device_revoked` and `app_disabled` → `403 <code>`. Precedence is Phase 01's: `locked_out > frozen > device_revoked > paused`. Index-status reads follow Phase 02's read-only rule; **no new generation** for paused accounts.
- AI can be disabled per app (`app_registry.ai_enabled`) and globally (`CBG_AI_ENABLED`) as a kill switch → `503 ai_unavailable`.

### 2.2 OpenAI-compatible tier (drop-in)

`POST /api/v1/ai/openai/v1/chat/completions`, `GET /api/v1/ai/openai/v1/models` — OpenAI wire format, including `stream: true` (SSE).

- **Models are aliases only** (`cbg-standard`, `cbg-fast`, `cbg-review`). Upstream model names, URLs and keys are never exposed.
- **Contract-bound (D3-6):** a request must carry `response_format: {type: "json_schema", json_schema: …}` equal to one of Branch's contract schemas (`WIRE_SCHEMA`, `FINDINGS_SCHEMA`; their canonical hashes are pinned in config). Anything else gets `400 unsupported_request`. This makes the tier a Branch structured-output channel, not a free general-purpose LLM proxy or a ghostwriter.
- The server **prepends** its own system message (CBG preamble: the persona charter's non-negotiables plus "never write manuscript prose"), caps `max_tokens`, and runs the §5 output guard on the parsed result. Failures are returned as an empty contract result plus `x-cbg-dropped` counts.
- No RAG on this tier: the client built the context. It exists so Branch can switch its current provider path to CBG on day one.

### 2.3 Branch-native tier

| Method & path | Purpose | Specialist |
|---|---|---|
| `POST /api/v1/ai/assist` | Phase 10 features (editorial companion, field assist, brainstorm, manuscript sync, timeline, bible, ask) with server RAG | Editor / Architect / Brainstorm (§4) |
| `POST /api/v1/ai/consult` | Phase 11 model review (one lens, or all) over a story or universe | Continuity Showrunner |
| `POST /api/v1/ai/retrieve` | Semantic search: passages and records for a query (Branch "Find" and quote lookups) | — (no LLM) |
| `GET /api/v1/ai/index-status?project_id=` | `{indexed_revision, head_revision, state, sources, chunks}`. Never contents. | — |

`/assist` request (mirrors Branch's `AssistantRequest`):

```json
{
  "feature": "manuscript_sync", "intent": "summary",
  "project_id": "<cbg project uuid>", "story_id": "<branch story id|null>", "universe_id": "<branch id|null>",
  "anchor": {"plot_node_id": "...", "scene_ids": ["..."], "entity_type": "...", "entity_id": "...", "field": "..."},
  "writer_input": "...", "count": 5, "thread_id": "...",
  "writer_brief": {"directness": "direct", "tone": "...", "avoid": "...", "signature_words": ["..."], "...": "..."},
  "recent_rejections": ["<fingerprint>", "..."],
  "client_revision": 42
}
```

Response: `{result: <AssistantResult wire>, sources: [Source], dropped: {quotes, out_of_scope, rejected, prose, schema}, request_id, model: "cbg-standard", revision}`.

`client_revision` tells the server which synced revision the writer is looking at. If the index lags, the response says `index_lag: n` and still answers from the latest indexed revision. Excerpts are always verified against the **head** revision's prose.

### 2.4 Upstream layer (swappable)

- `LlmUpstream`: an OpenAI-compatible HTTP client (`httpx`) with `CBG_LLM_BASE_URL`, `CBG_LLM_API_KEY` and `CBG_LLM_MODELS` (`alias → upstream model, context window, max output, supports json_schema`). LiteLLM, vLLM, Ollama, TGI or any hosted provider all work by URL. **Swapping providers is config-only.**
- `Embedder`: `CBG_EMBED_BASE_URL`, `CBG_EMBED_MODEL`, `CBG_EMBED_DIMS` (OpenAI `/v1/embeddings`).
- Structured output uses `json_schema` when the alias supports it, otherwise JSON mode. A parse failure gets **one** repair attempt and then an empty result. The schema is enforced again by the guard regardless.
- Timeouts (connect 5 s, total 90 s; `cbg-review` 180 s), two retries with jitter on 429/5xx, and a per-upstream circuit breaker → `503 ai_unavailable` with a calm message.
- Fakes for tests: `FakeEmbedder` (deterministic feature hashing, §3.3) and `CassetteUpstream` (recorded responses keyed by specialist and a prompt hash, §9).

### 2.5 Fair use (no token anxiety)

Writers never see tokens. The server enforces invisible ceilings, all config (D3-8):

| Limit | Default |
|---|---|
| Burst | token bucket: 20 requests, refill 1 per 3 s, per user (shared by all AI endpoints) |
| Concurrency | 2 in-flight generations per user (lease rows, 120 s expiry) |
| Daily soft ceiling | 600 generations/day per user; beyond it, the bucket refills 4× slower (never a hard wall) |
| Consult runs | 30 model reviews/day per user |
| Per request | ≤ 32k input tokens (the retriever trims to the specialist's budget), ≤ 4k output tokens |

Exceeding a limit returns `429 fair_use_limited` with `{message: "You've been working fast — give it a minute.", retry_after}`, and **no** usage numbers.

`ai_usage` keeps daily per-user aggregates (requests, tokens, drops, upstream errors) for ops and abuse review, never content. Staff see counts only.

---

## 3. Full-series semantic RAG (`pgvector`)

### 3.1 What is indexed

Only **cloud-synced** projects (Phase 02), at their head revision, unless the writer excludes a project (`projects.ai_index = false`, D3-14).

| Source | Unit | Identity / change key |
|---|---|---|
| Scene prose `manuscript/<scene_id>.txt` | paragraph-aligned chunks | `scene:<scene_id>`; changes when the file's blob hash changes (Phase 02 `project_entries.blob_hash`) |
| Entity records in `characters`, `worlds`, `locations`, `events`, `plot_nodes`, `canon_notes`, `relationships`, `manuscript_scenes` (titles and summaries only) and universe `universes`, `shared_characters`, `shared_worlds`, `shared_locations`, `shared_relationships`, `factions`, `artifacts` | one "record card" (split if long) | `record:<source_path>#<table>/<key>`; changes when the Phase 02 record fingerprint changes |

Story ownership is carried through for universes: each scene and record knows its Branch `story_id`, and `stories/<id>.json` order gives the book order. Cross-book retrieval can therefore say "Book 2, Chapter 7".

### 3.2 Chunking (Rust, shared and deterministic)

`branch_core::rag::chunk_scene(text) -> [Chunk{index, start, end}]`, with offsets in **UTF-16 code units**, matching JavaScript string indices so Branch can highlight directly:

- Split on blank lines (Branch's paragraph rule). Pack whole paragraphs into chunks targeting about 1,400 characters (minimum 400, maximum 2,400), with a one-paragraph overlap.
- A paragraph over the maximum is split at sentence boundaries, then hard-split at whitespace. Never mid-word.
- Identical text always gives identical chunks (vectors shared with WASM and Python).

**Record cards** are rendered in Python from a per-table allowlist of human-meaningful fields (name, role, description, motivation, rules, summaries, …), in a fixed order: `"{Entity noun}: {name}\n{field label}: {value}…"`. Ids, ownership and timestamps are excluded. Cards are embedded but never shown; retrieval returns the record id, and Branch shows its own record.

### 3.3 Embeddings

- **Model (D3-3):** `Qwen3-Embedding-0.6B` (Apache-2.0, 1024-d, long context), served OpenAI-compatibly. The recommendation is to self-host it on the VPS (CPU, `text-embeddings-inference`), so embeddings never leave CBG infrastructure. **Amended 2026-12-08 (D3-3):** production uses Fireworks serverless `qwen3-embedding-8b` at 1024 dimensions under zero data retention; the self-hosted TEI stays available as an option.
- **Storage:** `halfvec(1024)` (half the size of `vector`, with negligible recall loss), L2-normalised, cosine distance.
- **Versioning:** each chunk records `model_id`. Changing the model writes a new `embedding_models` row and re-indexes in the background. Queries use only the active model, so there is never a mixed-model search.
- **Tests:** `FakeEmbedder` maps text → 1024-d via feature hashing of normalised word unigrams and bigrams, then L2-normalises. It is deterministic, offline and lexically meaningful, so retrieval tests assert real rankings.

### 3.4 Schema (migration `0003`)

```
embedding_models   id text PK ('qwen3-embed-0.6b@1024'), dims int, status active|retired, created_at
rag_sources        project_id FK→projects ON DELETE CASCADE, source_key text, model_id FK,
                   user_id uuid, kind scene|record, story_id text NULL, chapter_id text NULL,
                   scene_id text NULL, table_name text NULL, record_key text NULL,
                   content_key bytea (blob hash or record fingerprint), indexed_revision int,
                   chunk_count int, updated_at
                   PK (project_id, source_key, model_id)
rag_chunks         id bigint identity PK, user_id uuid NOT NULL, project_id FK→projects ON DELETE CASCADE,
                   source_key text, model_id FK, chunk_index int,
                   char_start int, char_end int,            -- UTF-16 offsets into the scene text
                   text_sha256 bytea,                       -- verifies the excerpt re-read from the blob
                   token_estimate int, embedding halfvec(1024) NOT NULL
                   INDEX (user_id, project_id, model_id)
                   -- NO chunk text, NO tsvector
index_jobs         id, project_id FK, user_id, target_revision, status queued|running|done|failed|superseded,
                   attempts, run_after, locked_by, locked_at, error_code, created_at, finished_at
                   UNIQUE (project_id) WHERE status = 'queued'   -- newest revision supersedes
ai_usage           user_id, day date, feature text, requests, input_tokens, output_tokens, dropped, errors
                   PK (user_id, day, feature)
ai_buckets         user_id PK, tokens real, refreshed_at, inflight int, inflight_until
projects           + ai_index boolean NOT NULL DEFAULT true
app_registry       + ai_enabled boolean NOT NULL DEFAULT true
```

**Row-level security:** `rag_sources` and `rag_chunks` have `ENABLE ROW LEVEL SECURITY` with the policy `user_id = current_setting('cbg.user_id', true)::uuid`. Every request and job runs `SET LOCAL cbg.user_id = <caller>` in its transaction. A query that forgets its `WHERE user_id = …` still sees nothing of anyone else's, and without the setting it sees nothing at all. (`cbg_app` is not the table owner, so RLS applies to it; tests prove it.)

**Search:** exact (brute-force) cosine KNN **within the caller's project set**, using the btree on `(user_id, project_id, model_id)`. A large series (300k words) is about 2–4k chunks, which is milliseconds exactly and has no approximate-index recall loss under per-user filtering. An HNSW index with pgvector's iterative scan is the documented scale path (D3-5).

### 3.5 Incremental indexing

1. `sync.commit` (Phase 02) enqueues `index_jobs(project, target_revision = new head)` in the **same transaction**. A newer revision supersedes a queued older one.
2. The worker claims jobs with `FOR UPDATE SKIP LOCKED`. It diffs the head's `project_entries` and `project_records` against `rag_sources`:
   - **unchanged** `content_key` → skip (no decrypt, no embed);
   - **changed or new** → decrypt the blob (scene) or table file (record), chunk or render the card, embed in batches, then replace that source's chunks in one transaction;
   - **gone** → delete its source and chunks.
3. Embedding happens **outside** DB transactions. Each source's write is atomic. A crash loses at most one source's work; the job retries with backoff and is marked `failed` after 5 attempts.
4. **Deletion is immediate:** soft-deleting a project (Phase 02 `DELETE`) deletes its `rag_sources` and `rag_chunks` in the same transaction; purge cascades. Excluding a project from the index (`ai_index=false`) does the same.
5. Editing one scene in a 300,000-word manuscript re-embeds one scene's chunks plus any changed records (tested by counting embed calls).

### 3.6 Retrieval

`retrieve(user, projects, query, *, anchor, budget)`:

1. Embed the query (specialist-specific query text: the intent, anchor entity names, and writer input).
2. KNN over the caller's projects (RLS + filter), top 4×k candidates.
3. **Always include** the anchor record(s), anchor scene(s), and for universes the shared-canon records they reference.
4. MMR diversity (λ = 0.7), a per-source cap (3 chunks per scene), and a token budget per specialist. Book and chapter order are kept for continuity work.
5. **Excerpt materialisation:** re-read the scene's blob (decrypt), slice `[char_start, char_end)` in UTF-16 units, and check `SHA-256(slice) == text_sha256`. A mismatch means a stale index, so the excerpt is dropped and a reindex queued; stale text is never served.

**Source** (returned to Branch and used in prompts):

```json
{"kind": "passage", "story_id": "...", "chapter_id": "...", "scene_id": "...", "excerpt": "…verbatim…",
 "char_start": 1204, "char_end": 2511, "score": 0.83}
{"kind": "record", "story_id": "...", "ref": "data/story.json#characters/char_…", "entity_type": "character",
 "entity_id": "char_…", "score": 0.79}
```

---

## 4. Specialists (one Assistant)

Every specialist is an internal pipeline (retrieval profile + prompt template + output schema + guard rules) behind the **same persona**:

- **System prompt** = Branch `PERSONA` v1 (verbatim; a contract test compares it with Branch's text) + `DIRECTNESS_NOTE[directness]` + the **Writer brief** (tone, inspirations, avoid, how-I-work, spelling, prose signature: sentence length, dialogue ratio, POV/tense, signature words) + the specialist's role paragraph (never a different name or voice).
- **Writer brief source (D3-7):** the `writer_brief` in the request, which Branch builds and which honours `send_brief=false` live. If none is sent, the server uses the synced `data/writer-profile.json` only when that profile says `include_in_files && send_brief`. Otherwise there is no brief.
- **Memory:** `assistant_memory.rejected` (and `intentional` / `dismissed_findings` for the Consultant) is read from the synced head (`data/story.json` / `stories/*.json` / `universe_memory`), unioned with `recent_rejections` (≤ 500, not yet synced). Matching proposals and ideas are dropped **after** generation (fingerprints computed with the ported Branch algorithm, §7). The prompt also lists recent rejections briefly as "don't suggest again".

| Specialist | Branch features / intents | Retrieval profile | Output |
|---|---|---|---|
| **Developmental Editor** | `editorial_companion` (questions, outline), `field_assist` (fill, revise, phrasing), `ask`, `bible` | anchor stage/entity, its relations, closest scenes | `AssistantResult`: Socratic `questions`, outline `create`/`update` Proposals (plot nodes) |
| **Continuity Showrunner** | `consultant` (lenses: contradiction, gap, logic, world, relationship) | for each subject: every passage across **all books** mentioning it, ordered by book/chapter; setups ↔ later payoffs | `FINDINGS_SCHEMA` → Finding drafts: `certainty ∈ {check, gap}` only, every quote verbatim with `scene_id` |
| **Story Architect** | `manuscript_sync` (summary), `timeline` | a plot node's `planned_summary` + its linked scenes' prose (full scenes, budget permitting) + neighbours for pacing | `update` Proposals for `plot_nodes.actual_summary` (and `manuscript_scenes` summary fields), pacing-drift notes in `message`, anchored excerpts |
| **Brainstorm Partner** | `brainstorm` (whatifs, related, connections) | anchor entity + canon neighbourhood + thematically similar passages | `ideas` with `cites` (and `idea` Proposals) |

Routing is by `(feature, intent)`. An unknown pair gets `400`. The specialist name is never shown to the writer; it is recorded only in `ai_usage.feature` and logs.

---

## 5. Output guard (server pre-validation)

Applied to **every** generation, on both tiers, before anything is returned:

1. **Schema:** parse to `WIRE_SCHEMA` / `FINDINGS_SCHEMA` (closed objects, Branch `LIMITS`: ≤ 60 proposals, ≤ 12 ideas, ≤ 10 questions, text ≤ 4000, rationale ≤ 600, …). Out-of-shape items are dropped.
2. **Scope:** every `entity_id`, cite and subject must exist in the project at head (from `project_records`; universe scope includes its shared canon). Out-of-scope references drop the item.
3. **Verbatim quotes:** every `anchor.excerpt` / Finding `quotes[].text` (trimmed, ≥ 8 characters) must occur **exactly** in the decrypted head prose of the named scene. A failed Finding is dropped (Branch's rule). A failed proposal anchor is stripped and the proposal kept only if it stands without it.
4. **Certainty:** model Findings must be `check` or `gap`. Anything else (including `contradiction`) is dropped (D3-12).
5. **No ghostwriting:** proposals may not target manuscript text. `manuscript_scenes` and `plot_nodes` accept only allowlisted metadata fields (titles, summaries, POV, status); no proposal can carry scene prose. `message` / `explanation` / idea text are length-capped; an output whose message is mostly fiction-formatted prose (long dialogue/narrative run without question or proposal structure) is replaced by a short refusal message (heuristic, logged as `dropped.prose`).
6. **Memory:** drop items whose Branch fingerprint is in rejected memory, or (for Findings) in intentional or dismissed marks.
7. **No cross-user data:** prompts are assembled only from the caller's retrieved sources, which RLS guarantees.

Branch then runs its own `OutputValidator` (pending-repeat checks, allowlists, filled-field rules) as the final gate. The server never needs to be trusted for safety, only for usefulness.

---

## 6. Privacy & security model

| Concern | Design |
|---|---|
| Who sees prose | The CBG API/worker (in memory only), the embedding service (Fireworks under zero data retention since the D3-3 amendment of 2026-12-08, or the self-hosted TEI), and the chat upstream (third-party at launch, D3-1). Nothing else. |
| Third-party upstream | Contractually zero data retention and no training. Branch shows a one-time disclosure naming the processor (its existing `disclosures` mechanism) before first CBG AI use. Moving to self-hosted vLLM removes the third party entirely (config-only). |
| Stored data | Vectors, offsets and hashes only. **No chunk text, no lexemes, no prompts, no completions.** Excerpts are re-read from encrypted blobs per request. |
| Embedding inversion | Vectors can leak some semantics; mitigated by per-user RLS, no cross-user search API, DB on an encrypted volume, and immediate purge on delete. Documented as a known, accepted residual risk. |
| Isolation | Query filter + RLS (`cbg.user_id`) + per-project scoping + tests (cross-user identical content, missing `SET LOCAL`, forged project ids). |
| Logs | JSON logs carry request id, user id, feature, model alias, token counts, latency and drop counts. Never prompt, completion, query text or excerpt (sentinel tests, as in Phase 02). |
| Staff | Admin user view adds **AI usage** (requests, tokens, drops per day) and **index status** (sources, chunks, lag). No content, no queries. |
| Keys | Upstream keys only in server env; never in responses, logs or errors; prod start-up guard requires them when AI is enabled. |
| Abuse | Fair-use limiter, contract-bound OpenAI tier, per-request caps, kill switches. |

---

## 7. Rust core additions (`crates/branch_core`)

| Module | Adds |
|---|---|
| `rag` | `chunk_scene` (UTF-16 offsets, paragraph-aligned, deterministic), `utf16_slice` |
| `branch_ai` | Ports of Branch `normalize` (lowercase, non-letter/number → space, trim; Unicode `\p{L}\p{N}`) and the 64-bit dual-lane FNV-1a `hash` over **UTF-16 code units**; `field_fingerprint`, `create_fingerprint`, `idea_fingerprint`, `contains_verbatim` (trim, ≥ 8, exact substring) |

**Vectors are generated from Branch's own TypeScript** (throwaway clone, as with the Phase 02 fixtures): normalisation edge cases (accents, emoji, CJK, punctuation runs), fingerprints, and quote checks. Python and WASM bindings must reproduce them byte for byte.

---

## 8. Contract with the Branch repo

- **Engine:** Branch adds a `cbg` engine (or a preset `openai-compatible` provider pointing at `https://api.createbegreat.com/api/v1/ai/openai/v1` with the device token as key). Branch-native features call `/api/v1/ai/assist|consult|retrieve`.
- Branch keeps building `writer_brief`, honouring `send_brief`, and keeps `OutputValidator` as the final gate. It sends `recent_rejections` not yet synced.
- `Source` and `dropped` shapes, error codes `fair_use_limited`, `ai_unavailable`, `unsupported_request`, plus the Phase 01 denial codes, form the v1 AI contract.
- `PERSONA` / schema changes in Branch bump their versions. CBG pins the hashes of the versions it supports; contract tests fail on drift.

---

## 9. Testing & exit criteria

All suites are offline and deterministic: `FakeEmbedder`, `CassetteUpstream` (recorded responses committed under `server/tests/cassettes/`), a frozen clock, and a **socket guard** that fails any test that opens a connection other than to the test Postgres.

### 9.1 Rust

`chunk_scene` vectors (paragraphs, over-long paragraphs, CRLF, emoji/surrogate pairs, empty), and UTF-16 offsets that slice back to the same text. Branch-generated vectors for `normalize`, `hash` and the three fingerprints, plus `contains_verbatim`. Python and WASM parity.

### 9.2 Python (`pytest`, real PostgreSQL + pgvector)

- **Isolation:** two users with identical manuscripts never retrieve each other's chunks; `retrieve` with another user's `project_id` → 404; raw SQL as `cbg_app` without `SET LOCAL cbg.user_id` returns 0 rows; with another user's id returns only theirs.
- **Incremental indexing:** the first push indexes everything; editing one scene re-embeds exactly that scene's chunks (embed-call counter); editing one character re-embeds exactly one card; deleting a scene removes its chunks; a superseded job is skipped; a crash mid-job resumes; the index converges to a fresh full rebuild.
- **Cleanup:** project soft-delete removes sources and chunks in the same transaction; purge cascades; `ai_index=false` removes them; nothing remains for the project afterwards.
- **Retrieval quality (fake embedder):** cross-book setup → payoff retrieval returns both books in order; anchor always included; excerpts verbatim with correct UTF-16 offsets; a stale chunk hash is never served.
- **Entitlement matrix:** every AI endpoint × {entitled, paused (staff), subscription ended, frozen, locked_out, device revoked, app AI disabled, global kill switch, staff cookie, no auth}.
- **Guard:** a cassette with a fabricated quote → Finding dropped (`dropped.quotes`); out-of-scope id → dropped; `contradiction` certainty → dropped; a proposal targeting scene prose → dropped; prose-dump message → replaced; a rejected fingerprint (from synced memory and from `recent_rejections`) → dropped; intentional or dismissed Finding → dropped.
- **WriterProfile adherence:** the prompt contains the directness note, avoid-list and signature words when `send_brief`; nothing when `send_brief=false`; the client brief beats the vault profile.
- **Never mutates:** the vault head revision, blobs and records are byte-identical before and after any AI call.
- **OpenAI tier:** non-contract `response_format` → 400; streaming SSE shape; upstream names never leak; preamble present; guard applied.
- **Fair use:** burst → `429 fair_use_limited` with `retry_after` and no counts; concurrency cap; daily soft-ceiling slowdown; usage aggregates recorded.
- **Upstream:** timeouts, 5xx and the circuit breaker → `503 ai_unavailable`; swapping `CBG_LLM_BASE_URL` between two fake upstreams needs no code change.
- **Privacy:** a prose sentinel never appears in logs, DB, error bodies, `ai_usage` or staff views.
- Migration `0003` up/down/check; OpenAPI snapshot; all Phase 01/02 suites stay green.

### 9.3 Playwright

The admin user view shows AI usage counts and index status (no content); role visibility. The gateway account page shows the "Search index: up to date / updating" state and the per-project "Include in AI" toggle.

### 9.4 Exit criteria — Phase 03 is DONE when

- [x] The OpenAI-compatible tier serves Branch's contract-schema requests (streaming and non-streaming) through a config-selected upstream; switching upstreams is config-only (tested).
- [x] `/assist`, `/consult`, `/retrieve` return guard-validated, persona-consistent output grounded in retrieved sources, with verbatim excerpts and canonical ids.
- [x] Incremental indexing proven (one-scene edit re-embeds one scene); deletion purges vectors immediately; cross-user isolation proven at query and RLS level.
- [x] Paused/frozen/locked-out/revoked rejection matrix green; fair-use limits enforced without exposing meters.
- [x] Fabricated quotes stripped, rejected fingerprints honoured, WriterProfile brief honoured, canon never mutated, no manuscript prose generated.
- [x] Rust, pytest, Playwright and CI green, offline (CI-identical local runs; GitHub CI runs when `main` is pushed after review). Docs and `.env.example` updated. Decisions resolved and recorded here.

---

## 10. Decisions (resolved 2026-12-01)

All recommendations were approved. Explicit resolutions:

| # | Resolution |
|---|---|
| D3-1 | **Approved.** Hosted open-weight providers with contractual zero data retention and no training: **Fireworks AI**, **Together AI**, and **OpenRouter restricted to ZDR-only endpoints** (the gateway sends OpenRouter's `provider` routing preferences `data_collection: "deny"` and `zdr: true` on every request). Swappable to a self-hosted vLLM server by changing `CBG_LLM_BASE_URL` only. |
| D3-2 | Approved: aliases `cbg-standard`, `cbg-fast`, `cbg-review`, mapped in config. |
| D3-3 | **Approved.** `Qwen3-Embedding-0.6B` self-hosted on the VPS (TEI, CPU), so manuscripts never leave our infrastructure for indexing; deterministic offline fake in tests. **Amended 2026-12-08:** on the 4 vCPU / 8 GB production server the CPU embedder needed 3.5 GiB of RAM at idle and about 17 s per 2,400-character chunk (554 s for one 32-chunk indexing batch; a 300,000-word series would take 10–19 hours), and a writer's search waited behind indexing. Production now uses **Fireworks serverless `accounts/fireworks/models/qwen3-embedding-8b`** with `dimensions: 1024` (model id `qwen3-embed-8b@1024`; same `halfvec(1024)` schema; vectors L2-normalised by the client), under the account's zero data retention (`CBG_EMBED_ZDR_ATTESTED`, required by the prod guard for any https embedder). The self-hosted TEI remains available through the `local-embedder` Compose profile. The IP Charter and the processors page name Fireworks for search embeddings. |
| D3-4 | **Approved.** Compose grows from 3 to 5 services: `postgres`, `api`, `nginx`, `worker`, `embedder`. Phase 04 background audits reuse `worker`. |
| D3-5 | Approved: exact per-user nearest-neighbour search; HNSW + iterative scan is the documented scale path. |
| D3-6 | **Approved.** The OpenAI-compatible tier accepts only Branch's own structured-output contract schemas. |
| D3-7 | Approved: client-sent writer brief; vault profile only if `include_in_files && send_brief`. |
| D3-8 | Approved: §2.5 fair-use defaults; over-limit → `429 fair_use_limited`, no writer-facing meters. |
| D3-9 | Approved: vectors kept while the account exists; purged with the project. |
| D3-10 | Approved: no full-text search for now. |
| D3-11 | Approved: Branch's rejection-fingerprint and verbatim-quote rules ported to Rust, validated by vectors generated from Branch's TypeScript. |
| D3-12 | **Approved.** Model Findings may be `check` or `gap`; `contradiction` is always rejected. |
| D3-13 | Approved: one-time disclosure naming the processor (Branch `disclosures`). |
| D3-14 | Approved: all cloud-synced projects auto-indexed, per-project "Include in AI" toggle. |
| D3-15 | Approved: staff see counts, tokens, drops and index status only. |

---

## 11. Milestones (after approval)

1. **M1** Branch-generated vectors + Rust `rag` / `branch_ai` + bindings (Python, WASM).
2. **M2** Migration `0003` (pgvector tables, RLS, jobs, usage) + migration/RLS tests.
3. **M3** Upstream layer (LLM + embedder), fakes, cassettes, socket guard, fair-use limiter.
4. **M4** Worker + incremental indexer + deletion hooks in Phase 02 sync.
5. **M5** Retriever (KNN, MMR, anchors, excerpt materialisation).
6. **M6** Specialists, prompt builder (persona + brief + memory), output guard; `/assist`, `/consult`, `/retrieve`.
7. **M7** OpenAI-compatible tier (contract-bound, streaming).
8. **M8** Admin/gateway UI additions, Compose `worker`/`embedder`, docs, CI, exit-criteria walkthrough.

---

## 12. Implementation notes (recorded at close-out)

Where the build resolved an ambiguity or refined the text above. None changes a Phase 01 or Phase 02 contract. The v1 AI contract is as built.

| # | Topic | What was built, and why |
|---|---|---|
| N1 | Branch contract | `server/app/ai/branch_contract.json` (persona, `WIRE_SCHEMA`, `FINDINGS_SCHEMA`, `LIMITS`, allowlists, table maps) and `test-vectors/branch-ai.json` (22 normalize, 16 hash, 59 fingerprint, 12 quote cases) are generated by Branch's own TypeScript at `c0c8aaf` in a throwaway clone; the Branch repo was not modified. The persona and both schemas are pinned by SHA-256 of their RFC 8785 form in `app/ai/contract.py`; a drifted contract refuses to load. |
| N2 | Exact ports | `normalize` uses the Unicode General Category tables (`\p{L}`/`\p{N}` exactly, e.g. `İ` → `i stanbul`, combining marks → space); `contains_verbatim` uses JavaScript `trim()` whitespace (incl. U+FEFF, not U+0085) and UTF-16 length; the hash runs over UTF-16 code units. Native, PyO3 and WASM all pass the same vectors. |
| N3 | Chunker | Paragraphs are trimmed runs of non-blank lines (CRLF-aware). Overlap repeats the previous chunk's last paragraph only when the next paragraph still fits; a chunk that starts on an overlap paragraph always takes the next one, so no chunk is ever a subset of another. Over-long paragraphs split at sentence ends (also after a closing quote that follows `.!?…`), then at whitespace; only a whitespace-free run is hard-cut, never inside a surrogate pair. 11 shared chunk vectors plus a property test. |
| N4 | Content keys | Scenes use the Phase 02 blob hash. Record cards use SHA-256 of the rendered card rather than the record fingerprint, so edits to non-card fields (timestamps, ids) never re-embed, while any change a card shows does. |
| N5 | RLS | The policy is `user_id = NULLIF(current_setting('cbg.user_id', true), '')::uuid` with `WITH CHECK`: after a transaction-local setting ends PostgreSQL returns `''`, not NULL. FK cascades (hard purge) run as the owner and are unaffected by RLS, as intended. |
| N6 | halfvec | Written and queried as `CAST(CAST(:v AS text) AS halfvec)` so asyncpg binds text; the Alembic type hook compares `halfvec` columns by kind only (`alembic check` stays clean). |
| N7 | Jobs | Enqueue marks an older queued job `superseded` and inserts the new one (history kept). A job whose project is deleted or excluded mid-run aborts at its next per-source write (which locks the project row) and is marked `superseded`. Retries back off 30 s · 2^(n−1); `failed` after 5 attempts. A stale `running` lease (10 min) is reclaimable. |
| N8 | Retrieval | MMR keeps only candidates scoring ≥ 0.05 and ≥ 30 % of the best score, so an unrelated item can never take a slot from a relevant near-duplicate (the cross-book setup/payoff case). A stale chunk is dropped, its source forgotten and a reindex queued, so the next index run re-embeds it. |
| N9 | Gate & fair use | Order: 401 → 503 kill switch (global or per app) → Phase 01 entitlement 403. `index-status` and the models list follow the read-only rule (paused allowed) and do not draw from the bucket; `retrieve` draws from the bucket but takes no generation lease and does not count towards the daily generation ceiling. |
| N10 | New error | `409 ai_excluded` when a request names a project with "Include in AI" off (additive to the v1 contract). |
| N11 | Quotes in proposals | Branch's `WIRE_SCHEMA` v1 has no proposal anchor/excerpt field (closed objects), so §5.3's "strip a failed proposal anchor" has nothing to act on; proposals are grounded through the response `sources`, which are server-materialised and hash-verified. Finding quotes get Branch's full verbatim rule, plus UTF-16 `char_start`/`char_end` for Jump to Source. |
| N12 | Scene summaries | Branch's `FIELD_ALLOWLIST` allows only `time_shift` on `manuscript_scene`, so the Story Architect proposes `plot_nodes.actual_summary`; anything else aimed at a scene is dropped (and counted as `prose` when it targets text). |
| N13 | Rejection memory | Memory holds one-way fingerprints, so the prompt cannot list rejected suggestions by text; enforcement is the post-generation filter (synced memory ∪ `recent_rejections`). Dismissed Findings are dropped by fingerprint (Branch's `suppressed`); intentional marks only while their evidence hash is unchanged (Branch re-raises changed ones). |
| N14 | Writer brief | An explicit `send_brief: false` in the request means no brief at all; otherwise the client `writer_brief` wins, and the synced profile is used only when it says `include_in_files && send_brief`. |
| N15 | OpenAI tier | Without a project, the guard is structural (schema, limits, certainty, prose targets, quote length); scope, verbatim and memory checks remain with Branch's `OutputValidator`. No `usage` block is returned (no meters). |
| N16 | Fakes | `FakeEmbedder` uses unsigned, sublinear-tf feature hashing of word unigrams and bigrams (cosine never negative). Cassettes match by specialist, lens, schema, prompt hash or prompt substrings; with no match they return an empty contract result. |
| N17 | E2E | The E2E API runs with cassettes and fake embeddings; jobs run via `POST /__test__/ai/run-index` because the frozen test clock lives in the API process. |
| N18 | Infra | Compose has 5 services (`worker` reuses the API image; `embedder` is TEI `cpu-1.8` with an internal-only port and a model volume). Nginx `/api/v1/ai/` allows 1 MiB bodies and 200 s reads with buffering off; the proxy headers are inlined there because the shared snippet already sets a 30 s timeout. |
| N19 | Logs & deps | The JSON log formatter now emits structured `cbg` fields (ids, counts, alias, latency, drops), never prompts, completions, queries or excerpts. `httpx` moved from dev-only to a runtime dependency. |
| N20 | Prod guard | With AI enabled, prod refuses cassette/fake providers, needs an API key and https for hosted providers, and validates `CBG_LLM_MODELS`. The default alias map names a vLLM-served open-weight model as a placeholder; set `CBG_LLM_MODELS` per provider. |
| N21 | Staff | The AI tab (all roles that can read users) shows daily totals across features (requests, tokens, guard drops, upstream errors) and per-project index state, chunk counts and lag. Projects are numbered, not named. |
| N22 | CI follow-up (`15dfd06`) | The first CI run of `phase-03-complete` (`802f504`) failed: the test socket guard allowed only the local test-database port (55433), while CI connects through `DATABASE_URL` on 5432. The guard now allows exactly the ports of the configured database URLs. Test-only change; reproduced and verified with CI's configuration. The published tag stays at `802f504` by decision; `main` carries the fix. |
