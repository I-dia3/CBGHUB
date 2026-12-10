# CBG Hub (`cbg-hub`)

CreateBeGreat (CBG) platform: accounts, device-locked offline licensing, Creator Stamps, and the staff admin control plane cloud sync and provenance, and the server-side AI gateway with full-series semantic search. The Branch app lives in its own repository and talks to this one only through versioned contracts.

- [PHASE-OVERVIEW.md](PHASE-OVERVIEW.md) — roadmap and cross-phase invariants
- [phase-01-platform-core-licensing-and-admin.md](phase-01-platform-core-licensing-and-admin.md) — Phase 01 spec (complete)
- [phase-02-hybrid-sync-and-provenance.md](phase-02-hybrid-sync-and-provenance.md) — Phase 02 spec (complete)
- [phase-03-ai-gateway-and-series-rag.md](phase-03-ai-gateway-and-series-rag.md) — Phase 03 spec (complete)
- [phase-04-background-audits-voice-and-visuals.md](phase-04-background-audits-voice-and-visuals.md) — Phase 04 spec (complete)
- [phase-05-cbg-hub-billing-and-launch.md](phase-05-cbg-hub-billing-and-launch.md) — Phase 05 spec (complete)
- [infra/RUNBOOK.md](infra/RUNBOOK.md) — production deployment, backups and launch

## Layout

| Path | What |
| --- | --- |
| `crates/branch_core/` | Rust: `branch_core_lib` (leases, Creator Stamps and key certificates, strict `.branch` ZIP reader, RFC 8785 JCS, provenance sign/verify, work-for-hire strip, sync trees, UTF-16 scene chunker, ported Branch AI fingerprint/quote rules), `branch_core_py` (PyO3 → Python `branch_core`), `branch_core_wasm` (Branch web), shared `test-vectors/` incl. real Branch fixtures |
| `server/` | FastAPI API, SQLAlchemy 2 async models, Alembic migrations, ops CLI, pytest suite. `server/openapi.json` is the committed API contract. |
| `web/auth/` | CBG Auth Gateway + Creators' Hub SPA (`<domain>/auth/*` sign-in flows, `<domain>/hub/*` dashboard) |
| `web/site/` | Public landing page and legal pages (static HTML/CSS, no JavaScript) at `<domain>/` and `/legal/*` |
| `web/admin/` | Staff Admin Dashboard SPA (served at `admin.<domain>`) |
| `web/shared/api/schema.d.ts` | TypeScript types generated from `server/openapi.json` (committed; CI fails on drift) |
| `infra/` | Compose stacks, Dockerfiles, Postgres bootstrap, nginx templates for Compose, and production host-Nginx vhosts (`infra/nginx/host/`) |

## Quick start (Windows or Linux)

