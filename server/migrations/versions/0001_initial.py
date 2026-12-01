"""0001: extensions, core schema, immutability triggers, role grants, seed.

Revision ID: 0001
Revises:
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from app.db.models import CITEXT

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

APP_ROLE = "cbg_app"


def _pk():
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=True, default_now=False):
    kw = {"server_default": sa.func.now()} if default_now else {}
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, **kw)


def upgrade() -> None:
    # pgvector is enabled now (no table uses it yet) so Phase 03 needs no infra change.
    for ext in ("vector", "citext", "pgcrypto"):
        op.execute(f"CREATE EXTENSION IF NOT EXISTS {ext}")

    op.create_table(
        "app_registry",
        sa.Column("app_id", sa.Text, primary_key=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("allowed_redirect_uris", ARRAY(sa.Text), nullable=False),
        sa.Column("lease_ttl_days", sa.Integer, nullable=False, server_default="14"),
        _ts("created_at", nullable=False, default_now=True),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="ck_app_registry_status"),
        sa.CheckConstraint("lease_ttl_days BETWEEN 14 AND 30", name="ck_app_registry_lease_ttl_days"),
    )

    op.create_table(
        "users",
        _pk(),
        sa.Column("email", CITEXT(), nullable=False, unique=True),
        _ts("email_verified_at"),
        sa.Column("password_hash", sa.Text),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("account_status", sa.Text, nullable=False, server_default="active"),
        sa.Column("subscription_status", sa.Text, nullable=False, server_default="trial"),
        _ts("trial_ends_at"),
        _ts("past_due_since"),
        sa.Column("story_cloud_quota", sa.Integer, nullable=False, server_default="3"),
        sa.Column("device_seat_limit", sa.Integer, nullable=False, server_default="2"),
        sa.Column("session_epoch", sa.Integer, nullable=False, server_default="0"),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("failed_login_count", sa.Integer, nullable=False, server_default="0"),
        _ts("login_throttle_until"),
        _ts("created_at", nullable=False, default_now=True),
        _ts("updated_at", nullable=False, default_now=True),
        _ts("last_login_at"),
        sa.CheckConstraint(
            "account_status IN ('active', 'paused', 'frozen', 'locked_out')", name="ck_users_account_status"
        ),
        sa.CheckConstraint(
            "subscription_status IN ('trial', 'active', 'past_due', 'canceled', 'comped')",
            name="ck_users_subscription_status",
        ),
        sa.CheckConstraint("device_seat_limit >= 0", name="ck_users_device_seat_limit"),
        sa.CheckConstraint("story_cloud_quota >= 0", name="ck_users_story_cloud_quota"),
    )

    op.create_table(
        "oauth_identities",
        _pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("provider_subject", sa.Text, nullable=False),
        sa.Column("email", CITEXT()),
        _ts("created_at", nullable=False, default_now=True),
        sa.UniqueConstraint("provider", "provider_subject", name="uq_oauth_identities_provider_subject"),
        sa.CheckConstraint("provider IN ('google', 'github')", name="ck_oauth_identities_provider"),
    )
    op.create_index("ix_oauth_identities_user_id", "oauth_identities", ["user_id"])

    op.create_table(
        "auth_sessions",
        _pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("refresh_token_hash", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("prev_refresh_token_hash", sa.LargeBinary),
        _ts("created_at", nullable=False),
        _ts("last_used_at", nullable=False),
        _ts("expires_at", nullable=False),
        _ts("revoked_at"),
        sa.Column("ip", sa.Text),
        sa.Column("user_agent", sa.Text),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_index("ix_auth_sessions_prev_refresh_token_hash", "auth_sessions", ["prev_refresh_token_hash"])

    op.create_table(
        "device_auth_codes",
        _pk(),
        sa.Column("code_hash", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("app_id", sa.Text, sa.ForeignKey("app_registry.app_id"), nullable=False),
        sa.Column("code_challenge", sa.Text, nullable=False),
        sa.Column("device_id_hash", sa.Text, nullable=False),
        sa.Column("device_name", sa.Text, nullable=False),
        sa.Column("platform", sa.Text, nullable=False),
        sa.Column("redirect_uri", sa.Text, nullable=False),
        _ts("created_at", nullable=False),
        _ts("expires_at", nullable=False),
        _ts("consumed_at"),
        sa.CheckConstraint("platform IN ('windows', 'macos', 'linux')", name="ck_device_auth_codes_platform"),
    )
    op.create_index("ix_device_auth_codes_user_id", "device_auth_codes", ["user_id"])

    op.create_table(
        "email_tokens",
        _pk(),
        sa.Column("token_hash", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.Text, nullable=False),
        _ts("created_at", nullable=False),
        _ts("expires_at", nullable=False),
        _ts("consumed_at"),
        sa.CheckConstraint("purpose IN ('verify_email', 'reset_password')", name="ck_email_tokens_purpose"),
    )
    op.create_index("ix_email_tokens_user_id", "email_tokens", ["user_id"])

    op.create_table(
        "creator_stamps",
        _pk(),
        sa.Column("creator_stamp_id", sa.Text, nullable=False, unique=True),
        sa.Column(
            "user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, unique=True
        ),
        sa.Column("public_key", sa.LargeBinary, nullable=False),
        sa.Column("encrypted_private_key", sa.LargeBinary, nullable=False),
        sa.Column("key_envelope", JSONB, nullable=False),
        sa.Column("pen_name", sa.Text, nullable=False),
        _ts("created_at", nullable=False, default_now=True),
        sa.CheckConstraint("octet_length(public_key) = 32", name="ck_creator_stamps_public_key_len"),
        sa.CheckConstraint(
            "creator_stamp_id ~ '^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$'", name="ck_creator_stamps_id_format"
        ),
    )

    op.create_table(
        "licensed_devices",
        _pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("app_id", sa.Text, sa.ForeignKey("app_registry.app_id"), nullable=False),
        sa.Column("device_id_hash", sa.Text, nullable=False),
        sa.Column("device_name", sa.Text, nullable=False),
        sa.Column("platform", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("device_token_hash", sa.LargeBinary, unique=True),
        sa.Column("prev_device_token_hash", sa.LargeBinary),
        _ts("device_token_rotated_at"),
        _ts("activated_at", nullable=False),
        _ts("last_seen_at"),
        _ts("lease_expires_at"),
        _ts("revoked_at"),
        sa.UniqueConstraint("user_id", "app_id", "device_id_hash", name="uq_licensed_devices_user_app_device"),
        sa.CheckConstraint("device_id_hash ~ '^[0-9a-f]{64}$'", name="ck_licensed_devices_device_id_hash"),
        sa.CheckConstraint("platform IN ('windows', 'macos', 'linux')", name="ck_licensed_devices_platform"),
        sa.CheckConstraint("status IN ('active', 'revoked')", name="ck_licensed_devices_status"),
    )
    op.create_index(
        "ix_licensed_devices_active_seats",
        "licensed_devices",
        ["user_id", "app_id"],
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index("ix_licensed_devices_prev_device_token_hash", "licensed_devices", ["prev_device_token_hash"])

    op.create_table(
        "staff_users",
        _pk(),
        sa.Column("email", CITEXT(), nullable=False, unique=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("password_hash", sa.Text, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("totp_secret_enc", sa.LargeBinary),
        sa.Column("totp_last_step", sa.BigInteger),
        _ts("mfa_enrolled_at"),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("failed_login_count", sa.Integer, nullable=False, server_default="0"),
        _ts("login_throttle_until"),
        _ts("last_login_at"),
        _ts("created_at", nullable=False, default_now=True),
        sa.CheckConstraint("role IN ('super_admin', 'support', 'billing')", name="ck_staff_users_role"),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="ck_staff_users_status"),
    )

    op.create_table(
        "staff_sessions",
        _pk(),
        sa.Column("staff_id", UUID(as_uuid=True), sa.ForeignKey("staff_users.id"), nullable=False),
        sa.Column("token_hash", sa.LargeBinary, nullable=False, unique=True),
        _ts("created_at", nullable=False),
        _ts("last_seen_at", nullable=False),
        _ts("expires_at", nullable=False),
        _ts("revoked_at"),
        sa.Column("ip", sa.Text),
        sa.Column("user_agent", sa.Text),
    )
    op.create_index("ix_staff_sessions_staff_id", "staff_sessions", ["staff_id"])

    op.create_table(
        "admin_audit_logs",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        _ts("occurred_at", nullable=False),
        sa.Column("staff_id", UUID(as_uuid=True), sa.ForeignKey("staff_users.id")),
        sa.Column("actor_email", sa.Text, nullable=False),
        sa.Column("actor_role", sa.Text),
        sa.Column("category", sa.Text, nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("target_type", sa.Text),
        sa.Column("target_user_id", UUID(as_uuid=True)),
        sa.Column("target_device_id", UUID(as_uuid=True)),
        sa.Column("target_staff_id", UUID(as_uuid=True)),
        sa.Column("reason", sa.Text),
        sa.Column("before_state", JSONB),
        sa.Column("after_state", JSONB),
        sa.Column("ip", sa.Text),
        sa.Column("user_agent", sa.Text),
        sa.Column("request_id", sa.Text),
        sa.Column("prev_hash", sa.LargeBinary, nullable=False),
        sa.Column("entry_hash", sa.LargeBinary, nullable=False, unique=True),
        sa.CheckConstraint(
            "category IN ('auth', 'account', 'device', 'entitlement', 'staff', 'system')",
            name="ck_admin_audit_logs_category",
        ),
        sa.CheckConstraint("category = 'auth' OR length(btrim(reason)) >= 10", name="ck_admin_audit_logs_reason"),
        sa.CheckConstraint("octet_length(entry_hash) = 32", name="ck_admin_audit_logs_entry_hash_len"),
    )
    for col in ("target_user_id", "target_device_id", "staff_id", "occurred_at"):
        op.create_index(f"ix_admin_audit_logs_{col}", "admin_audit_logs", [col])

    # --- immutability (spec §2.4, §2.7) -------------------------------------
    # One statement per execute: asyncpg runs prepared statements singly.
    op.execute(
        """
        CREATE FUNCTION cbg_audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'admin_audit_logs is append-only: % rejected', TG_OP;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER admin_audit_logs_no_update_delete BEFORE UPDATE OR DELETE ON admin_audit_logs "
        "FOR EACH ROW EXECUTE FUNCTION cbg_audit_log_append_only()"
    )
    op.execute(
        "CREATE TRIGGER admin_audit_logs_no_truncate BEFORE TRUNCATE ON admin_audit_logs "
        "FOR EACH STATEMENT EXECUTE FUNCTION cbg_audit_log_append_only()"
    )
    op.execute(
        """
        CREATE FUNCTION cbg_creator_stamps_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'creator_stamps rows cannot be deleted';
          END IF;
          IF NEW.id IS DISTINCT FROM OLD.id
             OR NEW.creator_stamp_id IS DISTINCT FROM OLD.creator_stamp_id
             OR NEW.user_id IS DISTINCT FROM OLD.user_id
             OR NEW.public_key IS DISTINCT FROM OLD.public_key
             OR NEW.encrypted_private_key IS DISTINCT FROM OLD.encrypted_private_key
             OR NEW.key_envelope IS DISTINCT FROM OLD.key_envelope
             OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'creator_stamps is immutable except pen_name';
          END IF;
          RETURN NEW;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER creator_stamps_immutable BEFORE UPDATE OR DELETE ON creator_stamps "
        "FOR EACH ROW EXECUTE FUNCTION cbg_creator_stamps_guard()"
    )

    # --- least-privilege grants for the API role ------------------------------
    op.execute(
        f"""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
            CREATE ROLE {APP_ROLE} NOLOGIN;
          END IF;
        END $$
        """
    )
    for stmt in (
        f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP_ROLE}",
        f"GRANT SELECT ON app_registry TO {APP_ROLE}",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON users, oauth_identities, auth_sessions, "
        f"device_auth_codes, email_tokens, licensed_devices, staff_sessions TO {APP_ROLE}",
        f"GRANT SELECT, INSERT, UPDATE ON staff_users TO {APP_ROLE}",  # staff are never deleted
        f"GRANT SELECT, INSERT ON creator_stamps TO {APP_ROLE}",
        f"GRANT UPDATE (pen_name) ON creator_stamps TO {APP_ROLE}",  # the only mutable stamp column
        f"GRANT SELECT, INSERT ON admin_audit_logs TO {APP_ROLE}",  # append-only
        f"GRANT USAGE ON SEQUENCE admin_audit_logs_id_seq TO {APP_ROLE}",
    ):
        op.execute(stmt)

    op.execute(
        "INSERT INTO app_registry (app_id, display_name, status, allowed_redirect_uris, lease_ttl_days) "
        "VALUES ('branch', 'Branch', 'active', ARRAY['branch://auth-callback'], 14)"
    )


def downgrade() -> None:
    for table in (
        "admin_audit_logs",
        "staff_sessions",
        "staff_users",
        "licensed_devices",
        "creator_stamps",
        "email_tokens",
        "device_auth_codes",
        "auth_sessions",
        "oauth_identities",
        "users",
        "app_registry",
    ):
        op.drop_table(table)
    op.execute("DROP FUNCTION IF EXISTS cbg_audit_log_append_only()")
    op.execute("DROP FUNCTION IF EXISTS cbg_creator_stamps_guard()")
    # Extensions and roles are cluster-level prerequisites (infra/postgres/bootstrap.sql); kept.
