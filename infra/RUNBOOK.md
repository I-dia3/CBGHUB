# CBG Hub — production runbook (Phase 05 §6)

For the person deploying and operating `createbegreat.com` on the VPS. Follow it top to bottom for
a first deployment; sections 6–8 again for every release. Record each run in
[ops/smoke-checklist.md](ops/smoke-checklist.md).

Services (Docker Compose, 6): `postgres`, `api`, `nginx` (dev/E2E only — production uses the host
Nginx), `worker`, `embedder` (Qwen3-Embedding-0.6B, TEI; optional in production, where embeddings come
from Fireworks `qwen3-embedding-8b` under zero data retention, D3-3 as amended 2026-12-08), `tts` (Kokoro-82M). Static sites
(`/`, `/legal/*`, `/auth/*`, `/hub/*`, admin) are files under `/srv/cbg-hub/web`.

---

## 1. Server

- Ubuntu LTS, **8 vCPU / 16 GB RAM recommended** (minimum 4 vCPU / 8 GB with `CBG_TTS_CONCURRENCY=1`), 80 GB+ disk.
- Non-root `deploy` user in the `docker` group; SSH keys only (`PasswordAuthentication no`, `PermitRootLogin no`).
- `ufw default deny incoming; ufw allow 22,80,443/tcp; ufw enable`.
- `unattended-upgrades` on; `timedatectl set-ntp true`; swap = RAM if RAM < 16 GB.
- Docker Engine + Compose plugin from Docker's apt repository.
- Log rotation for containers (`/etc/docker/daemon.json`):
  `{"log-driver": "json-file", "log-opts": {"max-size": "20m", "max-file": "5"}}`.
- `restic`, `msmtp-mta` (or another MTA) for alert emails, `postgresql-client-16` (restore drill).

## 2. DNS and TLS

- A/AAAA records: `createbegreat.com`, `www.`, `api.`, `admin.` (and the existing `branch.`) → the VPS.
- Host Nginx: install the vhosts and snippets from `infra/nginx/host/` (see its README), then
  `certbot certonly --nginx` for each name; `certbot renew --dry-run`.
- Enable HSTS only after every name serves valid TLS (the vhosts already send it).
- **Admin allowlist:** edit `/etc/nginx/snippets/cbg-admin-allowlist.conf` to your office/VPN IPs.

## 3. Code and images

```sh
sudo mkdir -p /srv/cbg-hub && sudo chown deploy: /srv/cbg-hub
git clone https://github.com/I-dia3/CBGHUB /srv/cbg-hub && cd /srv/cbg-hub
git checkout phase-05-complete            # always deploy a tag
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml build api
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml pull tts postgres   # + embedder only for the local-embedder profile
# static sites
(cd web && npm ci && npm run build)
sudo rsync -a --delete web/site/dist/ /srv/cbg-hub/web/site/
sudo rsync -a --delete web/auth/dist/ /srv/cbg-hub/web/auth/
sudo rsync -a --delete web/admin/dist/ /srv/cbg-hub/web/admin/
```

## 4. Secrets and configuration

```sh
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml run --rm api python -m app.cli gen-secrets
```

