# Phase 01 — Platform Core, Licensing & Staff Admin

**Status:** Complete ✅ 2026-12-01 — all exit criteria met (§7.6); implementation notes in §10
**Date:** 2026-12-01
**Scope in one line:** Minimal CBG Auth Gateway, device-locked offline licensing, Creator Stamps, and the protected Staff Admin Dashboard, on a Python + Rust + PostgreSQL monorepo.

---

## 0. Goals, non-goals, principles

### Goals

1. A monorepo that builds, tests, and deploys the whole stack with Docker Compose (`postgres`, `api`, `nginx`).
2. A PostgreSQL 16 schema (with `pgvector` enabled) for apps, users, Creator Stamps, licensed devices, staff, and an immutable audit log.
3. A Rust crate `branch_core` that provides Ed25519 key generation, signed offline license leases, and `.branch` provenance primitives — usable from Python (PyO3) now and from the Tauri v2 desktop app in Phase 02.
4. A minimal **CBG Auth Gateway** (web sign-up / sign-in, desktop device-link) and the license lease lifecycle (activate → silent refresh → deny).
5. A protected **Staff Admin Dashboard** to inspect users and devices, freeze / pause / lock out / reactivate accounts, revoke devices, edit entitlements, and read the audit log.
6. Deterministic, offline smoke tests across Rust, Python, and Playwright.

### Non-goals (explicitly deferred)

| Deferred | To |
|---|---|
| Cloud sync API, quota *enforcement* (the column exists, nothing consumes it) | Phase 02 |
| Using Creator Stamps to sign `.branch` files end to end (only the primitives ship now) | Phase 02 |
| AI gateway, RAG, TTS, background jobs | Phase 03–04 |
| Billing provider integration / webhooks (staff set `subscription_status` by hand in Phase 01) | Phase 05 |
| Marketing site, multi-app hub UI, shells for future apps | Phase 05 |
| The Tauri desktop app and any change to the Branch repo (this phase defines the **contract** only, §4.5) | Branch repo / Phase 02 |
| Staff impersonation of users (never planned) | — |

### Principles

1. **The server is the authority; the client is a deterrent.** An offline license check can be patched out of any desktop binary. The design goal is to stop casual copying/sharing and to give staff a reliable kill switch — not to defeat a determined reverse-engineer (§6.1).
2. **Pure core, thin shell.** Crypto and lease logic live in `branch_core_lib` as pure functions of their inputs (no clock reads, no I/O, no randomness except key generation). Python supplies time, storage, and policy.
3. **Deny by default, isolate by realm.** Customer and staff identities share no tables, tokens, cookies, secrets, or code paths for authentication.
4. **No staff mutation without an audit row**, written in the same DB transaction as the change.
5. **Deterministic tests.** Injected clock, fixed-seed test keys, real PostgreSQL in a local container, no external network.

---

## 1. Repository & deployment layout

```
cbg-hub/
├─ PHASE-OVERVIEW.md
├─ phase-01-platform-core-licensing-and-admin.md
├─ README.md
├─ justfile                      # cross-platform task runner (works on Windows): just test, just up, ...
├─ .env.example                  # documented; real .env is git-ignored
├─ .github/workflows/ci.yml      # cargo test, pytest, playwright, openapi-drift check
│
├─ server/                       # Python 3.12+ API
│  ├─ pyproject.toml             # FastAPI, SQLAlchemy 2 async, asyncpg, Alembic, Pydantic v2,
│  │                             #   argon2-cffi, pyotp, cryptography, branch_core (local wheel)
│  ├─ alembic.ini
│  ├─ migrations/                # Alembic; 0001 = extensions + schema + triggers + roles + seed
│  ├─ app/
│  │  ├─ main.py                 # app factory, routers, middleware
│  │  ├─ config.py               # Pydantic Settings (all secrets from env)
│  │  ├─ clock.py                # Clock interface (system clock / frozen test clock)
│  │  ├─ db/                     # engine, session, models
│  │  ├─ security/               # argon2, cookies, csrf, jwt (customer), staff sessions, key wrapping (KEK)
│  │  ├─ domain/                 # PURE python: entitlement.py, status transitions, seat rules
│  │  ├─ services/               # auth, stamps, devices/leases, admin actions, audit
│  │  ├─ api/
│  │  │  ├─ v1/                  # customer API: auth, me, device, well-known keys
│  │  │  └─ admin/               # staff API (/admin/v1/*)
│  │  └─ cli.py                  # create-super-admin, verify-audit-chain, rotate-... (ops only)
│  └─ tests/                     # pytest (unit, db, api, e2e-flow)
│
├─ crates/
│  └─ branch_core/               # Cargo workspace
│     ├─ Cargo.toml              # [workspace] members = ["branch_core_lib", "branch_core_py"]
│     ├─ rust-toolchain.toml     # pinned toolchain; Cargo.lock committed
│     ├─ branch_core_lib/        # pure Rust: ed25519-dalek, sha2, base64, serde — no PyO3, no I/O
│     ├─ branch_core_py/         # PyO3 bindings, built with maturin → Python module `branch_core`
│     └─ test-vectors/           # JSON vectors shared by cargo test, pytest, and (later) Branch/Tauri
│
├─ web/
│  ├─ auth/                      # React+TS+Vite: sign up, sign in, desktop device-link  (base path /auth/)
│  │  └─ e2e/                    # Playwright
│  └─ admin/                     # React+TS+Vite: staff dashboard
│     └─ e2e/                    # Playwright
│
└─ infra/
   ├─ docker-compose.yml         # postgres, api, nginx
   ├─ docker-compose.test.yml    # postgres (+ optionally api/nginx) for tests; tmpfs data
   ├─ postgres/                  # init: roles, extensions (image: pgvector/pgvector:pg16)
   ├─ nginx/                     # templates: api.*, admin.*, root host (/auth/*); security headers, rate-limit zones
   └─ Dockerfile.*               # api (multi-stage: maturin wheel → slim runtime), nginx (multi-stage: builds web/* static)
```

Notes:

- `web/*` talk to the API through types generated from FastAPI's OpenAPI schema (`openapi-typescript`); generated files are committed and CI fails on drift.
- The Docker `api` image builds the `branch_core` wheel in a Rust build stage and installs it into a slim Python 3.12 runtime. Developers use `maturin develop` locally.
- `nginx` serves the built SPAs as static files, so Compose stays at the three services requested.

### 1.1 Hosts and routing

| Host / path | Routed to | Notes |
|---|---|---|
| `api.createbegreat.com` | `api` (FastAPI) | `/api/v1/*`, `/.well-known/*`, `/healthz`. **`/admin/v1/*` is denied here.** |
| `admin.createbegreat.com` | static `web/admin` + `api` for `/admin/v1/*` only | Optional IP allow-list; stricter CSP; `X-Robots-Tag: noindex`. **`/api/v1/*` is not routed here.** |
| `createbegreat.com/auth/*` | static `web/auth` (SPA, `base: '/auth/'`) | The SPA calls `api.createbegreat.com` cross-origin (same *site*) with credentials. |
| `createbegreat.com/*` (other) | 404 for now | Marketing/hub is Phase 05. |

CORS on the API: exact-origin allow-list (`https://createbegreat.com`, `https://branch.createbegreat.com`), `Allow-Credentials: true`, never `*`.

Dev/test hostnames use a configurable base domain (`CBG_BASE_DOMAIN`, e.g. `cbg.localhost`) so cookie-domain behaviour can be exercised locally. *(Spike item: confirm Chromium cookie-domain behaviour on `*.cbg.localhost` offline; fall back to a hosts-file entry if not.)*

### 1.2 Configuration & secrets (env only; never committed)

