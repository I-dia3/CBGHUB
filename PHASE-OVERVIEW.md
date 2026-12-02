# CreateBeGreat Platform (`cbg-hub`) — Phase Overview

> Last updated: 2026-12-02 · Phases 01–05: **Complete ✅** — all five platform phases are built; launch runs per [infra/RUNBOOK.md](infra/RUNBOOK.md)

## 1. What this repository is

`cbg-hub` is the backend platform, licensing engine, and staff control plane for **CreateBeGreat (CBG)**. It owns everything that is *CBG-wide* rather than *app-specific*:

- user accounts and the CBG identity system (one account across all CBG apps)
- subscriptions / entitlements
- device-locked offline licensing
- cryptographic **Creator Stamps** (authorship identity and signing)
- cloud sync, server-side AI / RAG / TTS
- the protected **Staff Admin Dashboard**

### Two-repo architecture

| Repo | Owns | Stack | Status |
|---|---|---|---|
| **Branch** (separate repo) | The creative app itself: editor, local-first story files (`.branch`), UI. Web at `branch.createbegreat.com`, later a Tauri v2 desktop build. | React / TypeScript / Vite | 11 phases complete, live behind Nginx |
| **`cbg-hub`** (this repo) | Identity, licensing, Creator Stamps, sync, AI gateway, staff admin. | Python (FastAPI) + Rust (`branch_core`) + PostgreSQL 16 + React (auth/admin) | Phases 01–05 complete ✅ |

The repos meet only at **versioned contracts**: the HTTP API (`/api/v1/*`), the signed lease token format, the Creator Stamp / `.branch` signature primitives, and the `branch://auth-callback` deep link. Branch never reaches into hub internals, and the hub never needs Branch source.

### Branch-first, hub-ready

Immediate focus is making **Branch** work on both web and (future) Tauri v2 desktop. We do **not** build a marketing site or placeholder shells for future apps yet. But every account is created through the CBG identity system from day one, so:

- Branch web can launch from the CBG Hub online.
- A freshly installed Branch desktop redirects to CBG Auth on first run.
- Future CBG creative apps register in `app_registry` and inherit accounts, licensing, and admin tooling with no migration of users.

## 2. Phase roadmap

| Phase | Status | Theme | Headline deliverables |
|---|---|---|---|
| **01** | **Complete ✅** (2026-12-01, tag `phase-01-complete`) → [phase-01-platform-core-licensing-and-admin.md](phase-01-platform-core-licensing-and-admin.md) | Platform Core, Minimal CBG Auth Gateway, Device-Locked Offline Licensing, Creator Stamps & Protected Staff Admin Dashboard | Monorepo + Docker Compose; PostgreSQL schema (+ `pgvector` enabled); Rust `branch_core` crate (Ed25519 keys, lease issue/verify, manifest signing primitives); sign-up/sign-in + desktop PKCE device-link; rolling offline license leases with seat limits; staff admin (freeze / lock out / revoke device / entitlements / immutable audit log) |
| **02** | **Complete ✅** (2026-12-01, tag `phase-02-complete`) → [phase-02-hybrid-sync-and-provenance.md](phase-02-hybrid-sync-and-provenance.md) | Hybrid Local-Folder + PostgreSQL Sync API & Signed vs. Work-for-Hire `.branch` Provenance | Sync API between the local story folder and PostgreSQL; per-user cloud quota enforcement; Creator-Stamp-signed `.branch` saves vs. unsigned work-for-hire saves; provenance verification; desktop (Tauri v2) integration of `branch_core_lib` |
| **03** | **Complete ✅** (2026-12-02, tag `phase-03-complete`) → [phase-03-ai-gateway-and-series-rag.md](phase-03-ai-gateway-and-series-rag.md) | Server-Side AI Gateway (`/api/v1/*`) & Full-Series Semantic RAG (`pgvector`) | All AI calls proxied through the hub (keys never in clients); entitlement-gated and metered; full-series embeddings in `pgvector` with semantic retrieval |
| **04** | **Complete ✅** (2026-12-02, tag `phase-04-complete`) → [phase-04-background-audits-voice-and-visuals.md](phase-04-background-audits-voice-and-visuals.md) | Background Showrunner Continuity Audits, Multi-Voice Neural TTS (`Kokoro-82M`) & Visual Studio | Background job runner for continuity audits across a series; multi-voice neural TTS; Visual Studio features |
| **05** | **Complete ✅** (2026-12-02, tag `phase-05-complete`; launch at deployment) → [phase-05-cbg-hub-billing-and-launch.md](phase-05-cbg-hub-billing-and-launch.md) | Full CreateBeGreat.com Multi-App Hub, Billing Webhooks & Public Launch | Public createbegreat.com hub for multiple apps; billing provider webhooks driving `subscription_status`; hardening and public launch |

Phase 01 is the foundation: later phases add endpoints and tables but **must not** need to change the identity, entitlement, lease, or audit contracts defined there.

## 3. Cross-phase invariants

These are decided once in Phase 01 and treated as frozen API surface afterwards.

1. **One identity.** Every person is one `users` row, created through CBG Auth. Apps never hold their own user tables.
2. **Server is the authority.** Entitlement (`account_status` × `subscription_status` × device status) is computed server-side. Clients enforce what the server tells them; client-side checks are deterrence, not security.
3. **Crypto lives in Rust.** Key generation, lease signing/verification, and provenance signing are in `branch_core_lib` (pure Rust, no I/O), shared by the Python API (via PyO3) and later the Tauri desktop app. No second implementation in another language.
4. **Staff is a separate realm.** Staff identities, sessions, and cookies are fully isolated from customer ones, and every staff mutation is written to the append-only audit log in the same transaction.
5. **Versioned wire formats.** Tokens and signed payloads carry a version and key id (`v`, `kid`) with domain-separated signatures, so keys and formats can rotate without breaking installed desktop apps.
6. **Stable status vocabulary.** `account_status`: `active | paused | frozen | locked_out`. `subscription_status`: `trial | active | past_due | canceled | comped`. Device `status`: `active | revoked`. Client-facing denial codes: `paused | frozen | locked_out | device_revoked`.
7. **Deterministic, offline-runnable tests.** Injected clock, fixed-seed test keys, no external network, in every phase's exit criteria.

## 4. Conventions for phase documents

- One spec per phase, named `phase-NN-<slug>.md`, at the repo root next to this file.
- Each spec has: goals / non-goals, design, testing & exit criteria, open decisions.
- A phase is **done** only when every exit criterion in its spec is checked and CI is green.
- Implementation does not begin until the spec is approved; open decisions are resolved (and recorded in the spec) before the affected work starts.