Put the output in `/srv/cbg-hub/.env` (mode 600) with everything else from `.env.example`:
`CBG_ENV=prod`, database passwords, SMTP, the LLM provider and key, `CBG_HUB_PUBLIC_URL=https://createbegreat.com/hub`,
`CBG_API_PUBLIC_URL=https://api.createbegreat.com`, Stripe (§7), images (§8 of the smoke checklist), and the
hosted embedder (`CBG_EMBED_BASE_URL`, `CBG_EMBED_MODEL`, `CBG_EMBED_MODEL_ID`, `CBG_EMBED_SEND_DIMENSIONS=true`,
`CBG_EMBED_ZDR_ATTESTED=true` once you have confirmed the provider's zero data retention; see `.env.example`).
Compose reads `${...}` from `infra/.env`: `ln -s ../.env infra/.env` once, or pass `--env-file .env` every time.
Write empty values as `KEY=` with any comment on its own line: Compose reads a comment after an empty value as the value.

**Switching the embedding model** (a new `CBG_EMBED_MODEL_ID`): indexed chunks reference `embedding_models`, and the
API only reads that table, so register the new id as the one active row yourself, as the owner, before or right
after changing `.env`. `check-config` fails while the configured id is not the active row.

```sh
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml exec -T postgres \
  psql -U cbg_owner -d cbg -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
UPDATE embedding_models SET status = 'retired' WHERE status = 'active';
INSERT INTO embedding_models (id, dims, status) VALUES ('qwen3-embed-8b@1024', 1024, 'active');
COMMIT;
SQL
```

Chunks under the retired id are no longer searched; each project's index is rebuilt under the new id by its next
index job.

> **Back up the key material offline, separately from the data backups:** `CBG_KEK` (+ `CBG_KEK_ID`),
> `CBG_LICENSE_SIGNING_KEY`, `CBG_STAMP_AUTHORITY_KEY`, `CBG_JWT_SECRET_*`, `CBG_STAFF_TOTP_KEY` — in a
> password manager **and** a sealed offline copy. **Losing `CBG_KEK` makes every vault and Creator
> Stamp key unreadable; backups cannot help.**

The API refuses to start in `prod` with an unsafe configuration (missing or dev secrets, http origins,
fake providers, test Stripe keys, images without ZDR attestation, …).

## 5. Database and first start

```sh
C="docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml"
$C up -d postgres
$C run --rm api alembic upgrade head
$C up -d api worker tts                             # self-hosted embeddings: --profile local-embedder up -d embedder
$C exec api python -m app.cli check-config          # must show 0 failed
$C exec api python -m app.cli create-super-admin --email you@createbegreat.com --name "Your Name"
$C exec api python -m app.cli verify-audit-chain     # record the head hash in your ops log
```

## 6. Releases

1. `git fetch --tags && git checkout <new tag>`; read the phase spec's close-out notes.
2. Backup now: `sudo systemctl start cbg-backup` and confirm success.
3. Build images and static sites (§3).
4. `$C run --rm api alembic upgrade head`, then `$C up -d api worker`.
5. `$C exec api python -m app.cli check-config`, then the smoke test (§8).
6. **Rollback:** `git checkout <previous tag>`, rebuild, `alembic downgrade <previous head>` **only** if
   the release notes say the downgrade is safe — otherwise restore the pre-release snapshot (§9).

## 7. Stripe

1. **Test mode first.** Products and Prices: Writer and Series, monthly and annual. Put the price ids
   in `CBG_BILLING_PLANS` (`key|price_id|quota|seats|label`, see `.env.example`).
2. Customer Portal: allow plan switches between the four prices, payment-method updates, invoice
   history, and cancellation **at period end**.
3. Tax: enable Stripe Tax and set `CBG_STRIPE_AUTOMATIC_TAX=true` (D5-9).
4. Webhook endpoint `https://api.createbegreat.com/api/v1/billing/webhooks/stripe` with events:
   `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`, `customer.deleted`.
   Copy its signing secret to `CBG_STRIPE_WEBHOOK_SECRET`; pin the endpoint's API version in
   `CBG_STRIPE_API_VERSION`.
5. A **restricted** API key (`rk_live_…`) with write access to Checkout Sessions, Customer Portal
   Sessions and Customers, and read access to Subscriptions and Account → `CBG_STRIPE_SECRET_KEY`.
6. `CBG_BILLING_ENABLED=true`; restart `api`; `check-config`; run the billing items of the smoke checklist
   in test mode, then switch to live keys and repeat with one real card (refund it).
7. Webhook secret rotation: set the new secret in Stripe, put the old one in
   `CBG_STRIPE_WEBHOOK_SECRET_PREVIOUS`, the new one in `CBG_STRIPE_WEBHOOK_SECRET`, restart, then
   clear `_PREVIOUS` a day later.

## 8. Scheduled jobs and monitoring

```sh
sudo cp infra/ops/systemd/*.service infra/ops/systemd/*.timer /etc/systemd/system/
sudo install -m 600 /dev/null /etc/cbg-hub/backup.env   # RESTIC_REPOSITORY, RESTIC_PASSWORD_FILE, AWS_*, BLOB_DIR
sudo install -m 600 /dev/null /etc/cbg-hub/alert.env    # OPS_EMAIL=ops@createbegreat.com
sudo systemctl daemon-reload
sudo systemctl enable --now cbg-backup.timer cbg-billing-reconcile.timer
```

- `BLOB_DIR` = `docker volume inspect cbg-hub_blobs --format '{{ .Mountpoint }}'`.
- The restic repository lives at **another provider or region** than the VPS (D5-8). Keep its
  password with the key material (§4).
- Monitoring (D5-14): Docker health checks; the alert unit emails the ops address when a timer fails;
  add an external uptime check on `https://api.createbegreat.com/healthz` and a disk/memory alert
  (e.g. a cron running `df`/`free` thresholds through `mail`).
- Smoke test: [ops/smoke-checklist.md](ops/smoke-checklist.md) after every release.

## 9. Backups and restore

- Nightly: PostgreSQL custom-format dump (as `cbg_owner`) and the `blobs` volume → restic, kept
  7 daily / 4 weekly / 6 monthly.
- **Restore drill — monthly and before launch** (also runs in CI):

  ```sh
  export RESTIC_REPOSITORY=… RESTIC_PASSWORD_FILE=… DRILL_PG_ADMIN=postgresql://postgres:…@127.0.0.1:55432/postgres \
         DRILL_HOSTPORT=127.0.0.1:55432 DRILL_OWNER_PASSWORD=… DRILL_APP_PASSWORD=… SERVER_DIR=/srv/cbg-hub/server
  set -a; . /srv/cbg-hub/.env; set +a      # CBG_KEK for the vault check
  sh infra/ops/restore-drill.sh            # → "restore drill: PASS"
  ```

  It restores into a throwaway database, runs `alembic check`, verifies the audit chain, prints row
  counts and decrypts one restored vault blob. Record the date in the smoke checklist.
- **Real restore:** stop `api` and `worker`; restore the dump into a fresh `cbg` database
  (`pg_restore` as the superuser) and the blob volume (`restic restore latest --tag blobs`);
  `alembic check`; `verify-audit-chain`; start the services; run the smoke test.

## 10. Launch gates (spec §6.4)

- [ ] Smoke checklist complete, including the Phase 04 Kokoro benchmark and the live image call
- [ ] Restore drill passed on the production backups
- [ ] Legal pages reviewed by counsel (Terms §8 completed, processors' names confirmed) and the
      "Draft pending legal review" notices removed
- [ ] `support@createbegreat.com` monitored
- [ ] Stripe in live mode, one real transaction refunded
- [ ] Rollback plan ready: previous tag noted, pre-release snapshot id noted
