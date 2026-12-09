# Phase 05 — CreateBeGreat.com Creators' Hub, Billing Webhooks & Public Launch

**Status:** Complete ✅ 2026-12-02 — code exit criteria met (§9.4); the launch itself runs at deployment (§6, §12 N14); implementation notes in §12
**Date:** 2026-12-02
**Builds on:** Phase 01 (identity, `evaluate()` entitlement, device leases and seats, staff RBAC, audit chain), Phase 02 (vault, quota, paused = read-only sync), Phase 03 (AI gateway, ZDR upstream), Phase 04 (`phase-04-complete`: background reviews, Kokoro read-aloud, Visual Studio).
**Scope in one line:** The public front door and signed-in Creators' Hub at `createbegreat.com`, Stripe subscriptions that drive the existing entitlement fields automatically, and everything needed to deploy, back up, verify and launch the platform on the VPS.

---

## 0. Goals, non-goals, principles

### Goals

1. **Front door:** a fast, static public landing page at `createbegreat.com` that explains, plainly, what CBG and Branch promise: local-first ownership, cryptographic Creator Stamps, and a zero-training IP Charter. It ends in open sign-up.
2. **Creators' Hub:** after sign-in, one dashboard. It has an app launcher driven by `app_registry` (Branch live, future tools as "Coming soon"), the account overview (plan, cloud stories, Creator Stamp and key rotation, devices, AI settings) and billing.
3. **Billing on autopilot:** Stripe Checkout, the Customer Portal and signed, idempotent webhooks set `subscription_status`, `story_cloud_quota` and `device_seat_limit`. Phase 01 license refresh and Phase 02's read-only rule react with no new enforcement code. Staff `comped` accounts are never touched by billing.
4. **Launch readiness:** a production runbook, a start-up configuration check, encrypted off-site backups with a tested restore, and a deployment smoke test. The smoke test includes the Phase 04 items deferred to deployment: the Kokoro 2-stream benchmark and the first live image-provider call.
5. **Offline tests:** signed test Stripe payloads and a stubbed Stripe API. No live network in CI.

### Non-goals (deferred)

| Deferred | Why / to |
|---|---|
| Usage-based or AI-metered billing, add-on packs, coupons beyond what the Portal offers | Later; plans are flat tiers |
| Team / organisation accounts, seat sharing between users | Later |
| Native mobile apps, app store billing | Later |
| A second CBG app's own product work | Its own phase; this one only makes room for it in `app_registry` |
| Marketing CMS, blog, analytics trackers | Not planned (privacy, D5-11) |
| Paid overage for AI | Phase 03 fair use stays invisible and unmetered |

### Principles

1. **Billing sets facts; `evaluate()` decides.** Webhooks only write the Phase 01 fields (`subscription_status`, `past_due_since`, plan limits). Every gate (leases, sync, AI) keeps using the one entitlement function.
2. **Staff intent wins.** `comped` and staff limit overrides are never overwritten by a webhook (D5-5).
3. **Never lose a writer's work over money.** Losing a plan or dropping a tier can never delete or lock existing data: over-quota cloud projects stay readable and writable, and only new ones are blocked. A lapse makes sync read-only (Phase 02), never destructive.
4. **Signed or ignored.** Webhooks are accepted only with a valid `Stripe-Signature`, processed once, and order-safe.
5. **No surprises at launch.** Production refuses to start with an unsafe configuration, and the launch checklist must be completed and recorded.

---

## 1. Architecture

```
 createbegreat.com (host Nginx, TLS)
   ├─ /            public landing page (static HTML/CSS, no JS required, no third-party requests)
   ├─ /legal/*     Terms, Privacy, IP Charter, processors (static)
   ├─ /auth/*      Phase 01 gateway SPA (sign-up/in, device link)          ─┐ one SPA
   └─ /hub/*       Creators' Hub (dashboard, apps, account, billing)        ─┘ (web/auth grows into it)
 api.createbegreat.com
   ├─ /api/v1/apps                      public app catalogue (from app_registry)
   ├─ /api/v1/billing/{plans,checkout,portal,subscription}
   ├─ /api/v1/billing/webhooks/stripe   signed webhooks → billing service → users.* fields
   └─ /api/v1/me/devices/{id}/unlink    device self-service (D5-6)
 Stripe (Checkout, Customer Portal, Billing)  ←→  StripeClient (httpx; stub in tests)
 admin.createbegreat.com: + Billing tab (plan, Stripe ids, recent events: ids and types only)
```