| Variable | Purpose |
|---|---|
| `DATABASE_URL`, `MIGRATION_DATABASE_URL` | App role (DML only) vs. migration/owner role (DDL) |
| `CBG_LICENSE_SIGNING_KEY` + `CBG_LICENSE_KEY_ID` | Ed25519 seed that signs leases; kid embedded in every lease |
| `CBG_KEK` (+ `CBG_KEK_ID`) | Master key-encryption-key wrapping Creator Stamp private keys (§2.3). KMS-pluggable. |
| `CBG_JWT_SECRET_CUSTOMER` | Customer access JWTs. **Distinct** from any staff secret. |
| `CBG_STAFF_TOTP_KEY` | Encrypts staff TOTP secrets at rest |
| `CBG_COOKIE_DOMAIN`, `CBG_ALLOWED_ORIGINS`, `CBG_BASE_DOMAIN` | Cookie/CORS/host config |
| `CBG_LEASE_TTL_DAYS_DEFAULT`, `CBG_PAST_DUE_GRACE_DAYS`, `CBG_TRIAL_DAYS` | Policy defaults (14 / 7 / 14) |
| `CBG_ENV` | `dev | test | prod`. Test-only hooks (§7.5) are mounted only when `test`. |

The server **refuses to start in `prod`** if any secret is missing, equal to another secret, or a known dev default.

---

## 2. PostgreSQL core schema

### 2.1 Conventions

- PostgreSQL 16, image `pgvector/pgvector:pg16`. Migration `0001` runs `CREATE EXTENSION IF NOT EXISTS vector, citext, pgcrypto`. **No table uses `vector` yet**; it is enabled now so Phase 03 needs no infrastructure change.
- Primary keys are `uuid` (`gen_random_uuid()`), except `app_registry` (slug) and `admin_audit_logs` (identity bigint, needed for chain ordering).
- All timestamps are `timestamptz`, UTC. Business logic takes time from the injected `Clock`, **not** from `now()` defaults, so tests are deterministic. (`created_at` defaults to `now()` are allowed for convenience only.)
- Enumerations are `text` + `CHECK` constraints (cheap to evolve in Alembic).
- Emails are `citext`; stored lower-cased semantics, unique.
- Two DB roles: `cbg_owner` (migrations/DDL) and `cbg_app` (what the API connects as; see §2.7). Tests connect as `cbg_app` so privilege-based guarantees are actually tested.

### 2.2 `app_registry`

| Column | Type | Notes |
|---|---|---|
| `app_id` | `text` PK | Stable slug (`branch`). Appears inside signed tokens. |
| `display_name` | `text` not null | |
| `status` | `text` CHECK `active \| disabled` | Disabled apps cannot activate/refresh devices. |
| `allowed_redirect_uris` | `text[]` not null | Exact-match allow-list for desktop deep links (`branch://auth-callback`) and web return URLs. |
| `lease_ttl_days` | `int` CHECK 14–30 default 14 | Offline grace window for this app. |
| `created_at` | `timestamptz` | |

Seed: `('branch', 'Branch', 'active', '{branch://auth-callback}', 14)`.

### 2.3 `users`

| Column | Type | Notes |
|---|---|---|
| `id` | `uuid` PK | |
| `email` | `citext` unique not null | |
| `email_verified_at` | `timestamptz` null | See open decision D3. |
| `password_hash` | `text` null | Argon2id PHC string; null for OAuth-only accounts. |
| `display_name` | `text` not null | |
| `account_status` | `text` CHECK `active \| paused \| frozen \| locked_out`, default `active` | Staff-controlled (§5.3). |
| `subscription_status` | `text` CHECK `trial \| active \| past_due \| canceled \| comped`, default `trial` | Staff-controlled in Phase 01; billing webhooks in Phase 05. |
| `trial_ends_at` | `timestamptz` null | Set at registration = now + `CBG_TRIAL_DAYS`. |
| `past_due_since` | `timestamptz` null | Starts the grace clock. |
| `story_cloud_quota` | `int` not null default 3 | Max cloud-synced stories (unit: see D6). Not enforced until Phase 02. |
| `device_seat_limit` | `int` not null default 2 CHECK ≥ 0 | Max simultaneously **active** devices **per app** (see D7). |
| `session_epoch` | `int` not null default 0 | Bumped to invalidate every customer session instantly. |
| `version` | `int` not null default 1 | Optimistic concurrency for staff edits. |
| `failed_login_count`, `login_throttle_until` | `int`, `timestamptz` | Brute-force throttle. *Unrelated to `account_status`.* |
| `created_at`, `updated_at`, `last_login_at` | `timestamptz` | |

`oauth_identities` (OAuth2 hooks): `id`, `user_id` FK, `provider` CHECK `google \| github`, `provider_subject`, `email`, `created_at`; unique `(provider, provider_subject)`. Phase 01 ships the table, the provider interface, and the account-linking rules, with the routes behind a feature flag (D4).

Supporting tables (customer session & flow state):

- `auth_sessions`: `id`, `user_id`, `refresh_token_hash` (SHA-256 of an opaque random token), `prev_refresh_token_hash`, `created_at`, `last_used_at`, `expires_at`, `revoked_at`, `ip`, `user_agent`. Refresh tokens rotate on every use; reuse of a superseded token revokes the whole session.
- `device_auth_codes`: PKCE one-time codes — `code_hash`, `user_id`, `app_id`, `code_challenge`, `device_id_hash`, `device_name`, `platform`, `redirect_uri`, `expires_at` (120 s), `consumed_at`.
- `email_tokens` (verify / reset): `token_hash`, `user_id`, `purpose`, `expires_at`, `consumed_at` — see D3.

### 2.4 `creator_stamps`

One per user in Phase 01, issued **in the same transaction** as registration.

| Column | Type | Notes |
|---|---|---|
| `id` | `uuid` PK | |
| `creator_stamp_id` | `text` unique not null | Format `CBG-XXXX-XXXX-XXXX-XXXX` (§3.2). **Derived from the public key**, so any holder of a stamp can verify the id↔key binding offline. |
| `user_id` | `uuid` unique FK | |
| `public_key` | `bytea` (32) not null | Ed25519 |
| `encrypted_private_key` | `bytea` not null | Envelope-encrypted (below) |
| `key_envelope` | `jsonb` not null | `{alg: "AES-256-GCM", kek_id, wrapped_dek, nonce, aad_version}` |
| `pen_name` | `text` not null | Author display name; defaults to the user's display name. **Mutable**, display-only; signed manifests embed the name at signing time. |
| `created_at` | `timestamptz` | |

**Immutability:** a trigger rejects any `UPDATE` that changes `creator_stamp_id`, `user_id`, `public_key`, `encrypted_private_key`, `key_envelope`, or `created_at`, and any `DELETE`. Only `pen_name` may change.

