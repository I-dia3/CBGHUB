#!/bin/sh
# Restore drill (Phase 05 §6.2): restore the latest snapshot into a throwaway database
# and prove it is usable. Monthly in production, before launch, and in CI (pytest).
#
#   RESTIC_REPOSITORY, RESTIC_PASSWORD(_FILE)   the backup repository
#   DRILL_PG_ADMIN      libpq URL of a superuser on the maintenance db, e.g.
#                       postgresql://postgres:…@127.0.0.1:5432/postgres
#   DRILL_HOSTPORT      host:port of that server (for the app/owner URLs)
#   DRILL_OWNER_PASSWORD / DRILL_APP_PASSWORD   cbg_owner / cbg_app passwords on that server
#   SERVER_DIR          path of server/ (for alembic and the CLI), PYTHON (default python)
#   CBG_KEK and the other CBG_* secrets in the environment (vault-check decrypts a blob)
#   DRILL_DB            scratch database name (default cbg_drill); KEEP_DRILL_DB=1 keeps it
#
# Checks: dump restores; schema matches the migrations (alembic check); the audit
# chain verifies; row counts; one vault blob restored from the blob backup decrypts.
set -eu

: "${RESTIC_REPOSITORY:?}" "${DRILL_PG_ADMIN:?}" "${DRILL_HOSTPORT:?}" "${DRILL_OWNER_PASSWORD:?}" "${DRILL_APP_PASSWORD:?}"
: "${SERVER_DIR:?}"
PY="${PYTHON:-python}"
DB="${DRILL_DB:-cbg_drill}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

step() { echo "drill: $*"; }

step "fetch latest database snapshot"
restic dump latest cbg.dump --tag db > "$WORK/cbg.dump"
test -s "$WORK/cbg.dump"

step "create scratch database $DB"
psql "$DRILL_PG_ADMIN" -v ON_ERROR_STOP=1 -q -c "DROP DATABASE IF EXISTS $DB" -c "CREATE DATABASE $DB OWNER cbg_owner"
psql "$DRILL_PG_ADMIN" -v ON_ERROR_STOP=1 -q -c "GRANT CONNECT ON DATABASE $DB TO cbg_app"
ADMIN_DB_URL="$(printf '%s' "$DRILL_PG_ADMIN" | sed "s#/[^/?]*\(?.*\)\{0,1\}\$#/$DB#")"

step "restore"
pg_restore --exit-on-error -d "$ADMIN_DB_URL" "$WORK/cbg.dump"   # as superuser: owners and grants as in production

step "restore blobs"
restic restore latest --tag blobs --target "$WORK/restore" --quiet
ORIG="$(restic snapshots latest --tag blobs --json | "$PY" -c 'import json,sys; print(json.load(sys.stdin)[0]["paths"][0])')"
BLOBS="$WORK/restore$ORIG"

OWNER_URL="postgresql+asyncpg://cbg_owner:${DRILL_OWNER_PASSWORD}@${DRILL_HOSTPORT}/${DB}"
APP_URL="postgresql+asyncpg://cbg_app:${DRILL_APP_PASSWORD}@${DRILL_HOSTPORT}/${DB}"

step "schema matches migrations"
(cd "$SERVER_DIR" && MIGRATION_DATABASE_URL="$OWNER_URL" "$PY" -m alembic check)

step "audit chain"
(cd "$SERVER_DIR" && DATABASE_URL="$APP_URL" MIGRATION_DATABASE_URL="$OWNER_URL" "$PY" -m app.cli verify-audit-chain)

step "row counts"
psql "$ADMIN_DB_URL" -At -c "SELECT 'users=' || count(*) FROM users" \
  -c "SELECT 'projects=' || count(*) FROM projects" -c "SELECT 'blobs=' || count(*) FROM blobs" \
  -c "SELECT 'audit=' || count(*) FROM admin_audit_logs"

step "vault blob decrypts with the key"
(cd "$SERVER_DIR" && DATABASE_URL="$APP_URL" MIGRATION_DATABASE_URL="$OWNER_URL" CBG_BLOB_STORE=local \
  CBG_BLOB_DIR="$BLOBS" "$PY" -m app.cli vault-check)

if [ "${KEEP_DRILL_DB:-0}" != "1" ]; then
  psql "$DRILL_PG_ADMIN" -q -c "DROP DATABASE IF EXISTS $DB"
fi
echo "restore drill: PASS $(date -u +%Y-%m-%dT%H:%M:%SZ)"