No new Compose service. The landing page and Hub are static assets served by the host Nginx, like `/auth` today.

---

## 2. Public landing page & Creators' Hub

### 2.1 Landing page (`createbegreat.com/`)

- **Static and fast:** pre-rendered HTML and CSS from `web/site` (Vite build), with no client-side framework required and no fonts, scripts, pixels or analytics from third parties. Strict CSP. It works with JavaScript off.
- **Content:** a hero with one sentence and **Start free** (→ `/auth/sign-up`), then three pillars:
  - **Your work stays yours:** local-first files, cloud sync is optional and encrypted.
  - **Proof you made it:** Creator Stamps, signed `.branch` files, offline verification.
  - **Never used to train AI:** the IP Charter.

  These are followed by Branch (screens, what it does), plans and prices (from `/api/v1/billing/plans` at build time, D5-2), FAQ and footer legal links.
- **IP Charter** (`/legal/ip-charter`): plain-language commitments that match what is built:
  - no training on writer content, by us or our processors (Phase 03 D3-1 ZDR, Phase 04 D4-9);
  - prose is never stored in clear outside the encrypted vault;
  - AI outputs are proposals the writer accepts or rejects;
  - export and delete at any time;
  - processors are named.

  It links to Terms, Privacy and Processors (Fireworks, Together, OpenRouter (ZDR), Stripe, the email provider, the object store if used). The copy is drafted here; **legal review is a launch gate** (§6.4).
- **SEO basics:** titles, meta descriptions, Open Graph image, `sitemap.xml`, `robots.txt` (`/hub` and `/auth` are `noindex`).

### 2.2 Creators' Hub (`createbegreat.com/hub`)

The existing gateway SPA grows into the Hub (D5-1): `/auth/*` keeps the sign-in flows, and `/hub/*` is the signed-in area (`/auth/account` redirects to `/hub`).

| Section | Content |
|---|---|
| **Apps** | A launcher from `GET /api/v1/apps`: **Branch** (live, opens `branch.createbegreat.com`, shows entitlement state) and "Coming soon" cards for registry entries with `availability = coming_soon`. Hidden apps are not listed. |
| **Account** | Name, email (verify, change), password, plan state ("Trial — ends 14 Jan", "Payment issue — access until 21 Jan"), Creator Stamp id and signing keys with rotation (Phase 02). |
| **Cloud & AI** | Cloud stories used / quota, per-project "Include in AI" and "Background reviews" (Phases 03–04). |
| **Devices** | Linked devices (name, platform, last seen) and **Unlink** (D5-6). |
| **Billing** | Current plan, renewal or cancel date, **Choose a plan** (Checkout), **Manage billing** (Customer Portal), invoices via the Portal. |

`app_registry` gains presentation fields (migration `0005`):

```
app_registry  + tagline text, launch_url text, icon text (static asset key), sort_order int,
                availability text CHECK (live | coming_soon | hidden) DEFAULT 'hidden'
```

`GET /api/v1/apps` is public (no auth), cacheable and lists `live` and `coming_soon` apps only. Seed: `branch` = live.

### 2.3 Device self-service (D5-6)

- `POST /api/v1/me/devices/{id}/unlink` with `{password}`, from the Hub only (cookie + CSRF + Origin), with the reason "unlinked by owner".
- It reuses the Phase 01 revoke path: the device is `revoked` (terminal for that machine, as Phase 01 defined), its seat is freed, and the event is audited (actor `customer:<id>`). The device's next lease refresh gets the signed `device_revoked` denial.
- **Anti seat-cycling:** at most **2 unlinks per 30 days** per user per app. Beyond that → `429 unlink_limit` ("Contact support to free another seat"). Staff revokes don't count.
- **Honest limit:** a device that stays offline keeps working until its current lease expires (≤ 14 days, the Phase 01 offline design). The Hub says so.

