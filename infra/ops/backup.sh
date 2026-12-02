#!/bin/sh
# Nightly off-site backup (Phase 05 §6.2, D5-8): PostgreSQL dump + encrypted blob volume → restic.
#
#   RESTIC_REPOSITORY   e.g. s3:https://<endpoint>/<bucket>/cbg-hub   (another provider/region than the VPS)
#   RESTIC_PASSWORD_FILE (or RESTIC_PASSWORD), plus AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY for S3
#   BLOB_DIR            host path of the `blobs` volume (docker volume inspect cbg-hub_blobs)
#   PG_DUMP_CMD         default: dump from the running Compose postgres as cbg_owner
#   CBG_BACKUP_HOST     snapshot host tag (default cbg-hub)
#
# Content is already encrypted by the application (vault blobs, sealed results/audio);
# restic encrypts everything again in transit and at rest. Key material (CBG_KEK etc.)
# is NOT in these backups: keep it offline, separately (runbook §4).
set -eu

: "${RESTIC_REPOSITORY:?set RESTIC_REPOSITORY}"
: "${BLOB_DIR:?set BLOB_DIR}"
HOST_TAG="${CBG_BACKUP_HOST:-cbg-hub}"
PG_DUMP_CMD="${PG_DUMP_CMD:-docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml exec -T postgres pg_dump -U cbg_owner --format=custom cbg}"

restic cat config >/dev/null 2>&1 || restic init

echo "backup: database"
# shellcheck disable=SC2086
sh -c "$PG_DUMP_CMD" | restic backup --stdin --stdin-filename cbg.dump --tag db --host "$HOST_TAG" --quiet

echo "backup: blobs"
restic backup "$BLOB_DIR" --tag blobs --host "$HOST_TAG" --quiet

echo "backup: retention"
restic forget --host "$HOST_TAG" --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune --quiet

echo "backup: OK $(date -u +%Y-%m-%dT%H:%M:%SZ)"
