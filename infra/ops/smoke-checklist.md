# Deployment smoke checklist (Phase 05 §6.3)

Run after every production deployment, and in full before launch. Tick each item, note the
date and who ran it, and commit this file with the results.

**Run:** ____-__-__ · **By:** ________ · **Release:** `phase-__-complete` / commit `_______`

## 1. Automated (`smoke`)

```sh
# from the server or any machine; use the dedicated smoke-test account (never a real writer)
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml exec -T api \
  python -m app.cli check-config
printf '%s\n' "$SMOKE_PASSWORD" | docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml \
  exec -T api python -m app.cli smoke --site https://createbegreat.com --api https://api.createbegreat.com \
  --email smoke@createbegreat.com --password-stdin --tts-benchmark --image
```

- [ ] `check-config`: 0 failed (paste the table below)
- [ ] `smoke`: edge (landing CSP, legal pages, `/healthz`, HSTS, `/docs` `/openapi.json` `/__test__` hidden, app catalogue)
- [ ] `smoke`: account (sign in, entitled, sync quota, billing status)
- [ ] **Phase 04 deferred — Kokoro 2-stream benchmark:** both readers first audio < 1.5 s and ≥ 1.5× real time
      (record: reader 1 ____ s / ____×, reader 2 ____ s / ____×)
- [ ] **Phase 04 deferred — live image call** to the configured ZDR provider: one PNG, metadata stripped
      (provider: Fireworks / Together · ZDR confirmed in the provider console on ____-__-__)

```
(paste check-config and smoke output here)
```

## 2. Manual

### Edge
- [ ] TLS certificates valid on `createbegreat.com`, `api.`, `admin.`, `branch.`; auto-renew dry run passes (`certbot renew --dry-run`)
- [ ] `admin.createbegreat.com` refuses a request from outside the allowlist
- [ ] Security headers on the landing page and the Hub (CSP, HSTS, X-Frame-Options, Referrer-Policy)

### Accounts and licensing
- [ ] Sign up → verification email arrives (SMTP) → sign in → Hub shows "Free trial — ends …"
- [ ] Real Branch desktop: device link from the Hub flow, lease verifies offline, refresh works
- [ ] Hub → Devices → Unlink (password) → the desktop's next refresh is denied (`device_revoked`)

### Vault and AI
- [ ] Push and pull a project from the desktop; sign and verify provenance
- [ ] Hub: "Include in AI" toggles; the index builds (worker, real embeddings); `/assist` and `/consult` answer from the real upstream
- [ ] Background review end to end: turn on "Background reviews", complete a scene, wait for the review, results appear in Branch

### Billing (Stripe test mode first, then live)
- [ ] Checkout → webhook → Hub shows the plan as active; admin Billing tab shows the subscription and `applied` events
- [ ] Portal → cancel → stays active, "ends on …"; at period end (Stripe test clock) → `canceled` → sync read-only
- [ ] Failed payment (test card 4000 0000 0000 0341) → `past_due` → "access until …" → pay → active again
- [ ] A comped account is not changed by a subscription event
- [ ] `billing-reconcile` runs clean
- [ ] Live mode: one real subscription with a real card, refunded immediately

### Operations
- [ ] Last nightly backup succeeded (`systemctl status cbg-backup`, `restic snapshots`)
- [ ] Restore drill passed (`infra/ops/restore-drill.sh`): date ____-__-__
- [ ] Logs rotate (`docker inspect` log options); disk < 70 %, memory headroom with all 6 services up
- [ ] External uptime check on `https://api.createbegreat.com/healthz` alerts the ops address