---

## 3. Billing & subscriptions (Stripe)

### 3.1 Plans

Plans are configuration, not code (D5-2):

```
CBG_BILLING_PLANS = plan_key|stripe_price_id|story_cloud_quota|device_seat_limit|label, …
  e.g. writer|price_…|3|2|Writer · series|price_…|10|3|Series
```

Monthly and annual prices for the same tier are two plan keys with the same limits. Taxes are handled by Stripe Tax if enabled (D5-9).

### 3.2 Flows

| Flow | How |
|---|---|
| **Checkout** | `POST /api/v1/billing/checkout {plan}`: create (or reuse) the Stripe Customer, then a Checkout Session (`mode=subscription`, `client_reference_id = user id`, `metadata.cbg_user_id`, success → `/hub/billing?done=1`, cancel → `/hub/billing`). Returns `{url}`. Only verified-email users; never for `comped` users. |
| **Portal** | `POST /api/v1/billing/portal` → Customer Portal session URL (change plan, payment method, cancel, invoices). |
| **Status** | `GET /api/v1/billing/subscription` → plan, status, period end, cancel-at-period-end. No card data ever reaches CBG. |
| **Webhooks** | `POST /api/v1/billing/webhooks/stripe`: raw body, `Stripe-Signature` (v1 HMAC-SHA256, 5-minute tolerance, current and previous secret during rotation). No cookies or CSRF; a separate, generous Nginx rate zone. |

### 3.3 Events handled

`checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`, `customer.deleted`. Everything else is acknowledged (`200`) and recorded as `ignored`.

- **Idempotent:** `billing_events.stripe_event_id` is unique. A replay is `200` with no effect.
- **Order-safe:** each subscription stores the `created` time of the last applied event. An older event is recorded as `stale` and not applied (D5-4).
- **Linking a user:** by `metadata.cbg_user_id` / `client_reference_id` at checkout, then by the stored Stripe customer id. Unknown customers are recorded as `unmatched` and shown to staff.
- **Stored:** ids, event type, status and timestamps only. Payloads are not stored; customer emails and names stay in Stripe.

### 3.4 State machine (Stripe subscription → CBG fields)

```
                       checkout completed / sub active
   trial ─────────────────────────────────────────────────► active ◄──────────────┐
     │ trial_ends_at passes (CBG trial, no card; D5-3)          │ invoice.payment_failed │ invoice.paid
     ▼                                                          ▼                        │
 (evaluate → paused: subscription_ended)                    past_due ───────────────────┘
                                                               │  past_due_since set once; 7-day grace (Phase 01)
              sub deleted / canceled at period end / unpaid     ▼
   active ──────────────────────────────────────────────►  canceled  (evaluate → paused, read-only sync)
   comped  ── never changed by billing (events recorded, not applied) ──
```

| Stripe `subscription.status` | CBG `subscription_status` | Other fields |
|---|---|---|
| `trialing` (only if Stripe trials are used, D5-3) | `trial` | `trial_ends_at = trial_end` |
| `active` | `active` | `past_due_since = NULL`; plan limits from the price |
| `past_due` | `past_due` | `past_due_since` = first failure, kept until paid (grace = `CBG_PAST_DUE_GRACE_DAYS`, 7) |
| `unpaid` | `past_due` (grace runs out → paused by `evaluate`) | — |
| `canceled`, `incomplete_expired` | `canceled` | limits back to free defaults (D5-7) |
| `incomplete` | unchanged | (first payment not completed) |
| `paused` (Stripe trial ended without card) | `canceled` | — |
| `cancel_at_period_end = true` | stays `active` until the period ends (Phase 01 §2) | the Hub shows "Ends on …" |

- **`comped`:** if the user's status is `comped`, events are recorded with status `skipped_comped` and nothing changes. Staff can switch a user back to billing-managed (an audited action).
- **Account status** (`paused/frozen/locked_out`, staff) is never changed by billing.
- **Plan limits:** `story_cloud_quota` and `device_seat_limit` follow the plan unless staff set an override (`*_override` columns, D5-5). Lowering limits never deletes or locks data (principle 3):
  - **cloud projects** over the quota stay fully usable, but no new cloud projects can be made;
  - **devices** over the limit keep their leases, but new activations are refused until the count is under the limit (unlink in the Hub, or staff).
