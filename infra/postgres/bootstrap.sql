-- Cluster bootstrap, run once as a SUPERUSER (docker init, CI, or a DBA).
-- psql -v owner_pw=... -v app_pw=... -v db=cbg -f bootstrap.sql
--
--   cbg_owner  owns the database/schema and runs migrations (DDL). NOT a superuser.
--   cbg_app    what the API connects as: DML only, per-table grants in migration 0001.
\set ON_ERROR_STOP on
CREATE ROLE cbg_owner LOGIN PASSWORD :'owner_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
CREATE ROLE cbg_app   LOGIN PASSWORD :'app_pw'   NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
ALTER DATABASE :"db" OWNER TO cbg_owner;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"db" TO cbg_owner;
GRANT CONNECT ON DATABASE :"db" TO cbg_app;
\connect :"db"
-- Extensions need superuser for pgvector; migration 0001 re-asserts them with IF NOT EXISTS.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO cbg_app;
