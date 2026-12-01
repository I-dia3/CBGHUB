#!/bin/sh
# Docker init hook: runs once on first start, as the image superuser.
set -eu
psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v owner_pw="$CBG_OWNER_PASSWORD" -v app_pw="$CBG_APP_PASSWORD" -v db="$POSTGRES_DB" \
  -f /cbg-bootstrap/bootstrap.sql