- **Effects:** Phase 01 leases pick up the new state on the next refresh (≤ 14 days offline, as designed). Phase 02 sync and Phase 03/04 AI gates re-run `evaluate()` on every request, so they react immediately.
- Every applied change writes a Phase 01 audit entry (category `entitlement`, actor `system:stripe`, before → after, Stripe event id).

### 3.5 Schema (migration `0005`)

```
billing_customers  user_id PK FK→users, stripe_customer_id text UNIQUE, created_at
subscriptions      id text PK (Stripe sub id), user_id FK, plan_key text, status text, current_period_end,
                   cancel_at_period_end bool, last_event_created timestamptz, updated_at
billing_events     stripe_event_id text PK, type text, user_id NULL, status applied|ignored|stale|skipped_comped|
                   unmatched|failed, created timestamptz (Stripe), received_at, processed_at, error_code
users              + story_cloud_quota_override int NULL, device_seat_limit_override int NULL
device_unlinks     id, user_id, device_id, app_id, created_at              -- the 2 / 30 days window
app_registry       + tagline, launch_url, icon, sort_order, availability (§2.2)
```

Staff RBAC: the `billing` role sees the Billing tab and can comp/uncomp (as in Phase 01). `support` sees status only. Nobody can see or change card data (Stripe holds it).

---

## 4. Security & privacy

| Concern | Design |
|---|---|
| Webhook forgery and replay | Signature with a 5-min tolerance, unique event id, ordering guard, raw-body verification before parsing |
| Secrets | `CBG_STRIPE_SECRET_KEY` (restricted key: Checkout, Portal, Customers, Subscriptions read), `CBG_STRIPE_WEBHOOK_SECRET` (+ `_PREVIOUS` for rotation). The prod guard requires them when billing is on, refuses `sk_test_` keys in prod, and refuses test keys mixed with live. |
| Card data | Never touches CBG (Checkout and Portal are Stripe-hosted) |
| PII minimisation | Stripe ids only in CBG tables; no payloads stored |
| Landing page | No third-party requests, strict CSP, essential cookies only (D5-11) |
| Unlink abuse | Password plus a rate window; audited |
| Open redirects | Checkout and Portal return URLs are built server-side from `CBG_HUB_PUBLIC_URL` |

---

## 5. Rust

No Rust changes are expected. The Phase 01 lease and entitlement contract is unchanged.

---

## 6. Production deployment & launch readiness

### 6.1 Runbook (`infra/RUNBOOK.md`)

1. **Server:** Ubuntu LTS, a non-root deploy user, SSH keys only, `ufw` (22/80/443), unattended upgrades, Docker Engine and Compose plugin, swap if RAM < 16 GB, time sync.
2. **DNS and TLS:** `createbegreat.com`, `api.`, `admin.` (and the existing `branch.`) via the host Nginx; Certbot certificates and auto-renew; the vhosts from `infra/nginx/host/`; HSTS once verified.
3. **Admin allowlist:** restrict `admin.createbegreat.com` to known IPs or a VPN (`admin-allowlist.conf`).
4. **Secrets:** generate with `python -m app.cli gen-secrets`. Store an offline copy of `CBG_KEK`, the license, stamp-authority and device keys in a password manager or sealed backup. **Losing `CBG_KEK` makes every vault and stamp key unreadable.**
5. **Configuration check:** `python -m app.cli check-config` (new) validates everything the prod guard checks, plus:
   - reachability of Postgres, the blob store, `embedder` and `tts`, the LLM upstream (a models call) and Stripe (an account call);
   - that the webhook endpoint secret is set and the image ZDR attestation is present if images are on.

   It prints a pass/fail table with no secrets.
6. **Database and services:** `alembic upgrade head`; `docker compose … up -d postgres api worker embedder tts`; `create-super-admin`; `verify-audit-chain`.
7. **Stripe:** create Products and Prices (test mode first), configure the Portal (allowed plan switches and cancellation at period end), add the webhook endpoint for the §3.3 events, and set its secret.
8. **Smoke test (§6.3)**, then switch Stripe to live keys and run the billing checks again with a real card refunded immediately.