**Encryption at rest (envelope):** `generate_creator_keypair()` returns the 32-byte seed to Python → a random 256-bit DEK encrypts it with AES-256-GCM (AAD = `creator_stamp_id`, so a ciphertext can't be moved between stamps) → the DEK is wrapped by the KEK (`CBG_KEK` now; a `KeyWrapper` interface so AWS/GCP KMS drops in without a schema change; `kek_id` supports rotation). Plaintext seeds are zeroed/dropped immediately; they are never logged or returned by any API, **including the admin API**.

### 2.5 `licensed_devices`

| Column | Type | Notes |
|---|---|---|
| `id` | `uuid` PK | |
| `user_id`, `app_id` | FK | |
| `device_id_hash` | `text` (64 lowercase hex) | Client-computed SHA-256-based hash; the server never sees the raw hardware id (§3.5). |
| `device_name`, `platform` | `text`, CHECK `windows \| macos \| linux` | Display only. |
| `status` | `text` CHECK `active \| revoked` | |
| `device_token_hash`, `prev_device_token_hash`, `device_token_rotated_at` | | Rotating opaque refresh credential (§4.3). |
| `activated_at`, `last_seen_at`, `lease_expires_at`, `revoked_at` | `timestamptz` | |

Constraints & indexes:

- `UNIQUE (user_id, app_id, device_id_hash)` — one row per physical machine; a reinstall on the same machine reuses its row (and its seat).
- Partial index on `(user_id, app_id) WHERE status = 'active'` for seat counting.
- Seat enforcement happens **in a transaction that first locks the `users` row** (`SELECT … FOR UPDATE`), then counts active devices — so two simultaneous activations can't both take the last seat. Covered by a concurrency test.
- `revoked` is terminal for self-service: a revoked machine cannot re-activate by signing in again (§4.4). Staff can `reinstate` (subject to the seat limit). Revoked rows are kept for history and do not count toward seats.

### 2.6 Staff realm

**`staff_users`** (no foreign key to `users`; separate login, separate secrets)

| Column | Notes |
|---|---|
| `id`, `email` (citext, unique), `display_name` | |
| `password_hash` | Argon2id |
| `role` | CHECK `super_admin \| support \| billing` |
| `totp_secret_enc`, `mfa_enrolled_at` | TOTP mandatory in `prod` (D2) |
| `status` | `active \| disabled` — staff are **never deleted** (audit FKs) |
| `failed_login_count`, `login_throttle_until`, `last_login_at`, `created_at` | |

**`staff_sessions`**: `id`, `staff_id`, `token_hash`, `created_at`, `last_seen_at`, `expires_at` (8 h absolute, 30 min idle), `revoked_at`, `ip`, `user_agent`. Opaque server-side sessions — **no JWT for staff at all**, so a customer token can never be mistaken for a staff credential, nor vice-versa.

**`admin_audit_logs`** (append-only)

| Column | Notes |
|---|---|
| `id` | `bigint generated always as identity` |
| `occurred_at` | `timestamptz` (from `Clock`) |
| `staff_id` (nullable, FK), `actor_email`, `actor_role` | Snapshots. Null `staff_id` only for failed logins on unknown emails and CLI/system actions (`actor_email = 'cli:<name>'`). |
| `category` | `auth \| account \| device \| entitlement \| staff \| system` |
| `action` | e.g. `user.freeze`, `user.pause`, `user.lockout`, `user.unlock`, `user.reactivate`, `device.revoke`, `device.reinstate`, `subscription.update`, `seat_limit.update`, `quota.update`, `staff.login`, `staff.login_failed`, `staff.logout`, `staff.create`, `staff.disable`, `staff.role_change` |
| `target_type`, `target_user_id`, `target_device_id`, `target_staff_id` | Plain ids, **no FKs** (so a future user hard-delete/GDPR erasure can't be blocked, and no PII like emails is stored here). |
| `reason` | `text`; `CHECK (category = 'auth' OR length(btrim(reason)) >= 10)` — mandatory for every mutation |
| `before_state`, `after_state` | `jsonb`, only the changed, non-secret fields |
| `ip`, `user_agent`, `request_id` | |
| `prev_hash`, `entry_hash` | `bytea`; `entry_hash = SHA-256(prev_hash ‖ canonical_json(row fields))` — a tamper-evident chain. Inserts take `pg_advisory_xact_lock` so the chain stays linear. |

### 2.7 Immutability enforcement (defence in depth)

1. **Privileges:** `cbg_app` has `INSERT, SELECT` only on `admin_audit_logs` (no `UPDATE/DELETE/TRUNCATE`).
2. **Triggers:** `BEFORE UPDATE OR DELETE` row trigger and `BEFORE TRUNCATE` statement trigger raise an exception (also catches the owner role by mistake).
3. **Hash chain:** `python -m app.cli verify-audit-chain` (and a super_admin endpoint) recomputes the chain and reports the first broken link — catches tampering by a superuser who disables triggers.
4. **Atomicity:** each admin action writes its audit row in the same transaction as the state change; if the audit insert fails, the action rolls back.

### 2.8 State machines

**`account_status`** (staff-driven; every edge needs a reason and is audited)

| From → To | Action | Allowed roles |
|---|---|---|
| `active` → `paused` | `user.pause` | support, super_admin |
| `active` / `paused` → `frozen` | `user.freeze` | support, super_admin |
| `active` / `paused` / `frozen` → `locked_out` | `user.lockout` | **super_admin** |
| `paused` / `frozen` → `active` | `user.unlock` | support, super_admin |
| `locked_out` → `active` | `user.reactivate` | **super_admin** |

What each status means:

| Status | Gateway sign-in | App web session | Lease activate / refresh | Intended use |
|---|---|---|---|---|
| `paused` | allowed (to see account state) | allowed but entitlement = denied | denied → `paused` | Non-punitive hold, e.g. billing dispute |
| `frozen` | allowed (status page only) | **sessions revoked** | denied → `frozen` | Investigation hold, data retained |
| `locked_out` | **denied** | **sessions revoked** | denied → `locked_out` | Abuse / fraud / piracy |

(What Branch *does* in a paused state — e.g. read-only + export — is a Branch-repo decision; see §4.5.)

**Effective entitlement** is a single pure function, `domain.entitlement.evaluate(user, device, app, now)`, shared by login, activation, refresh, and `GET /me`:

1. `account_status = locked_out` → deny `locked_out`; `frozen` → deny `frozen`; `paused` → deny `paused` (reason `staff_pause`).
2. device `revoked` → deny `device_revoked`.
3. Subscription: `active`, `comped` → entitled. `trial` → entitled while `now < trial_ends_at`. `past_due` → entitled while `now < past_due_since + grace`. `canceled` → denied. Any lapse → deny `paused` (reason `subscription_ended`).
4. Otherwise entitled, with `entitlement_ends_at` = the soonest of `trial_ends_at` / `past_due_since + grace` if applicable.

Precedence when several apply: `locked_out` > `frozen` > `device_revoked` > `paused`. Denials carry both `code` and a human-readable `reason`.

> `canceled` is set only when access has actually ended (Stripe-style: a user who cancels mid-period stays `active` until period end, with the cancel-at-period-end flag tracked by the Phase 05 billing integration). In Phase 01 staff set it manually and it takes effect immediately.

---

## 3. Rust core crate — `branch_core`

### 3.1 Structure

- **`branch_core_lib`** — pure Rust, `#![forbid(unsafe_code)]`. Deps: `ed25519-dalek` (v2), `sha2`, `base64` (URL-safe, no padding), `serde`/`serde_json`, `rand_core` (OS RNG only inside `generate_*`), `zeroize`, `thiserror`. No PyO3, no clock, no file/network I/O. Every function takes time as an `i64` Unix-seconds argument. `cargo test` runs with no features and no network.
- **`branch_core_py`** — PyO3 (`abi3` wheel) built by `maturin` into the Python module **`branch_core`**. Only marshalling: `bytes ↔ [u8]`, aware `datetime ↔ i64` (naive datetimes raise `ValueError`), `dict ↔ struct`, errors → `ValueError` subclasses (`BranchCoreError`).
- The Tauri v2 app (Phase 02) depends on `branch_core_lib` directly — same code, same test vectors, no Python in the loop.

### 3.2 Exposed functions (Python signatures)

#### `generate_creator_keypair() -> CreatorKeypair`
Returns `CreatorKeypair(creator_stamp_id: str, public_key: bytes[32], private_key: bytes[32])`.
- Ed25519 keypair from the OS CSPRNG.
- `creator_stamp_id = "CBG-" + 4 groups of 4 Crockford-base32 chars`, derived from the first 10 bytes (80 bits) of `SHA-256("CBG-STAMP-ID-v1\0" ‖ public_key)`. Collisions are additionally guarded by the DB unique constraint. A helper `derive_creator_stamp_id(public_key)` lets verifiers re-derive the id.
- (lib-only) `keypair_from_seed(seed)` for deterministic tests.

#### `issue_device_license_lease(payload, server_signing_key) -> str`
`payload` fields (all required):

| Field | Type | Meaning |
|---|---|---|
| `kid` | str | Server key id (enables key rotation) |
| `jti` | str (uuid) | Unique lease id (audit, replay forensics) |
| `user_id` | str (uuid) | |
| `app_id` | str | e.g. `branch` |
| `device_id_hash` | str (64 hex) | Machine binding |
| `account_status` | enum | `active \| paused \| frozen \| locked_out` |
| `subscription_status` | enum | `trial \| active \| past_due \| canceled \| comped` |
| `issued_at` | datetime (UTC) | |
| `lease_expires_at` | datetime (UTC) | Rolling: `issued_at + app TTL` (14–30 d), **clamped to `entitlement_ends_at`** |

Token wire format (all parts URL-safe base64, no padding):

```
CBGL1.<payload_json_b64>.<signature_b64>
```
- Payload is JSON with fixed field order, integer Unix-seconds times, plus `"v":1`.
- The signature is Ed25519 over `b"CBG-LEASE-v1\0" ‖ <payload_json_b64 bytes exactly as transmitted>`. **The verifier never re-serialises JSON** — it verifies the received bytes, so there are no canonicalisation bugs.
- Domain-separation prefixes differ per primitive (lease vs. manifest), so a signature from one context can never validate in another.
- `server_signing_key` is the 32-byte Ed25519 seed. Validation: lengths, enum values, `lease_expires_at > issued_at`, `device_id_hash` format.

#### `verify_device_license_lease(token, device_id_hash, server_public_key, now_utc, *, expected_app_id=None) -> LeaseVerdict`
Returns `LeaseVerdict(status, claims | None)` where `status ∈ valid | expired | device_mismatch | invalid_signature | account_paused`. Evaluated in this fixed order (first match wins):

1. Malformed token, unknown version/prefix, bad base64/JSON, wrong signature or wrong key → **`invalid_signature`** (malformed input never panics).
2. `claims.device_id_hash != device_id_hash` (constant-time compare) → **`device_mismatch`**.
3. `expected_app_id` given and ≠ `claims.app_id` → **`device_mismatch`**. *(Small addition to the brief: stops a lease for one CBG app being replayed in another.)*
4. `account_status != active` **or** `subscription_status == canceled` → **`account_paused`**.
5. `now_utc >= lease_expires_at` → **`expired`** (boundary is exclusive: expired *at* the expiry instant).
6. Otherwise **`valid`**.

Helpers: `lease_key_id(token) -> str | None` (reads `kid` without trusting it, so the host can pick the right public key), and `claims` are returned on every verdict past step 1 so the UI can show *why* (e.g. "Subscription ended"). Clock-rollback protection is the **caller's** job: the desktop persists a monotonic high-water mark and passes `max(wall_clock, high_water)` as `now_utc`; the crate stays pure.

#### Provenance primitives (Phase 02 consumers; locked and tested now)

- `compute_branch_archive_hash(entries) -> bytes[32]` — `entries` is an iterable of `(relative_path: str, content: bytes)` excluding the signature/manifest files. Hash = `SHA-256("CBG-ARCHIVE-v1\0" ‖ count ‖ for each entry sorted by UTF-8 path bytes: len(path) ‖ path ‖ SHA-256(content))`. Order-independent, path-sensitive, rejects duplicate paths and non-normalised paths (`..`, absolute, backslashes).
- `sign_branch_manifest(manifest, private_key) -> SignedManifest(manifest_bytes, signature[64])` — the manifest (dict) is serialised **once** to canonical JSON (sorted keys, no whitespace, UTF-8, integers only — floats rejected) and signed over `b"CBG-MANIFEST-v1\0" ‖ manifest_bytes`. The returned bytes are what must be stored in the archive.
- `verify_branch_signature(manifest_bytes, signature, public_key) -> ManifestVerdict` where `ManifestVerdict ∈ valid | invalid_signature | stamp_id_mismatch | malformed`. `stamp_id_mismatch` = manifest's `creator_stamp_id` ≠ `derive_creator_stamp_id(public_key)`. The caller separately checks that `manifest.archive_hash` equals a freshly computed `compute_branch_archive_hash(...)`.
- *Provisional:* the exact manifest fields (`format_version`, `app_id`, `creator_stamp_id`, `pen_name`, `archive_hash`, `signed_at`, `story_id`, …) are finalised in Phase 02 against Branch's real `.branch` layout. What Phase 01 locks is the **signing/verification/hashing mechanics and domain separation**.

#### (lib-only helper) `derive_device_id_hash(app_id, machine_id) -> str`
`hex(SHA-256("CBG-DEVICE-v1\0" ‖ app_id ‖ 0x00 ‖ machine_id))`. The Tauri app feeds it the OS machine identifier (Windows `MachineGuid`, macOS `IOPlatformUUID`, Linux `/etc/machine-id`). Exposed to Python only for tests.

### 3.3 Cross-language test vectors

`crates/branch_core/test-vectors/*.json` hold fixed-seed keys, payloads, expected tokens (Ed25519 signatures are deterministic), and expected verdicts. `cargo test` and `pytest` both load them, so the Python binding is proven byte-identical to the pure-Rust lib — and the same file becomes the conformance suite for the Tauri app.

---

## 4. Minimal CBG Auth Gateway & device licensing

### 4.1 Web flow (Branch web, and the gateway itself)

- **Endpoints (`api.createbegreat.com`):** `POST /api/v1/auth/register`, `/login`, `/logout`, `/refresh`; `GET /api/v1/me` (profile, Creator Stamp id/pen name, effective entitlement, devices); `POST /api/v1/auth/password/forgot|reset` and `/email/verify` (D3); `GET /api/v1/auth/oauth/{provider}/start|callback` (flagged, D4).
- **Registration** creates, in one transaction: the `users` row (status `active`, subscription `trial`, `trial_ends_at = now + 14 d`) → keypair via `branch_core` → envelope-encrypted `creator_stamps` row. If any step fails nothing is created.
- **Sessions:** short-lived **access JWT** (15 min, HS256 pinned, `iss=cbg-customer`, `aud=cbg-api`, carries `sub`, `session_epoch`, `sid`) + **opaque rotating refresh token** (30 d, hash in `auth_sessions`).
  - Cookies: `cbg_at` (`HttpOnly; Secure; SameSite=Lax; Domain=.createbegreat.com; Path=/`) and `cbg_rt` (same, `Path=/api/v1/auth`). Domain-scoped so `branch.createbegreat.com` calls to the API are authenticated; a JS-readable `cbg_csrf` cookie supports the CSRF check.
  - **CSRF:** every cookie-authenticated unsafe request must send `X-CBG-CSRF` equal to the `cbg_csrf` cookie **and** an allow-listed `Origin`.
  - **Account binding (amendment, 8 Dec 2026):** a client may send `X-CBG-Expect-User: <user id>` on any authenticated `/api/v1/*` request (cookie or device bearer). If it is present and does not match the session's user, the API answers `409 account_mismatch` before any database or vault change; a malformed value counts as a mismatch. `/auth/refresh` checks it with a read-only look-up before rotating the refresh token; `/auth/logout` is never blocked. CORS allows the header. Branch sends it so a tab bound to one account can never read or write another account's data after a session switch.
  - Every request checks the JWT's `session_epoch` against `users.session_epoch` and that the session row isn't revoked/expired (one cheap indexed lookup). Freeze/lock-out bumps `session_epoch` and revokes sessions, so web access ends on the very next request rather than waiting for the 15-min JWT to expire.
- **Passwords:** Argon2id (`m=64 MiB, t=3, p=1`, tunable to ~150 ms), rehash-on-login when params change, min length 10, breach-list check optional. Unknown-email logins run a dummy hash so timing doesn't leak existence. Login/forgot responses are generic. (Registration does reveal "email taken" — accepted trade-off, rate-limited.)
- **Throttling:** nginx `limit_req` per IP on auth endpoints + per-account `failed_login_count / login_throttle_until` with exponential backoff.
- **Customer cookies are also sent to `admin.createbegreat.com`** (same parent domain). The admin API ignores them entirely; the admin session cookie is host-only and prefixed (`__Host-cbg_staff`, §5.1). Tested explicitly (§7.2).

**`web/auth` pages:** Sign up, Sign in, (Forgot/Reset password), Account status (shows pause/freeze/lock reason code + support contact), and **Device link** (below).

### 4.2 Desktop install & device-lock flow (PKCE + deep link)

```
Branch desktop (first run / no valid lease)               Browser                    CBG Hub
───────────────────────────────────────────               ───────                    ───────
1. device_id_hash = derive_device_id_hash(...)
   code_verifier = random 32B; challenge = S256(verifier); state = random
2. open system browser ─────────────────────────────►  /auth/device-link?app=branch
      &code_challenge=…&state=…&device_id_hash=…
      &device_name=…&platform=…&redirect_uri=branch://auth-callback
                                                       3. user signs up / in (or existing session)
                                                       4. SPA → POST /api/v1/device/authorize ─► validate app active,
                                                                                               redirect_uri ∈ allow-list,
                                                                                               entitlement, seat availability
                                                                                               (non-binding pre-check),
                                                                                               store device_auth_codes row
                                                       ◄── { redirect_to: branch://auth-callback?code=…&state=… }
5. OS routes deep link to the app ◄───────────────────  6. SPA navigates to redirect_to
7. verify state matches
   POST /api/v1/device/activate {code, code_verifier, device_id_hash}  ─────────────►
                                                                       8. check PKCE (S256(verifier) == challenge),
                                                                          code unused & unexpired, hash matches the one
                                                                          bound at authorize, then in ONE TRANSACTION:
                                                                          lock user row → re-evaluate entitlement →
                                                                          reuse existing row for this device or take a
                                                                          seat (else 409 seat_limit_reached) → mint
                                                                          device_token → issue lease
   ◄── { lease, device_token, entitlement, lease_key_id } ──────────────
9. store lease (file) + device_token (OS keychain). Verify the lease locally with the pinned public key
```

Details:
- `device_auth_codes` are single-use, 120 s, bound to `(user, app, code_challenge, device_id_hash, redirect_uri)`. PKCE means a hijacked `branch://` deep link yields a useless code.
- `redirect_uri` must **exactly** match `app_registry.allowed_redirect_uris`. No open redirects.
- **Seat limit reached** (at authorize or activate): `409 seat_limit_reached` with the list of active devices (name, platform, last seen). The gateway shows "Contact support to free a seat" — self-service unlink is deliberately not in Phase 01 (D5).
- Re-installing on the *same* machine (same `device_id_hash`) reuses its row and seat.
- Fallback for platforms where deep links are unreliable (Linux, dev): RFC 8252 loopback redirect (`http://127.0.0.1:<port>/auth-callback`) — allow-listed only if enabled for the app (D8).

### 4.3 Silent refresh & lease lifecycle

`POST /api/v1/device/refresh` — body `{ device_token, device_id_hash, app_id }`. No cookie/session needed (a desktop app has none). Success response: `{ lease, device_token (rotated), entitlement }`.

- **Cadence:** client refreshes on launch and every ~24 h while running and online; each success issues a **new rolling lease** `lease_expires_at = now + app TTL` (default 14 d), clamped to `entitlement_ends_at` (trial/past-due grace end). Server updates `last_seen_at` and `lease_expires_at`.
- **`device_token`** is an opaque random secret held in the OS keychain; only its hash is stored. It **rotates on every refresh**. The immediately previous token is accepted for 10 min (safe retry after a lost response); presenting any older token → `401 device_token_invalid` + a security event, forcing a fresh PKCE re-link. A copied install folder therefore fights the original machine for the rotating token and loses.
- **Denial** — evaluated by `domain.entitlement.evaluate` on every refresh, so changes take effect on the next call:

| Situation | HTTP | `code` | `reason` |
|---|---|---|---|
| Staff `paused` | 403 | `paused` | `staff_pause` |
| Subscription `canceled`, trial over, or `past_due` beyond grace | 403 | `paused` | `subscription_ended` |
| Staff `frozen` | 403 | `frozen` | `staff_freeze` |
| Staff `locked_out` | 403 | `locked_out` | `staff_lockout` |
| Device revoked | 403 | `device_revoked` | `staff_revoked` |
| Bad/old `device_token`, unknown device | 401 | `device_token_invalid` | — |
| App disabled | 403 | `app_disabled` | — |

  Body: `{ "code", "reason", "message", "notice": "<signed denial lease>" }`. The `notice` is a normal signed lease token whose `account_status`/`subscription_status` reflect the denial and whose `lease_expires_at = issued_at`. A client that stores it will get `account_paused` / `expired` from `verify_device_license_lease` while offline, giving a cryptographically authentic "your access was withdrawn" state instead of relying on an unauthenticated HTTP body.
- **Honest limits:** a denial is only seen when the client goes online. Worst-case time from staff action to a *purely offline* desktop being locked = remaining lease time (≤ TTL). Web sessions are cut immediately (session epoch). The TTL is a per-app dial (14–30 days; D9).

### 4.4 Anti-piracy mechanics (summary)

| Mechanism | Stops |
|---|---|
| Lease signed by a server-only Ed25519 key; public key pinned in the app | Forging/editing a lease (incl. extending expiry, changing statuses) |
| Lease bound to `device_id_hash` + `app_id` | Copying a lease file to another machine / another CBG app |
| Server-side seat limit (atomic, per user per app) | One account shared across many machines |
| Rolling short lease + online refresh | Perpetual use after cancellation/freeze/lock-out |
| Rotating `device_token` + reuse detection | Cloned installs / copied credential stores |
| Staff `revoke` | Lost, stolen, or shared machine; frees the seat for a replacement |
| Revoked devices can't self-reactivate | A thief/sharer re-linking a revoked machine |
| `kid` in every lease | Key rotation without bricking installed apps |

What it does **not** stop: a determined attacker who patches the desktop binary to skip the check or who spoofs the machine id. That's inherent to any offline-capable licence and is accepted (§6.1); value-bearing features (sync, AI, TTS) are server-gated in Phases 02–04 where no client patch can bypass them.

### 4.5 Contract with the Branch repo (specified here, implemented there)

- Public license-verification keys: pinned in the Branch build **and** published at `GET /.well-known/cbg-license-keys.json` (`{ keys: [{ kid, alg: "Ed25519", public_key, not_before, not_after }] }`).
- API shapes and denial codes in §4.1–4.3 are the v1 contract; `v`-versioned tokens allow additive change.
- Branch web uses cookies + `GET /api/v1/me`; Branch desktop uses lease + `device_token`. UX for each denial code (read-only/export-only while paused, etc.) is decided in the Branch repo.
- A follow-up Branch-repo change (separate repo, separate approval) wires these up. Nothing here modifies the live Branch deployment.

---

## 5. Protected Staff Admin Dashboard (`admin.createbegreat.com`)

### 5.1 Isolation & authentication

- Separate table (`staff_users`), session table, secret, cookie, and router (`/admin/v1/*`). The customer auth dependency and the staff auth dependency never import each other; a customer cookie sent to an admin endpoint yields `401`, and a staff cookie sent to `/api/v1/*` yields `401`. Both directions are tests.
- **Session:** opaque 256-bit token, SHA-256 stored, in cookie **`__Host-cbg_staff`** (`HttpOnly; Secure; SameSite=Strict; Path=/`, **no Domain** → host-only to `admin.createbegreat.com`). 8 h absolute / 30 min idle. No refresh tokens. Logout and "disable staff" revoke server-side immediately.
- **Login:** email + Argon2id password + **TOTP** (mandatory in `prod`, D2). Throttled; failures audited (`staff.login_failed`); generic error messages.
- CSRF as in §4.1 (double-submit header + `Origin` check; `SameSite=Strict` on top).
- Network: nginx can restrict the host to an IP allow-list / VPN (D10). Admin responses are `Cache-Control: no-store`.
- **Provisioning:** no public staff sign-up. The first `super_admin` is created with `python -m app.cli create-super-admin` (prompts for password, prints the TOTP provisioning URI); further staff via CLI in Phase 01 (UI in D11). CLI actions are audited with `actor_email = 'cli:…'`.

### 5.2 RBAC matrix (enforced server-side; the UI only hides what the server would refuse)

| Capability | `super_admin` | `support` | `billing` |
|---|:-:|:-:|:-:|
| Search / view users, subscriptions, quotas, Creator Stamp **public** id + pen name, bound devices | ✅ | ✅ | ✅ |
| Pause / Freeze account | ✅ | ✅ | ❌ |
| Unlock (paused/frozen → active) | ✅ | ✅ | ❌ |
| **Lock Out** / **Reactivate** (from locked_out) | ✅ | ❌ | ❌ |
| Revoke / Reinstate device | ✅ | ✅ | ❌ |
| Change `device_seat_limit` | ✅ | ✅ | ❌ |
| Change `subscription_status` (incl. `comped`), trial/past-due dates | ✅ | ❌ | ✅ |
| Change `story_cloud_quota` | ✅ | ❌ | ✅ |
| View audit log | all entries | own entries | own entries |
| Verify audit chain | ✅ | ❌ | ❌ |
| Manage staff (CLI in Phase 01) | ✅ | ❌ | ❌ |

Hard rules: staff can never read password hashes, TOTP secrets, tokens, or Creator Stamp private keys through any endpoint; staff can't change their own role or disable themselves; the last active `super_admin` can't be disabled; no impersonation.

### 5.3 Actions

All mutating endpoints require `{ reason: string (≥ 10 chars), expected_version }`. `expected_version` is the user's `version` (optimistic concurrency → `409` if two staff collide). Each runs as **one transaction**: authorize role → validate transition → apply → bump `version` (and `session_epoch` for `frozen`/`locked_out`) → write audit row (`before_state`/`after_state`).

| Endpoint | Effect |
|---|---|
| `POST /admin/v1/users/{id}/status` `{ action: pause\|freeze\|unlock\|lockout\|reactivate }` | State machine in §2.8; freeze/lockout also revoke all `auth_sessions` |
| `POST /admin/v1/users/{id}/devices/{device_id}/revoke` | `status = revoked`, `revoked_at`, tokens cleared → next refresh returns `device_revoked`; seat freed |
| `POST /admin/v1/users/{id}/devices/{device_id}/reinstate` | Revoked → active if a seat is free |
| `PATCH /admin/v1/users/{id}/entitlements` `{ subscription_status?, trial_ends_at?, past_due_since?, device_seat_limit?, story_cloud_quota? }` | Field-level RBAC (§5.2); separate audit rows per category |
| `GET /admin/v1/users?q=&status=&subscription=&cursor=` | Search by email, user id, `creator_stamp_id`, device name/id-hash prefix |
| `GET /admin/v1/users/{id}` | Detail: profile, entitlement (as `evaluate()` computes it, with reason), stamp, devices, recent audit |
| `GET /admin/v1/audit-logs?actor=&action=&category=&target_user=&target_device=&from=&to=&cursor=` | Keyset-paginated, read-only |
| `GET /admin/v1/audit-logs/verify-chain` | super_admin only |

### 5.4 UI (`web/admin`)

React + TypeScript (strict) + Vite, React Router, TanStack Query, no heavy UI kit. Pages: **Login (+TOTP)**, **Users** (search + filters), **User detail** (Overview · Devices · Entitlements · History), **Audit log** (filters, expandable before/after diff). Every mutating action opens a confirmation dialog with a required reason field and shows the resulting audit entry. Buttons are hidden/disabled by role, but never relied on.

---

## 6. Security model (cross-cutting)

### 6.1 Threat model, briefly

| Threat | Mitigation |
|---|---|
| Casual sharing / copying an install | Device-bound lease, seat limits, rotating device token |
| Forged/tampered lease | Ed25519 signature, domain separation, server-only signing key |
| Hijacked deep link | PKCE S256, single-use 120 s code, exact `redirect_uri` match, state check |
| Stolen customer cookie | HttpOnly/Secure, short access JWT, rotating refresh with reuse detection, `session_epoch` kill switch |
| Customer token used on admin | Different realm/table/secret/cookie; opaque staff sessions; tested |
| Rogue / compromised staff | Role-limited actions, mandatory reasons, hash-chained append-only audit, TOTP, no secret access |
| DB read leak | Argon2id hashes; hashed tokens; envelope-encrypted private keys with KEK outside the DB |
| Server master key exposure | KEK separate from DB and backups; `kek_id` rotation; KMS-pluggable. **Note:** Creator Stamp keys are *custodial* (D1) — KEK compromise + DB leak = ability to forge stamps. |
| Patched desktop binary | Out of scope for offline checks; server-side gating in later phases |
| Audit tampering | Privileges + triggers + hash chain |

### 6.2 Other rules

- No secrets, tokens, passwords, or key material in logs or error bodies; structured logs with request ids; PII minimised in audit.
- Security headers via nginx (HSTS, `nosniff`, `frame-ancestors 'none'`, strict CSP on both SPAs, `Referrer-Policy: same-origin`); TLS terminated at nginx.
- Uvicorn trusts `X-Forwarded-*` only from the nginx container.
- All SQL via SQLAlchemy parameters; Pydantic v2 validation on every request body (`extra = forbid`).
- Dependency hygiene: lockfiles committed (`Cargo.lock`, `uv.lock`/`requirements.lock`, `package-lock.json`); CI runs `cargo audit`, `pip-audit`, `npm audit` (advisory).

---

## 7. Testing & exit criteria

All suites run **offline and deterministically**: injected `Clock`, fixed-seed keys from the shared test vectors, a local PostgreSQL 16 container (SQLite is not acceptable — triggers, `citext`, partial indexes, and role privileges are under test), and no outbound network. Argon2 cost is lowered under `CBG_ENV=test` only.

### 7.1 Rust — `cargo test` (in `crates/branch_core`)

- **Keys/ids:** keypair round-trip; `creator_stamp_id` format `^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$`; id re-derivable from public key; uniqueness over N=10 000 generated ids; `keypair_from_seed` determinism.
- **Lease happy path:** issue → verify = `valid`; matches committed test-vector token byte-for-byte.
- **Forgery / tamper:** flip each byte-region (payload, signature, prefix, version) → `invalid_signature`; edit each payload field (extend expiry, set `active`, change `device_id_hash`, `user_id`, `app_id`) and re-encode without re-signing → `invalid_signature`; swap signature from another lease; wrong server key; truncated / empty / non-ASCII / oversized / bad-base64 / bad-JSON tokens → `invalid_signature` with **no panic** (plus a fuzz-ish property test on random byte strings).
- **Domain separation:** a manifest signature is rejected as a lease signature and vice-versa.
- **Device binding:** different `device_id_hash` → `device_mismatch`; mismatched `expected_app_id` → `device_mismatch`; mismatch takes precedence over expiry.
- **Status & time:** each non-`active` `account_status` and `canceled` → `account_paused`; `now = expires - 1` → `valid`, `now = expires` → `expired`; precedence order per §3.2 table-tested.
- **Provenance:** archive hash is order-independent, path-sensitive, content-sensitive, rejects duplicate/unsafe paths; manifest sign/verify round-trip; tampered manifest or archive hash → `invalid_signature`; wrong key → `invalid_signature`; id/key mismatch → `stamp_id_mismatch`; floats in manifest rejected; canonical JSON is stable under key reordering.
- Also: `cargo clippy -D warnings`, `cargo fmt --check`.

### 7.2 Python — `pytest` (in `server/`)

- **Auth:** register creates user + trial + Creator Stamp atomically (failure injection rolls everything back); duplicate email; login success/failure/throttle; cookie attributes (`HttpOnly`, `Secure`, `SameSite`, domain/path); refresh rotation + reuse detection; logout; CSRF/Origin rejection; password hashing is Argon2id with rehash-on-login.
- **Creator Stamps:** private key stored only encrypted; decrypts with the KEK and signs; wrong AAD/KEK fails; UPDATE of immutable columns and any DELETE rejected by DB trigger; `pen_name` update allowed.
- **Device flow (end-to-end in-process, with a fake desktop client using real `branch_core`):** PKCE success; wrong verifier, replayed code, expired code, wrong `device_id_hash`, non-allow-listed `redirect_uri`, mismatched state → rejected; lease returned verifies as `valid` with the published key.
- **Seat limits:** (limit 2) third distinct device → `409 seat_limit_reached`; same-device reinstall reuses seat; **concurrent** activations of the last seat → exactly one wins; revoked rows don't count; seat-limit change by staff takes effect; revoked device can't self-reactivate.
- **Refresh & denial matrix:** `paused` (staff), subscription `canceled`, `past_due` inside vs. beyond grace, trial inside vs. past end, `frozen`, `locked_out`, `device_revoked` — each returns the exact code/reason/HTTP status; denial `notice` verifies as `account_paused`/`expired`; lease expiry is clamped to `entitlement_ends_at`; precedence table-tested; `domain.entitlement` also has pure unit tests.
- **Staff RBAC isolation:** customer cookie/JWT on `/admin/v1/*` → 401; staff cookie on `/api/v1/*` → 401; separate secrets (a token signed with the other realm's secret never validates); full role × endpoint matrix (403 where disallowed, including `support` attempting lock-out and `billing` attempting freeze); field-level entitlement RBAC; can't self-promote or disable self; last super_admin protected; `/admin/v1/*` not served via the API host config; MFA required in prod config.
- **Audit:** every mutating admin action produces exactly one audit row with correct actor, target, reason, and before/after; missing/short reason → 422 and **no** state change; audit-insert failure rolls the state change back; as `cbg_app`, `UPDATE`/`DELETE`/`TRUNCATE` on `admin_audit_logs` fail (privilege **and** trigger, tested separately); hash chain verifies, and detects a tampered row when triggers are disabled by an owner in the test; concurrent writes keep the chain linear; filters and keyset pagination work.
- **Sessions on status change:** freeze/lockout revoke customer sessions and bump `session_epoch` (next request 401).
- **Migrations:** `alembic upgrade head` on an empty DB, `downgrade base`, `alembic check` shows no model/migration drift; seed has `branch` active; `vector` extension present.
- **Config:** prod refuses to start with missing/duplicate/default secrets; test-only hooks absent unless `CBG_ENV=test`.
- **Contract:** OpenAPI snapshot test (breaking-change guard for `/api/v1`).

### 7.3 Playwright E2E (`web/auth/e2e`, `web/admin/e2e`)

Run against the Compose test stack (real Postgres, real API, built SPAs behind nginx) with seeded data and the frozen test clock.

- **Auth Gateway:** sign up → lands signed in, Creator Stamp id shown; sign in / sign out; wrong password and throttle messaging; cookies are `HttpOnly` (not readable from JS); a frozen user sees the status page; **device-link**: with the SPA's deep-link launcher intercepted (`window.__CBG_DEEPLINK_HOOK__` set via `addInitScript`; harmless in prod), assert the produced `branch://auth-callback?code=…&state=…`, then complete the activation with the test harness's PKCE client and verify the lease; seat-limit-reached page; invalid `redirect_uri` is refused.
- **Admin Dashboard:** unauthenticated access redirects to login; login (+TOTP with a fixed test secret); search by email / stamp id; user detail shows stamp, quota, devices; **freeze with reason** → status badge updates, audit entry visible, and a simultaneous customer session is kicked; reason field required (button disabled/validation); **lock out**/**reactivate** only for super_admin; **revoke device** → seat freed and replacement activates (harness); entitlement edits (comp, seat limit, quota) by the permitted roles only; role-based UI visibility for `support`/`billing`; audit log filters; a customer session cookie cannot open the admin app.
- Traces/screenshots/video on failure; no real network.

### 7.4 CI

On every push/PR: `cargo fmt/clippy/test` → build wheel → `pytest` (with Postgres service) → build SPAs → Playwright → OpenAPI-drift check → `docker compose build`. `just test` runs the same thing locally.

### 7.5 Test-only hooks

Under `CBG_ENV=test` only: a `Clock` endpoint to freeze/advance time, a mail outbox reader, and a reset/seed endpoint. A test asserts they return `404` under `dev`/`prod` configs.

### 7.6 Exit criteria — Phase 01 is DONE when:

- [x] `docker compose up` brings up `postgres`, `api`, `nginx`; `alembic upgrade head` is clean; `pgvector` present; `branch` seeded.
- [x] `cargo test` green (all §7.1) with fmt/clippy clean; Python wheel builds via `maturin`; cross-language vectors identical.
- [x] `pytest` green (all §7.2) against real PostgreSQL, offline.
- [x] Playwright green for Auth Gateway and Admin Dashboard (§7.3), offline.
- [x] A user can register on web, get a Creator Stamp, install-link a desktop client (harness), receive a lease that `verify_device_license_lease` marks `valid`, and be denied on refresh within one call after each of: pause, freeze, lock-out, device revoke, subscription cancel.
- [x] Seat limit proven under concurrency; revoked seat can be reused by a replacement machine.
- [x] Audit log demonstrably immutable (privilege + trigger + chain) and every staff mutation audited with reason.
- [x] Staff/customer isolation proven in both directions.
- [x] No secrets in the repo or logs; prod start-up guard in place; `.env.example` and README document setup on Windows (Docker Desktop + `just`) and Linux.
- [x] Open decisions below are resolved and recorded in this document.

**Close-out run (2026-12-01):** `cargo test` 35 passed (fmt + clippy `-D warnings` clean, `--locked`); `pytest` 210 passed against PostgreSQL 16 + pgvector as `cbg_app`; Playwright 21 passed (12 Auth Gateway incl. the cookie spike, 9 Admin Dashboard) against the Compose test stack; dev `docker compose up` verified (3 healthy services on 127.0.0.1, migration head `0001`, `vector`/`citext`/`pgcrypto` present, `branch` active, both DB roles non-superuser).

---

## 8. Implementation milestones (after approval)

1. **M1 Scaffolding** — repo, `justfile`, Compose (`postgres` with `pgvector`), CI skeleton, config/Clock, spike: cookie domain on `*.cbg.localhost`.
2. **M2 Rust core** — lib + vectors + `cargo test`; PyO3 bindings + `maturin`.
3. **M3 Schema** — Alembic `0001`, roles, triggers, seed, migration tests.
4. **M4 Customer auth + Creator Stamps** — register/login/sessions/CSRF, envelope encryption.
5. **M5 Licensing** — entitlement function, PKCE device flow, leases, refresh/denial, seat limits, concurrency tests.
6. **M6 Staff admin API** — staff auth/MFA, RBAC, actions, audit chain, CLI.
7. **M7 Web UIs** — `web/auth`, `web/admin`, generated API types.
8. **M8 Infra & E2E** — nginx templates, hardening headers, Playwright suites, exit-criteria walkthrough.

---

## 9. Decisions (resolved 2026-12-01)

The spec and all additions in it were approved. Resolutions:

| # | Resolution |
|---|---|
| D1 | **Approved.** Custodial, envelope-encrypted (AES-256-GCM, wrapped DEK) Creator Stamp keys; key rotation planned for Phase 02. |
| D2 | **Approved.** Staff TOTP mandatory in `prod`. |
| D3 | **Approved.** Email verification + password reset behind a pluggable `Mailer` (dev/test stub; configurable provider in prod). |
| D4, D8, D9, D15 | **Approved as recommended** (OAuth schema + flag-disabled routes; loopback redirect opt-in per app; 14-day lease TTL with daily refresh; rotating device token, PoP deferred). |
| D5 | **Approved.** No self-service device unlink in Phase 01. |
| D6, D7 | **Confirmed.** `story_cloud_quota` counts stories; seats are per user per `app_id`. |
| D10 | **Approved.** Optional IP allow-list for the admin host. |
| D11 | **Approved.** Staff management via CLI only. |
| D12 | **Resolved.** The VPS already runs a *host* Nginx that serves `branch.createbegreat.com` and terminates TLS (Certbot/Let's Encrypt). Compose's Nginx is for **local dev/testing only** (bound to localhost ports). `infra/` also ships **production host-Nginx reverse-proxy templates** for `createbegreat.com` (`/auth/*`), `api.createbegreat.com`, and `admin.createbegreat.com` that sit alongside Branch's existing vhost and proxy to the `api` container (and serve the built SPAs). TLS stays with the host Nginx/Certbot. |
| D13 | **Approved.** 14-day trial, 7-day past-due grace, 2 seats, 3 cloud stories, immediate cancellation — all configuration. |
| D14 | **Approved.** Phase 01 locks signing/hashing mechanics; Branch's concrete manifest schema is bound in Phase 02. |
| Cookie spike | **Approved.** Test Chromium domain-scoped cookies on `*.cbg.localhost` early; fall back to hosts-file entries. |

The original decision text is kept below for rationale.

| # | Decision | Recommendation |
|---|---|---|
| **D1** | **Creator Stamp custody.** Brief says private keys are stored server-side (encrypted). That makes keys *custodial*: the server can sign for a user (needed for web Branch), but a KEK + DB leak could forge stamps. Alternative: client-held keys with only public keys on the server. | Keep custodial as briefed; design Phase 02 so the desktop can later hold its own signing sub-key. Plan key rotation/revocation of stamps for Phase 02. |
| **D2** | **Staff MFA.** Brief doesn't mention it. | TOTP mandatory in `prod` (dev/test can disable). |
| **D3** | **Email verification & password reset** (not in the brief, but real accounts need them; needs an email provider/SMTP). | Include both behind a `Mailer` interface (console + SMTP); provider choice deferred. Unverified users can sign in but can't activate a device. |
| **D4** | **OAuth2 (Google/GitHub).** | Ship schema + provider interface + flag-disabled routes in Phase 01; enable once client IDs exist. |
| **D5** | **Self-service device unlink** (user removes a lost device themselves). | Staff-only in Phase 01 as briefed; revisit with rate limits (e.g. ≤2 swaps / 30 d) in Phase 02–05 to avoid seat-cycling abuse. |
| **D6** | **`story_cloud_quota` unit** — number of stories or bytes? | Number of cloud-synced stories (default 3); add a separate byte quota in Phase 02 if needed. |
| **D7** | **Seat scope** — `device_seat_limit` per user *per app*, or one pool across all CBG apps? | Per user per app (default 2); revisit in Phase 05 when multiple apps exist. |
| **D8** | **Loopback redirect (RFC 8252)** as deep-link fallback. | Supported but only for apps that opt in via `allowed_redirect_uris` (dev/Linux). |
| **D9** | **Lease TTL & refresh cadence.** Longer = better offline UX, slower enforcement. | 14 days default (range 14–30 per app), refresh daily. |
| **D10** | **Admin network exposure** — public with MFA, or IP/VPN allow-list at nginx? | Support an allow-list in the template; recommend enabling it. |
| **D11** | **Staff management UI** vs. CLI only. | CLI only in Phase 01 (smaller attack surface); UI later. |
| **D12** | **Hosting/TLS ownership.** Branch already sits behind an Nginx at `branch.createbegreat.com`. Does hub's nginx run on the same host (and who terminates TLS / owns `createbegreat.com` vhosts), or on a separate host? | Needs your input before M8; spec assumes hub nginx can own `api.`, `admin.`, and `createbegreat.com/auth/*` and coexist with Branch's vhost. |
| **D13** | **Policy defaults**: trial 14 d, past-due grace 7 d, default seats 2, default quota 3, `canceled` = immediate. | Confirm or change; all are config, not code. |
| **D14** | **`.branch` manifest format** is owned by the Branch repo. | Phase 01 locks only the signing mechanics; fields are finalised with Branch's real layout in Phase 02. |
| **D15** | **Proof-of-possession for refresh.** Baseline is a rotating opaque `device_token`; stronger is a per-device Ed25519 key signing each refresh. | Start with rotating token; add device-key PoP (reusing `branch_core`) if abuse appears. |

---

## 10. Implementation notes (recorded at close-out)

Where the implementation had to resolve an ambiguity or deliberately refine the text above, the choice is recorded here. None changes a v1 wire contract.

| # | Topic | What was built, and why |
|---|---|---|
| N1 | Toolchain on Windows | Rust and pytest run in a pinned Linux **toolbox** container (`infra/Dockerfile.api` target `toolbox`, `just test-rust` / `just test-server`). The development machine has no MSVC linker, and this keeps Windows identical to CI and the production image. The Rust toolchain is pinned to 1.93.1 (`rust-toolchain.toml`, MSRV 1.82); `Cargo.lock` and the Python/npm lockfiles are committed. |
| N2 | Entitlement precedence (§2.8) | §2.8's step list puts staff `paused` before device revocation, but its explicit precedence line says `locked_out > frozen > device_revoked > paused`. The explicit precedence line wins. `app_disabled` sits between device and pause checks. |
| N3 | Denial notices (§4.3) | `issue_denial_notice` forces `lease_expires_at = issued_at`, and the verifier treats every zero-TTL token as `expired` even when `now < issued_at`, so a rolled-back clock can never turn a notice into a `valid` lease. Normal leases still tolerate a client clock that is behind the server. |
| N4 | Device revoke (§5.3 "tokens cleared") | Revoke clears the retry-grace token and sets `status = revoked`. The current token's hash is kept so the next refresh is answered with an authoritative signed `device_revoked` (§4.3) instead of a generic `device_token_invalid`. A revoked device can never mint a lease, and it cannot self-reactivate. |
| N5 | Audit hash chain (§2.6) | `entry_hash` covers every column except `id`/`prev_hash`/`entry_hash` (the identity value is assigned at insert, and `cbg_app` cannot UPDATE). Chain order is `id` under `pg_advisory_xact_lock`. A hash chain alone cannot detect truncation of the *newest* rows, so `verify-audit-chain` (CLI and endpoint) also reports the **head hash** for ops to record externally. |
| N6 | DB roles (§2.1) | Bootstrap (`infra/postgres/bootstrap.sql`) uses a separate `postgres` superuser. `cbg_owner` owns the database and runs migrations but is **not** a superuser. Grants are explicit per table in migration 0001, including column-level `UPDATE (pen_name)` on `creator_stamps`. `staff_users` gains `totp_last_step` (TOTP replay protection). |
| N7 | Unverified email (D3) | As recommended in D3: unverified customers can sign in but cannot authorize or activate a device (`email_unverified`). Configurable through `CBG_REQUIRE_VERIFIED_EMAIL_FOR_DEVICES`. |
| N8 | Cookie spike (§1.1) | **Passed. No hosts-file fallback needed.** Chromium stores `Secure; Domain=.cbg.localhost; SameSite=Lax` customer cookies and the host-only `__Host-cbg_staff` cookie over plain `http://*.cbg.localhost` and keeps the staff cookie away from `api.*` (`web/auth/e2e/cookie-spike.spec.ts`). Node does not resolve `*.localhost` on Windows, so the Node-side E2E harness reaches the stack via `127.0.0.1:8088` with explicit `Host` headers. |
| N9 | Test hooks (§7.5) | Beyond clock/outbox/reset, test-only hooks also offer `/__test__/seed` (three fixed staff with fixed TOTP secrets), `/__test__/verify-lease` and `/__test__/device-id-hash`. These keep lease verification and device hashing in the Rust core during E2E rather than reimplementing them in JavaScript. All return 404 outside `CBG_ENV=test` (tested). |
| N10 | Web stack | React 19, React Router 8, TanStack Query 5, Vite 8. TypeScript is pinned to 5.9 because `openapi-typescript` peers on TypeScript 5. Generated types live in `web/shared/api/schema.d.ts`; `npm run check:api` fails on drift. |
| N11 | nginx rate limits | Zone rates are template variables with production-like defaults (auth 10 r/m, device 30 r/m, staff login 5 r/m, API 10 r/s). The E2E stack raises them because one client IP runs the whole suite; the zones stay active. |
| N12 | Logging (§6.2) | App logs are JSON lines carrying the request id (`X-Request-ID` in/out, also stored in audit rows). Security events (`security.refresh_token_reuse`, `security.device_token_reuse`, `security.device_binding_mismatch`) log ids only, never tokens. The dev `console` mailer prints email links to the log; prod requires SMTP. |
| N13 | Prod start-up guard (§1.2) | Besides missing, duplicate or dev-default secrets, prod also refuses malformed 32-byte keys, a `kid` the lease format can't carry, non-https origins, non-Secure cookies, a missing admin host/origin, and a non-SMTP mailer. Blank secret lines copied from `.env.example` fall back to dev defaults only outside prod. |