Requirements: **Docker** (Docker Desktop on Windows), **Node 22**, and [**`just`**](https://github.com/casey/just) (`winget install Casey.Just` on Windows; `brew install just` or your package manager elsewhere).

You do **not** need Rust, Python or Visual Studio Build Tools on the host: `cargo` and `pytest` run in a pinned Linux toolbox container (the same toolchain as CI and the production image), so Windows behaves exactly like Linux.

```sh
cp .env.example .env     # optional for dev; required for prod
just setup               # web deps, Playwright Chromium, toolbox image
just up                  # postgres + api + nginx + worker + embedder + tts, all bound to 127.0.0.1
```

| URL | What |
| --- | --- |
| <http://cbg.localhost:8080/auth/> | Auth Gateway |
| <http://admin.cbg.localhost:8080/> | Staff Admin Dashboard |
| <http://api.cbg.localhost:8080/docs> | API docs (dev only) |

`*.localhost` resolves to 127.0.0.1 inside Chromium-based browsers with no hosts-file edits (verified by the E2E cookie spike). Other browsers may need `127.0.0.1 cbg.localhost api.cbg.localhost admin.cbg.localhost` in the hosts file.

Create the first staff account. It prints the TOTP provisioning URI once; scan it into an authenticator app:

```sh
just cli create-super-admin --email you@createbegreat.com --name "Your Name"
just cli create-staff --email sue@createbegreat.com --name Sue --role support --reason "New support hire"
just cli verify-audit-chain
```

In dev, emails (verification, password reset) are printed to the API log: `just logs api`.

## Tests

```sh
just test          # everything below, in CI order
just test-rust     # cargo fmt --check, clippy -D warnings, cargo test (shared vectors + fuzz)
just test-server   # pytest against real PostgreSQL 16 + pgvector, offline, frozen clock
just web-check     # TypeScript typecheck + generated-API-type drift check
just e2e           # Playwright (auth + admin) against the Compose test stack on :8088
just test-down     # discard the test stack
```

All suites are deterministic and offline: injected frozen clock, fixed-seed keys from `crates/branch_core/test-vectors`, a throwaway Postgres container, and Playwright blocks every request outside the test stack.

- After an intended API change: `just openapi` regenerates `server/openapi.json` and the TS types; review the diff.
- After an intended change to the crypto wire formats: `just vectors`, and review the diff very carefully — installed desktop apps depend on these exact bytes.

Running natively instead of in the toolbox (Linux/macOS, or Windows with MSVC Build Tools): create a venv, `pip install -r server/requirements-dev.lock`, `maturin develop -m crates/branch_core/branch_core_py/Cargo.toml`, start the test DB with `docker compose -f infra/docker-compose.test.yml up -d postgres`, then `cd server && pytest`. Native Rust on Windows needs the MSVC linker; the toolbox avoids that requirement.

## Production (D12)

The VPS's existing host Nginx terminates TLS (Certbot) and keeps serving `branch.createbegreat.com`. CBG Hub adds three vhosts next to it — `createbegreat.com` (`/auth/*`), `api.createbegreat.com`, `admin.createbegreat.com` — from [infra/nginx/host/](infra/nginx/host/README.md). Containers:

```sh
python -m app.cli gen-secrets          # or via the api image; put the values in .env with CBG_ENV=prod
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml up -d postgres api worker embedder tts
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml run --rm api alembic upgrade head
```

The API refuses to start in `prod` if any secret is missing, duplicated, malformed or a dev default, or if origins aren't https, cookies aren't Secure, SMTP isn't configured, or staff TOTP is off. `/docs`, `/openapi.json` and the test hooks are not served in prod.

## Contracts with the Branch repo

- Lease tokens `CBGL1.<payload>.<sig>`, verified with `branch_core_lib::verify_device_license_lease` (signature → device → app → paused → expired). Public keys: `GET https://api.createbegreat.com/.well-known/cbg-license-keys.json`.
- Desktop device-link: open `https://createbegreat.com/auth/device-link?app=branch&code_challenge=…&state=…&device_id_hash=…&device_name=…&platform=…&redirect_uri=branch://auth-callback`, receive `branch://auth-callback?code=…&state=…`, then `POST /api/v1/device/activate`. Silent refresh: `POST /api/v1/device/refresh` (rotating `device_token`). Denials carry a signed `notice` lease.
- Web: cookies on `.createbegreat.com`, `GET /api/v1/me` for profile + effective entitlement.

## Phase 02: sync vault and `.branch` provenance

- **Sync API** (`/api/v1/sync/*`): desktop uses the 15-minute `access_token` returned by `/api/v1/device/activate|refresh` as `Authorization: Bearer`; Branch web uses its cookie session. Push = `POST /blobs/missing` → `PUT /blobs/{sha256}` for the missing ones → `POST /projects/{id}/revisions` with `base_revision`. A stale base gets `409 stale_base` (disjoint changes) or `409 conflict` (overlapping keys listed); nothing is written. Projects are keyed by Branch `story_id` / `universe_id`; quota counts stories (a universe counts its stories).
- **Provenance:** `POST /api/v1/provenance/sign` (client-computed content root) or `POST /api/v1/sync/projects/{id}/revisions/{n}/sign` (server root) returns the `cbg-provenance/manifest.json` + `signature.json` bytes; `attachProvenance` / `attach_provenance` writes them into the `.branch`. Verify offline with `verifyBranchFile` against `GET /.well-known/cbg-stamp-authority-keys.json`; check `GET /api/v1/provenance/{sha256(manifest)}` online for the CBG signature registry and key status. `stripForWorkForHire` produces the unsigned export.
- **Branch web:** `just wasm` builds `crates/branch_core/branch_core_wasm/pkg` (ES module) — the same Rust code, no JavaScript reimplementation.
- **Ops:** `just cli gc-vault --dry-run` / `just cli gc-vault` (retention: 90 days, always the last 50 revisions; deleted projects purged after 30 days) and `just cli rewrap-keys` after setting a new `CBG_KEK`/`CBG_KEK_ID` with the old one in `CBG_KEK_RETIRED`.
- **Storage:** encrypted objects live in the `blobs` Compose volume (`CBG_BLOB_DIR`); set `CBG_BLOB_STORE=s3` plus the `CBG_S3_*` variables (and `pip install boto3` in the image) for an S3-compatible store.

## Phase 03: AI gateway and full-series RAG

- **Services:** `worker` (same image, `python -m app.worker`) indexes synced projects incrementally from `index_jobs` (`FOR UPDATE SKIP LOCKED`, safe to scale); embeddings come from Fireworks serverless `qwen3-embedding-8b` at 1024 dimensions under zero data retention in production (D3-3 as amended 2026-12-08), or from the optional self-hosted `embedder` (Qwen3-Embedding-0.6B, TEI, CPU, internal network only; the dev stack and the prod `local-embedder` profile).
- **Chat upstream:** any OpenAI-compatible server via `CBG_LLM_PROVIDER` / `CBG_LLM_BASE_URL` / `CBG_LLM_API_KEY` / `CBG_LLM_MODELS` (Fireworks, Together, OpenRouter with ZDR-only routing, or a self-hosted vLLM). Moving providers is a config change; clients only ever see `cbg-standard`, `cbg-fast`, `cbg-review`.
- **Branch-native tier:** `POST /api/v1/ai/assist` (Phase 10 features), `POST /api/v1/ai/consult` (Phase 11 model review), `POST /api/v1/ai/retrieve` (semantic search), `GET /api/v1/ai/index-status?project_id=`. Responses carry `sources` (verbatim excerpts with UTF-16 offsets, or record ids) and `dropped` counts.
- **OpenAI-compatible tier:** `https://api.createbegreat.com/api/v1/ai/openai/v1` with the device sync token as the API key. Only Branch's contract schemas (`WIRE_SCHEMA`, `FINDINGS_SCHEMA`) are accepted as `response_format`; streaming is buffered until the guard has run; `x-cbg-dropped` reports what was removed.
- **Privacy:** only vectors, offsets and hashes are stored (`rag_chunks` has row-level security keyed on `cbg.user_id`); excerpts are re-read from the encrypted vault per request and verified by SHA-256. Prompts, completions, queries and prose are never stored or logged. Writers can turn off "Include in AI" per project on the account page, which deletes that project's index immediately.
- **Errors (v1 AI contract):** `429 fair_use_limited` (`retry_after` only), `503 ai_unavailable`, `400 unsupported_request`, `409 ai_excluded`, plus the Phase 01 denial codes.
- **Branch contract:** `server/app/ai/branch_contract.json` and `crates/branch_core/test-vectors/branch-ai.json` are generated from Branch's own TypeScript by `crates/branch_core/test-vectors/fixtures/generate/branch-ai-vectors.test.ts` (run in a throwaway Branch clone). The persona and schemas are hash-pinned in `server/app/ai/contract.py`; drift fails start-up and tests.
- **Tests:** offline. Recorded upstream responses live in `server/tests/cassettes/`, embeddings come from a deterministic fake, and a socket guard fails any test that opens a connection other than to the test Postgres. The E2E stack runs index jobs via `POST /__test__/ai/run-index`.

## Phase 04: background reviews, read-aloud and images

- **Background reviews:** writers opt in per project ("Background reviews" on the account page, or `PATCH /api/v1/sync/projects/{id}` with `ai_background`). When a scene becomes `completed`, a completed scene changes, or at least `CBG_AUDIT_MIN_WORDS_CHANGED` (100) words of a drafting scene change, the `worker` reviews continuity and plot summaries while the writer is away (15 min debounce, at most once per project every 6 h). Branch pulls results with `GET /api/v1/ai/results?project_id=` (re-validated against the current prose on every pull) and reports decisions with `POST /api/v1/ai/results/ack`. Manual reviews: `POST /api/v1/ai/audits`. Results are sealed with the user's vault key; the server never writes into the project.
- **Read-aloud:** the `tts` service runs Kokoro-82M (Apache-2.0) on the VPS. `POST /api/v1/audio/speech` is OpenAI-compatible (`cbg-voice`, curated voices from `GET /api/v1/audio/voices`, auditions at `/api/v1/audio/voices/{id}/preview`). `POST /api/v1/audio/script` splits a scene into narrator and character segments (UTF-16 offsets) using the shared Rust `dialogue` rules and the Branch voice cast. Audio is cached per user per sentence, sealed, so unchanged sentences are never re-rendered.
- **Images (retired, 9 Dec 2026):** image generation is not part of Branch; it moves to a future CBG Hub Image Studio app. `CBG_IMAGES_ENABLED=false` in production, so these routes answer `503 ai_unavailable` until they are removed. Was: `POST /api/v1/images/generations` (OpenAI-compatible, `cbg-image` / `cbg-image-fast`, one PNG as `b64_json`) and `POST /api/v1/images/entity` (prompt crafted from the canon with Branch's `promptCraft` rules). Images go to Fireworks or Together FLUX with zero data retention; nothing is stored. Off by default: set `CBG_IMAGES_ENABLED=true`, the provider settings and `CBG_IMAGE_ZDR_ATTESTED=true` once the provider-side ZDR setting is confirmed.
- **Image descriptions (Branch Gallery, 9 Dec 2026):** `POST /api/v1/ai/describe-image` takes `{image_b64, kind?}` (a PNG, JPEG or WebP of at most 4 MB; `CBG_DESCRIBE_MAX_BYTES`). The image is verified, scaled to at most 1568 px and re-encoded as a PNG with no metadata, then sent once to `cbg-fast` in the OpenAI vision format (Fireworks). It answers `{description, model, request_id}` with `Cache-Control: no-store`. Nothing is stored or logged; Pillow's DEBUG logger is held at WARNING so image metadata cannot reach a log. Same gates as the AI gateway (kill switch, entitlement), metered as the generation feature `describe-image`. The host nginx gives this one route a 6 MB body limit. Branch keeps a description only when the writer accepts it, as the image's `visual_description`; the indexer then adds `Appearance (from image): …` to the card of the record whose primary image it is.
- **One provider entry in Branch:** `/api/v1/ai/openai/v1` also serves `audio/speech` and `images/generations`, so text, images and speech share one `openai-compatible` provider with the device token.
- **Sizing:** 6 Compose services. Recommended 8 vCPU / 16 GB (`tts` limited to 4 CPUs, `embedder` to 2); on 4 vCPU set `CBG_TTS_CONCURRENCY=1`. Benchmark read-aloud on the server before launch (spec §7.1).
- **Tests:** fully offline: deterministic fake speech and images, recorded upstream cassettes, Branch-generated `promptCraft` vectors and shared `dialogue` vectors.

## Phase 05: Creators' Hub, billing and launch

- **Public site:** `createbegreat.com/` (landing page) and `/legal/{terms,privacy,ip-charter,processors}` are static HTML and CSS from `web/site` — no JavaScript, no third-party requests, strict CSP. Plans on the page come from `web/site/plans.json`, kept equal to the API's `CBG_BILLING_PLANS` limits by a test. The legal pages are drafts: legal review is a launch gate.
- **Creators' Hub:** `createbegreat.com/hub` (the gateway app grows into it; `/auth/*` keeps the sign-in flows and `/auth/account` redirects). Sections: Apps (from `app_registry.availability`: `live`, `coming_soon`, `hidden`), Account, Cloud & AI, Devices (password-confirmed Unlink, 2 per 30 days per app) and Billing.
- **Billing (Stripe):** `POST /api/v1/billing/checkout` and `/portal` return Stripe-hosted URLs; `POST /api/v1/billing/webhooks/stripe` accepts signed events once, in order, and writes only the Phase 01 facts (`subscription_status`, `past_due_since`, plan limits) — `evaluate()` still decides access everywhere. `comped` accounts, staff limit overrides and staff account statuses are never changed by billing; downgrades never delete or lock data. `python -m app.cli billing-reconcile` runs nightly. Setup: [infra/RUNBOOK.md §7](infra/RUNBOOK.md).
- **Operations:** `python -m app.cli check-config` (settings and reachability of every dependency, no secrets printed), `python -m app.cli smoke` (deployment smoke test incl. the Phase 04 two-reader speech benchmark and the first live image call), `infra/ops/backup.sh` + `infra/ops/restore-drill.sh` (restic, run by pytest in CI), systemd timers in `infra/ops/systemd/`, the production [runbook](infra/RUNBOOK.md) and the [smoke checklist](infra/ops/smoke-checklist.md).
- **Tests:** offline — signed test Stripe webhooks, a stubbed Stripe API (`httpx.MockTransport`) and a fake provider whose Checkout/Portal pages post signed webhooks through the real handler.