### 6.2 Backups (`infra/ops/`)

- **What:** nightly `pg_dump -Fc` (as `cbg_owner`) and the encrypted blob volume (`blobs`, audio cache included). Both are already encrypted at the application level for content; the dump is encrypted again in transit and at rest.
- **How (D5-8):** `restic` to an S3-compatible bucket (another provider or region than the VPS). Retention: 7 daily, 4 weekly, 6 monthly. A `systemd` timer runs it, and a failure emails the ops address.
- **Restore drill** (`infra/ops/restore-drill.sh`, monthly and before launch): restore the latest snapshot into a throwaway Compose project, run `alembic check`, `verify-audit-chain`, row counts, and decrypt one sampled vault blob with the KEK. It prints pass/fail and records the date in the runbook.
- **Key material** is backed up separately and offline (never in the same bucket as the data).

### 6.3 Deployment smoke test (`infra/ops/smoke-checklist.md` + `python -m app.cli smoke`)

The automated `smoke` command uses a dedicated smoke-test account and cleans up after itself. The manual items are ticked in the checklist file and committed.

| Area | Check |
|---|---|
| Edge | TLS valid on all hosts; HSTS, CSP and security headers; `/docs` absent in prod; `/__test__` 404; admin not reachable outside the allowlist |
| Accounts | Sign-up → verification email arrives (SMTP) → sign-in → Hub shows the trial |
| Licensing | Real Branch desktop: device link, lease verifies offline, refresh; unlink from the Hub → the next refresh is denied |
| Vault | Push and pull a project; sign and verify provenance; Hub "Include in AI" toggles |
| AI (Phase 03) | `/assist` and `/consult` against the real upstream; index built by the worker with real embeddings |
| **Phase 04 deferred** | **Kokoro 2-stream benchmark:** first audio < 1.5 s, ≥ 1.5× real time with 2 concurrent readers (recorded). **Live image call** to the configured ZDR provider (Fireworks or Together): one PNG, metadata stripped. Background review end-to-end. |
| Billing | Test mode: Checkout → webhook → `active` → Portal cancel → stays active until period end → `canceled` (Stripe test clock) → paused, read-only sync. Failed payment → `past_due` → grace → recovery on `invoice.paid`. Comped user unaffected. |
| Ops | Backup ran; restore drill passed; logs rotate; disk and memory headroom |

### 6.4 Launch gates

The checklist, the restore drill and the Phase 04 benchmark have all passed; legal pages are reviewed (Terms, Privacy, IP Charter, processors); support email monitored; Stripe live mode; and a rollback plan exists (previous image tags plus a database snapshot from before the migration).

---

## 7. Staff admin additions

- **Billing tab** (`billing` and `super_admin` roles):
  - plan, status, period end and cancel flag;
  - Stripe customer and subscription ids (linking to the Stripe dashboard);
  - the last 20 billing events (type, status, time; no payloads);
  - comp/uncomp, and set or clear limit overrides (audited).
- **Unmatched events** list (super_admin) for reconciliation.
- **App registry** (super_admin): edit `tagline`, `availability` and `sort_order` (audited).

---

## 8. Contract with the Branch repo

- Branch web keeps sending users to `createbegreat.com/auth/sign-in` and now links "Account" to `/hub`.
- Branch shows plan state from the existing `GET /api/v1/me` entitlement (unchanged contract), with a "Manage plan" link to `/hub/billing`.
- No new Branch data formats in this phase.

---

## 9. Testing & exit criteria

All suites are offline and deterministic:
- Stripe webhooks use **signed test payloads** built in tests with a test webhook secret (real v1 signature scheme).
- The Stripe API is reached through `StripeClient` with an `httpx.MockTransport` stub (recorded Checkout, Portal, Customer and Subscription responses). The E2E stack uses `CBG_BILLING_PROVIDER=fake`, whose "checkout" is a local test page that posts a signed webhook.
- The socket guard stays on.

