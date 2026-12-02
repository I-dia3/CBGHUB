"""0004: background reviews (ai_jobs, sealed ai_results), speech cache, Phase 04 fair use.

ai_results and audio_cache are protected by the same owner-only row-level
security as the Phase 03 RAG tables. Result payloads and cached audio are
sealed with the user's vault key; nothing here holds plaintext.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

APP = "cbg_app"
RLS_TABLES = ("ai_results", "audio_cache")
OWNER_ONLY = "user_id = NULLIF(current_setting('cbg.user_id', true), '')::uuid"


def _ts(name, nullable=True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.add_column("projects", sa.Column("ai_background", sa.Boolean, nullable=False, server_default=sa.text("false")))
    for col in (
        sa.Column("characters", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("cache_hits", sa.Integer, nullable=False, server_default="0"),
        sa.Column("images", sa.Integer, nullable=False, server_default="0"),
    ):
        op.add_column("ai_usage", col)
    for col in (
        sa.Column("speech_tokens", sa.REAL),
        _ts("speech_refreshed_at"),
        sa.Column("image_tokens", sa.REAL),
        _ts("image_refreshed_at"),
    ):
        op.add_column("ai_buckets", col)

    op.create_table(
        "ai_jobs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("trigger", sa.Text, nullable=False),
        sa.Column("target_revision", sa.Integer, nullable=False),
        sa.Column("scope", JSONB, nullable=False),
        sa.Column("lenses", sa.ARRAY(sa.Text), nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        _ts("run_after", nullable=False),
        sa.Column("locked_by", sa.Text),
        _ts("locked_at"),
        sa.Column("error_code", sa.Text),
        sa.Column("results", sa.Integer, nullable=False, server_default="0"),
        _ts("created_at", nullable=False),
        _ts("finished_at"),
        sa.CheckConstraint("kind IN ('audit', 'summary')", name="ck_ai_jobs_kind"),
        sa.CheckConstraint("trigger IN ('auto', 'manual')", name="ck_ai_jobs_trigger"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed', 'superseded', 'deferred')", name="ck_ai_jobs_status"
        ),
    )
    op.create_index(
        "uq_ai_jobs_one_queued", "ai_jobs", ["project_id", "kind"], unique=True,
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index("ix_ai_jobs_claim", "ai_jobs", ["status", "run_after"])

    op.create_table(
        "ai_results",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", UUID(as_uuid=True)),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("fingerprint", sa.Text, nullable=False),
        sa.Column("evidence", sa.Text),
        sa.Column("payload_enc", sa.LargeBinary),
        sa.Column("vault_key_id", sa.Integer, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        _ts("created_at", nullable=False),
        _ts("delivered_at"),
        _ts("decided_at"),
        _ts("expires_at", nullable=False),
        sa.CheckConstraint("kind IN ('finding', 'proposal')", name="ck_ai_results_kind"),
        sa.CheckConstraint(
            "status IN ('pending', 'delivered', 'accepted', 'rejected', 'dismissed', 'intentional', 'superseded',"
            " 'expired')",
            name="ck_ai_results_status",
        ),
    )
    op.create_index("ix_ai_results_user_project_status", "ai_results", ["user_id", "project_id", "status"])

    op.create_table(
        "audio_cache",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cache_key", sa.LargeBinary, nullable=False),
        sa.Column("object_key", sa.Text, nullable=False),
        sa.Column("byte_size", sa.BigInteger, nullable=False),
        sa.Column("voice", sa.Text, nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="SET NULL")),
        _ts("created_at", nullable=False),
        _ts("last_used_at", nullable=False),
        sa.PrimaryKeyConstraint("user_id", "cache_key", name="pk_audio_cache"),
        sa.CheckConstraint("octet_length(cache_key) = 32", name="ck_audio_cache_key_len"),
    )
    op.create_index("ix_audio_cache_lru", "audio_cache", ["user_id", "last_used_at"])

    for table in RLS_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_owner ON {table} USING ({OWNER_ONLY}) WITH CHECK ({OWNER_ONLY})")
    for stmt in (
        f"GRANT SELECT, INSERT, UPDATE ON ai_jobs TO {APP}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ai_results, audio_cache TO {APP}",
    ):
        op.execute(stmt)


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_owner ON {table}")
    for table in ("audio_cache", "ai_results", "ai_jobs"):
        op.drop_table(table)
    for col in ("image_refreshed_at", "image_tokens", "speech_refreshed_at", "speech_tokens"):
        op.drop_column("ai_buckets", col)
    for col in ("images", "cache_hits", "characters"):
        op.drop_column("ai_usage", col)
    op.drop_column("projects", "ai_background")
