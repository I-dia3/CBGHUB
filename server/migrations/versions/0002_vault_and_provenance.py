"""0002: cloud vault, revisions, blobs, Creator Stamp key history, signature registry.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

APP = "cbg_app"


def _pk():
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=True, default_now=False):
    kw = {"server_default": sa.func.now()} if default_now else {}
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, **kw)


def upgrade() -> None:
    op.create_table(
        "creator_stamp_keys",
        _pk(),
        sa.Column(
            "stamp_id", UUID(as_uuid=True), sa.ForeignKey("creator_stamps.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("key_number", sa.Integer, nullable=False),
        sa.Column("public_key", sa.LargeBinary, nullable=False),
        sa.Column("encrypted_private_key", sa.LargeBinary, nullable=False),
        sa.Column("key_envelope", JSONB, nullable=False),
        sa.Column("certificate", sa.Text),
        sa.Column("status", sa.Text, nullable=False),
        _ts("valid_from", nullable=False),
        _ts("retired_at"),
        _ts("compromised_at"),
        sa.Column("compromise_reason", sa.Text),
        _ts("created_at", nullable=False, default_now=True),
        sa.UniqueConstraint("stamp_id", "key_number", name="uq_creator_stamp_keys_stamp_number"),
        sa.CheckConstraint("status IN ('active', 'retired', 'compromised')", name="ck_creator_stamp_keys_status"),
        sa.CheckConstraint("key_number >= 1", name="ck_creator_stamp_keys_number"),
        sa.CheckConstraint("octet_length(public_key) = 32", name="ck_creator_stamp_keys_public_key_len"),
    )
    op.create_index(
        "uq_creator_stamp_keys_one_active",
        "creator_stamp_keys",
        ["stamp_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "vault_keys",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key_id", sa.Integer, primary_key=True),
        sa.Column("wrapped_key", sa.LargeBinary, nullable=False),
        sa.Column("key_envelope", JSONB, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        _ts("created_at", nullable=False),
        _ts("retired_at"),
        sa.CheckConstraint("status IN ('active', 'retired')", name="ck_vault_keys_status"),
    )
    op.create_index(
        "uq_vault_keys_one_active", "vault_keys", ["user_id"], unique=True, postgresql_where=sa.text("status = 'active'")
    )

    op.create_table(
        "projects",
        _pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("app_id", sa.Text, sa.ForeignKey("app_registry.app_id"), nullable=False),
        sa.Column("project_key", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("story_count", sa.Integer, nullable=False),
        sa.Column("title_enc", sa.LargeBinary, nullable=False),
        sa.Column("format_version", sa.Integer),
        sa.Column("schema_version", sa.Integer),
        sa.Column("app_version", sa.Text),
        sa.Column("last_save_id", sa.Text),
        sa.Column("head_revision", sa.Integer, nullable=False, server_default="0"),
        sa.Column("head_root", sa.LargeBinary),
        sa.Column("total_bytes", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        _ts("deleted_at"),
        sa.UniqueConstraint("user_id", "app_id", "project_key", name="uq_projects_user_app_key"),
        sa.CheckConstraint("kind IN ('story', 'universe')", name="ck_projects_kind"),
        sa.CheckConstraint("status IN ('active', 'deleted')", name="ck_projects_status"),
        sa.CheckConstraint("story_count >= 1", name="ck_projects_story_count"),
        sa.CheckConstraint("head_revision >= 0", name="ck_projects_head_revision"),
    )
    op.create_index(
        "ix_projects_user_active", "projects", ["user_id"], postgresql_where=sa.text("status = 'active'")
    )

    op.create_table(
        "project_revisions",
        _pk(),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("parent_revision", sa.Integer, nullable=False),
        sa.Column("root_hash", sa.LargeBinary, nullable=False),
        sa.Column("tree_blob", sa.LargeBinary, nullable=False),
        sa.Column("entry_count", sa.Integer, nullable=False),
        sa.Column("total_bytes", sa.BigInteger, nullable=False),
        sa.Column("story_count", sa.Integer, nullable=False),
        sa.Column("save_id", sa.Text),
        sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False),
        sa.Column("device_id", UUID(as_uuid=True)),
        sa.Column("via", sa.Text, nullable=False),
        _ts("client_saved_at"),
        _ts("created_at", nullable=False),
        sa.UniqueConstraint("project_id", "revision", name="uq_project_revisions_number"),
        sa.UniqueConstraint("project_id", "idempotency_key", name="uq_project_revisions_idempotency"),
        sa.CheckConstraint("via IN ('device', 'web')", name="ck_project_revisions_via"),
        sa.CheckConstraint("octet_length(root_hash) = 32", name="ck_project_revisions_root_len"),
    )

    op.create_table(
        "project_entries",
        sa.Column(
            "project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("path", sa.Text, primary_key=True),
        sa.Column("blob_hash", sa.LargeBinary, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
    )

    op.create_table(
        "project_records",
        sa.Column(
            "project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("source_path", sa.Text, primary_key=True),
        sa.Column("table_name", sa.Text, primary_key=True),
        sa.Column("record_key", sa.Text, primary_key=True),
        sa.Column("fingerprint", sa.LargeBinary, nullable=False),
        sa.Column("updated_revision", sa.Integer, nullable=False),
    )

    op.create_table(
        "blobs",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("content_hash", sa.LargeBinary, primary_key=True),
        sa.Column("object_key", sa.Text, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
        sa.Column("stored_size", sa.BigInteger, nullable=False),
        sa.Column("vault_key_id", sa.Integer, nullable=False),
        _ts("created_at", nullable=False),
        sa.CheckConstraint("octet_length(content_hash) = 32", name="ck_blobs_hash_len"),
    )

    op.create_table(
        "provenance_signatures",
        _pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("creator_stamp_id", sa.Text, nullable=False),
        sa.Column("stamp_key", sa.Integer, nullable=False),
        sa.Column("manifest_sha256", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("archive_hash", sa.LargeBinary, nullable=False),
        _ts("signed_at", nullable=False),
        sa.Column("project_id", UUID(as_uuid=True)),
        sa.Column("revision", sa.Integer),
        sa.Column("device_id", UUID(as_uuid=True)),
        sa.Column("via", sa.Text, nullable=False),
        _ts("created_at", nullable=False, default_now=True),
        sa.CheckConstraint("via IN ('device', 'web', 'revision')", name="ck_provenance_signatures_via"),
    )
    op.create_index("ix_provenance_signatures_user_id", "provenance_signatures", ["user_id"])

    # --- integrity triggers ------------------------------------------------------
    op.execute(
        """
        CREATE FUNCTION cbg_no_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION '% is immutable: % rejected', TG_TABLE_NAME, TG_OP;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER project_revisions_no_update BEFORE UPDATE ON project_revisions "
        "FOR EACH ROW EXECUTE FUNCTION cbg_no_update()"
    )
    op.execute(
        "CREATE TRIGGER provenance_signatures_append_only BEFORE UPDATE OR DELETE ON provenance_signatures "
        "FOR EACH ROW EXECUTE FUNCTION cbg_no_update()"
    )
    op.execute(
        "CREATE TRIGGER provenance_signatures_no_truncate BEFORE TRUNCATE ON provenance_signatures "
        "FOR EACH STATEMENT EXECUTE FUNCTION cbg_no_update()"
    )
    op.execute(
        """
        CREATE FUNCTION cbg_stamp_keys_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'creator_stamp_keys rows cannot be deleted';
          END IF;
          IF NEW.id IS DISTINCT FROM OLD.id
             OR NEW.stamp_id IS DISTINCT FROM OLD.stamp_id
             OR NEW.key_number IS DISTINCT FROM OLD.key_number
             OR NEW.public_key IS DISTINCT FROM OLD.public_key
             OR NEW.encrypted_private_key IS DISTINCT FROM OLD.encrypted_private_key
             OR NEW.valid_from IS DISTINCT FROM OLD.valid_from
             OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'creator_stamp_keys: key material is immutable';
          END IF;
          IF OLD.certificate IS NOT NULL AND NEW.certificate IS DISTINCT FROM OLD.certificate THEN
            RAISE EXCEPTION 'creator_stamp_keys: certificate is write-once';
          END IF;
          IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
               (OLD.status = 'active' AND NEW.status IN ('retired', 'compromised'))
            OR (OLD.status = 'retired' AND NEW.status = 'compromised')) THEN
            RAISE EXCEPTION 'creator_stamp_keys: invalid status transition % -> %', OLD.status, NEW.status;
          END IF;
          IF OLD.compromised_at IS NOT NULL AND NEW.compromised_at IS DISTINCT FROM OLD.compromised_at THEN
            RAISE EXCEPTION 'creator_stamp_keys: compromise time is write-once';
          END IF;
          RETURN NEW;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER creator_stamp_keys_guard BEFORE UPDATE OR DELETE ON creator_stamp_keys "
        "FOR EACH ROW EXECUTE FUNCTION cbg_stamp_keys_guard()"
    )

    # --- audit category for provenance events -----------------------------------
    op.drop_constraint("ck_admin_audit_logs_category", "admin_audit_logs", type_="check")
    op.create_check_constraint(
        "ck_admin_audit_logs_category",
        "admin_audit_logs",
        "category IN ('auth', 'account', 'device', 'entitlement', 'staff', 'system', 'provenance')",
    )

    # --- key 1 backfill: every Phase 01 stamp's genesis key ---------------------
    # Certificates are issued by the app (it holds the Stamp Authority key) on
    # first use; migrations never see secrets.
    op.execute(
        """
        INSERT INTO creator_stamp_keys
          (stamp_id, key_number, public_key, encrypted_private_key, key_envelope, status, valid_from)
        SELECT id, 1, public_key, encrypted_private_key, key_envelope, 'active', created_at
        FROM creator_stamps
        """
    )

    # --- least-privilege grants ----------------------------------------------------
    for stmt in (
        f"GRANT SELECT, INSERT, UPDATE ON creator_stamp_keys, vault_keys TO {APP}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON projects, project_entries, project_records, blobs TO {APP}",
        f"GRANT SELECT, INSERT, DELETE ON project_revisions TO {APP}",
        f"GRANT SELECT, INSERT ON provenance_signatures TO {APP}",
    ):
        op.execute(stmt)


def downgrade() -> None:
    op.drop_constraint("ck_admin_audit_logs_category", "admin_audit_logs", type_="check")
    # NOT VALID: the audit log is append-only, so existing 'provenance' rows are
    # kept as history; only rows written after the downgrade are constrained.
    op.execute(
        "ALTER TABLE admin_audit_logs ADD CONSTRAINT ck_admin_audit_logs_category "
        "CHECK (category IN ('auth', 'account', 'device', 'entitlement', 'staff', 'system')) NOT VALID"
    )
    for table in (
        "provenance_signatures",
        "blobs",
        "project_records",
        "project_entries",
        "project_revisions",
        "projects",
        "vault_keys",
        "creator_stamp_keys",
    ):
        op.drop_table(table)
    op.execute("DROP FUNCTION IF EXISTS cbg_stamp_keys_guard()")
    op.execute("DROP FUNCTION IF EXISTS cbg_no_update()")