### 9.1 Python (`pytest`)
- **Webhooks:**
  - signature valid, invalid, expired, previous secret during rotation, and missing (400);
  - replay is a no-op; an out-of-order event is `stale`; an unknown customer is `unmatched`; unhandled types are `ignored`.
- **State machine:** every row of §3.4, including `cancel_at_period_end`, `past_due` grace (via `evaluate()`), recovery, and `incomplete` ignored. **Comped is never changed.** Account status is never changed. Overrides survive plan changes.
- **Effects:**
  - license refresh issues the denial after `canceled`; sync goes read-only; AI gates deny;
  - lowering limits keeps existing projects and devices working and blocks new ones;
  - audit entries are written with `system:stripe`.
- **Checkout and Portal:** stubbed sessions; comped and unverified users refused; return URLs fixed; a session is never created for another user.
- **Unlink:** password required; 2 per 30 days, then 429; the seat is freed; the next refresh is denied; audited; staff revokes are not counted.
- **Apps:** `/api/v1/apps` lists live and coming-soon apps only; it is public; registry edits are audited.
- **Config:** the prod guard covers Stripe keys (test vs live), the webhook secret and `check-config` output with no secrets.
- **Privacy:** no Stripe payload, card or email from Stripe is stored or logged.
- Migration `0005` up/down/check; OpenAPI snapshot; all Phase 01–04 suites stay green.

### 9.2 Playwright
- **Landing page:** renders without JavaScript; no third-party requests; links to sign-up and legal pages; plans shown.
- **Hub:** app launcher (Branch live, coming-soon cards), account overview, devices with unlink (password, limit message), Cloud & AI toggles.
- **Billing (fake provider):** choose plan → fake checkout → webhook → Hub shows Active; Manage billing → fake portal cancel → "Ends on …".
- **Admin:** Billing tab by role (billing yes, support status only); comp blocks billing changes.

### 9.3 Ops scripts
`check-config` and `smoke` unit-tested against the test stack. `restore-drill.sh` runs in CI against the test Postgres (dump → restore → `alembic check` → audit chain).

### 9.4 Exit criteria — Phase 05 is DONE when
- [x] Landing page, legal pages and the Creators' Hub (apps, account, cloud & AI, devices, billing) are live in the test stack and pass Playwright.
- [x] Stripe Checkout, Portal and signed, idempotent, order-safe webhooks drive `subscription_status` and plan limits through the §3.4 state machine; comped and staff overrides are never overwritten; effects flow through `evaluate()`.
- [x] Device self-service unlink works with password, a 2-per-30-days limit and auditing.
- [x] Runbook, `check-config`, backup and restore drill, and the smoke checklist exist and are tested; the restore drill runs in CI.
- [x] Rust, pytest, Playwright and CI are green and offline (CI-identical local runs, including CI's database-port configuration; GitHub CI runs when `main` is pushed after review); docs and `.env.example` are updated; decisions are resolved and recorded.
- [ ] **Launch** (after the code exit; open until deployment, §12 N14): the smoke checklist (including the Phase 04 Kokoro benchmark and live image call) and the launch gates (§6.4) are completed on the VPS and recorded.

---

## 10. Decisions (all recommendations approved 2026-12-02)

| # | Decision | Recommendation |
|---|---|---|
| D5-1 | Hub location | Grow the existing gateway SPA: `/auth/*` for sign-in flows, `/hub/*` for the signed-in area; `/auth/account` redirects. One SPA, one cookie scope, no new host. |
| D5-2 | Plans and prices | **Your call (business).** The mechanism is config (`CBG_BILLING_PLANS`, monthly + annual). Suggested shape: **Writer** (3 cloud stories, 2 devices) and **Series** (10 cloud stories, 3 devices). Prices to be set by you in Stripe. |
| D5-3 | Trial | Keep the **CBG trial** (14 days, no card, already in Phase 01); Checkout starts a paid subscription with no Stripe trial. |
| D5-4 | Event handling | Use the event's own subscription object with an **ordering guard** (`created` per subscription); no re-fetch from Stripe during webhook processing (simpler and offline-testable). `check-config` and a nightly reconcile job (`cli billing-reconcile`) compare against Stripe. |
| D5-5 | Staff vs billing | `comped` = fully staff-managed (billing never applies). For billing-managed users, staff use **override columns** for quota and seats, which survive plan changes. |
| D5-6 | Device self-service unlink | **Yes**, with password confirmation, **2 per 30 days** per app, auditing, and an honest note about offline leases (≤ 14 days). |
| D5-7 | Free tier after cancel | After `canceled`: entitlement is paused (read-only sync, no AI, leases denied at refresh), and limits fall back to the defaults (3 stories / 2 devices) without touching existing data. No separate "free plan". |
| D5-8 | Backups | `restic` to an S3-compatible bucket at another provider or region, nightly, 7/4/6 retention, monthly restore drill; key material backed up offline, separately. |
| D5-9 | Taxes | Enable **Stripe Tax** (automatic tax on Checkout) if you sell to the EU/UK; otherwise off. **Your call.** |
| D5-10 | Stripe integration | Plain `httpx` `StripeClient` (Checkout, Portal, Customers, Subscriptions) with our own signature verification. No Stripe SDK dependency; easy to stub. |
| D5-11 | Landing-page privacy | No analytics or third-party assets; essential cookies only (so no consent banner); strict CSP. |
| D5-12 | Landing-page build | A static `web/site` (Vite, pre-rendered HTML/CSS, no runtime JS needed), deployed with the other SPAs to `/srv/cbg-hub/web`. |
| D5-13 | Legal copy | I draft Terms, Privacy, IP Charter and Processors from what is built; **legal review by you or counsel is a launch gate**. |
| D5-14 | Monitoring at launch | Docker health checks, log rotation, disk/memory alerts by email, an external uptime check on `/healthz` (any provider you choose). No APM. |

---

## 11. Milestones

1. **M1** Migration `0005`, `StripeClient` + signature verification, plans config, prod guard.
2. **M2** Webhook processing (idempotency, ordering, state machine, comped/overrides, audit) and effects through `evaluate()`.
3. **M3** Checkout / Portal / subscription endpoints; `/api/v1/apps`; device unlink.
4. **M4** Hub (`/hub/*`): apps, account, cloud & AI, devices, billing.
5. **M5** Landing page + legal pages (`web/site`), CSP, SEO basics.
6. **M6** Admin Billing tab, unmatched events, app registry editing.
7. **M7** Ops: `check-config`, `smoke`, `billing-reconcile`, backup + restore drill scripts, runbook, nginx (webhook zone, site/hub routes), `.env.example`, CI.
8. **M8** Exit-criteria walkthrough, tag `phase-05-complete`; then the launch checklist on the VPS.

---

## 12. Implementation notes (recorded at close-out)

Where the build resolved an ambiguity or refined the text above. None changes a Phase 01–04 contract
(the gateway's `/auth/account` page moved to `/hub`, with a redirect, as D5-1 decided).

| # | Topic | What was built, and why |
|---|---|---|
| N1 | Hub routing | The gateway app now routes without a basename: `/auth/*` (sign-in, sign-up, device link, email and password flows) and `/hub`, `/hub/:section` (one dashboard page; sections scroll into view, so `/hub/billing` works as the Stripe return URL). `/auth/account` redirects to `/hub`; the Phase 01 E2E URL assertions were updated accordingly. |
| N2 | Plans on the landing page | Rendered at build time from `web/site/plans.json` instead of calling `/api/v1/billing/plans` during the build, so site builds stay offline and deterministic; a pytest keeps the file equal to the API's plan limits. Prices are not shown (they live in Stripe and appear at checkout). |
| N3 | Webhooks | v1 signature over the raw body (current and previous secret, 5-minute tolerance, timestamps from the injected clock). Each event id is inserted first (`ON CONFLICT DO NOTHING`), so a replay is a no-op. The ordering guard is per subscription (`last_event_created`). The user's facts follow the **governing** subscription (the latest live one), so an old canceled subscription can never cancel a newer live one. `invoice.payment_failed` / `invoice.paid` update the stored subscription and re-apply; `past_due_since` keeps the first failure until paid. `customer.deleted` removes the customer link. |
| N4 | Staff intent | Staff edits of `story_cloud_quota` / `device_seat_limit` (Phase 01 entitlement edit) now also set the override columns, which billing never changes. New admin actions: **clear overrides** (back to plan limits) and **make billing-managed** (ends `comped`; with no subscription the account becomes `canceled`). Both audited. |
| N5 | Checkout refusals | `409 billing_not_needed` (comped), `403 email_not_verified`, `409 already_subscribed` (use the Portal), `409 no_billing_account` (Portal before any checkout), `503 billing_unavailable` (billing off or Stripe unreachable — no Stripe detail or key in the body or logs). |
| N6 | Billing off by default | `CBG_BILLING_ENABLED=false` until Stripe is configured. When on in prod: a live key (`sk_live_`/`rk_live_`), a `whsec_` webhook secret, real price ids and an https Hub URL are required, and the fake provider is refused. Stripe Tax is a flag (`CBG_STRIPE_AUTOMATIC_TAX`, adds `customer_update[address]=auto`). |
| N7 | Fake provider | `CBG_BILLING_PROVIDER=fake` (tests, E2E): Checkout and Portal are test-hook pages whose buttons post **signed** webhooks through the real verification and handler, so the E2E flow exercises the production path. |
| N8 | Device unlink | Reuses the Phase 01 revoke semantics (terminal for that machine, seat freed, signed `device_revoked` at the next refresh); audited as `customer:<id>`. The limit is per user per app over a rolling 30 days; staff revokes don't count; `429 unlink_limit` carries `retry_after`. |
| N9 | Ops commands | `check-config` reads the schema version through the owner connection (the app role correctly has no access to `alembic_version`). `smoke` runs edge, account, the Phase 04 two-reader speech benchmark (WAV durations measured, unique text so the cache never answers) and the live image check; tests run it against the in-process app. `vault-check` decrypts one restored blob for the drill. |
| N10 | Restore drill | Restores as the superuser so owners and grants are exactly as in production; checks `alembic check`, the audit chain, row counts and a vault blob decrypt. The toolbox gains `postgresql-client-16` (Debian bookworm ships 15, which cannot dump a 16 server) and `restic`; CI installs both, so the drill runs in every CI build. `alembic.ini` gained `path_separator = os`. |
| N11 | Privileges | `cbg_app` gains `UPDATE` on `app_registry` for the audited catalogue edit (the privilege test was updated). |
| N12 | Admin scope | The Billing tab (all roles that can read users; actions for `billing`/`super_admin`) shipped with UI. The unmatched-events list and app-registry editing shipped as audited **API endpoints** (`GET /admin/v1/billing/unmatched`, `PATCH /admin/v1/apps/{id}`), without dashboard screens. |
| N13 | Legal drafts | Terms, Privacy, IP Charter and Processors are drafted from what is built, with a visible "Draft pending legal review" notice; Terms §8 (liability, governing law) and the email and hosting providers' names are placeholders. Removing them is a launch gate. |
| N14 | Launch not yet run | Everything the VPS needs is in the repo (runbook, `check-config`, `smoke`, backup and drill scripts, systemd units, checklist), but the launch itself — the smoke checklist on the VPS (including the Phase 04 Kokoro benchmark and the first live image call), legal review and Stripe live mode — happens at deployment. The last §9.4 criterion stays open until then. |
| N15 | CI follow-up (after `phase-05-complete`) | The first CI run of the tag failed before pytest: `apt-get install postgresql-client-16` exited 100 (package not found) on the current `ubuntu-latest` image, so the restore drill and the rest of the server suite did not run. CI now installs the client from PostgreSQL's own apt repository (`postgresql-common` + `apt.postgresql.org.sh`), still pinned to 16 to match the server, and puts `/usr/lib/postgresql/16/bin` first on `PATH` so a newer preinstalled `pg_dump` can't be picked. CI-only change on `main`; the published tag stays at `692b811`. |

**Amendment (9 Dec 2026): Processors.** Together AI was never contracted and is removed from the Processors page. Fireworks AI covers Assistant responses, search embeddings and the opt-in image descriptions a creator requests; Kokoro read-aloud runs on CreateBeGreat servers.
