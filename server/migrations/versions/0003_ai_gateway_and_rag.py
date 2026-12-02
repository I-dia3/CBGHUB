"""0003: AI gateway and full-series RAG (pgvector), index jobs, fair use, kill switches.

Zero stored plaintext: rag_chunks holds vectors, UTF-16 offsets and SHA-256s
only. rag_sources / rag_chunks are protected by row-level security keyed on
the transaction-local setting ``cbg.user_id`` (cbg_app is not the owner, so
RLS applies to it; without the setting it sees nothing).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

from app.db.models import HalfVec

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

APP = "cbg_app"
RLS_TABLES = ("rag_sources", "rag_chunks")
# NULLIF: after a SET LOCAL ends, current_setting(..., true) is '' (not NULL) on that connection.
OWNER_ONLY = "user_id = NULLIF(current_setting('cbg.user_id', true), '')::uuid"


def _ts(name, nullable=True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.add_column("projects", sa.Column("ai_index", sa.Boolean, nullable=False, server_default=sa.text("true")))
    op.add_column("app_registry", sa.Column("ai_enabled", sa.Boolean, nullable=False, server_default=sa.text("true")))

    op.create_table(
        "embedding_models",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("dims", sa.Integer, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('active', 'retired')", name="ck_embedding_models_status"),
    )
    op.execute("INSERT INTO embedding_models (id, dims, status) VALUES ('qwen3-embed-0.6b@1024', 1024, 'active')")
    op.create_index(
        "uq_embedding_models_one_active", "embedding_models", ["status"], unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "rag_sources",
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_key", sa.Text, nullable=False),
        sa.Column("model_id", sa.Text, sa.ForeignKey("embedding_models.id"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("story_id", sa.Text),
        sa.Column("chapter_id", sa.Text),
        sa.Column("scene_id", sa.Text),
        sa.Column("table_name", sa.Text),
        sa.Column("record_key", sa.Text),
        sa.Column("content_key", sa.LargeBinary, nullable=False),
        sa.Column("indexed_revision", sa.Integer, nullable=False),
        sa.Column("chunk_count", sa.Integer, nullable=False),
        _ts("updated_at", nullable=False),
        sa.PrimaryKeyConstraint("project_id", "source_key", "model_id", name="pk_rag_sources"),
        sa.CheckConstraint("kind IN ('scene', 'record')", name="ck_rag_sources_kind"),
    )
    op.create_index("ix_rag_sources_user_project", "rag_sources", ["user_id", "project_id"])

    op.create_table(
        "rag_chunks",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_key", sa.Text, nullable=False),
        sa.Column("model_id", sa.Text, sa.ForeignKey("embedding_models.id"), nullable=False),
        sa.Column("chunk_index", sa.Integer, nullable=False),
        sa.Column("char_start", sa.Integer, nullable=False),
        sa.Column("char_end", sa.Integer, nullable=False),
        sa.Column("text_sha256", sa.LargeBinary, nullable=False),
        sa.Column("token_estimate", sa.Integer, nullable=False),
        sa.Column("embedding", HalfVec(1024), nullable=False),
        sa.CheckConstraint("char_end > char_start AND char_start >= 0", name="ck_rag_chunks_offsets"),
        sa.CheckConstraint("octet_length(text_sha256) = 32", name="ck_rag_chunks_sha_len"),
    )
    op.create_index("ix_rag_chunks_user_project_model", "rag_chunks", ["user_id", "project_id", "model_id"])
    op.create_index("ix_rag_chunks_source", "rag_chunks", ["project_id", "source_key", "model_id"])

    op.create_table(
        "index_jobs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("target_revision", sa.Integer, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        _ts("run_after", nullable=False),
        sa.Column("locked_by", sa.Text),
        _ts("locked_at"),
        sa.Column("error_code", sa.Text),
        sa.Column("sources_changed", sa.Integer, nullable=False, server_default="0"),
        sa.Column("embedded_chunks", sa.Integer, nullable=False, server_default="0"),
        _ts("created_at", nullable=False),
        _ts("finished_at"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed', 'superseded')", name="ck_index_jobs_status"
        ),
    )
    op.create_index(
        "uq_index_jobs_one_queued", "index_jobs", ["project_id"], unique=True,
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index("ix_index_jobs_claim", "index_jobs", ["status", "run_after"])

    op.create_table(
        "ai_usage",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("feature", sa.Text, nullable=False),
        sa.Column("requests", sa.Integer, nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("dropped", sa.Integer, nullable=False, server_default="0"),
        sa.Column("errors", sa.Integer, nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("user_id", "day", "feature", name="pk_ai_usage"),
    )

    op.create_table(
        "ai_buckets",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tokens", sa.REAL, nullable=False),
        _ts("refreshed_at", nullable=False),
        sa.Column("inflight", sa.Integer, nullable=False, server_default="0"),
        _ts("inflight_until"),
    )

    # --- row-level security ----------------------------------------------------------
    for table in RLS_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_owner ON {table} USING ({OWNER_ONLY}) WITH CHECK ({OWNER_ONLY})")

    # --- least-privilege grants ----------------------------------------------------
    for stmt in (
        f"GRANT SELECT ON embedding_models TO {APP}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON rag_sources, rag_chunks TO {APP}",
        f"GRANT SELECT, INSERT, UPDATE ON index_jobs, ai_usage, ai_buckets TO {APP}",
        f"GRANT DELETE ON ai_buckets TO {APP}",
    ):
        op.execute(stmt)


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_owner ON {table}")
    for table in ("ai_buckets", "ai_usage", "index_jobs", "rag_chunks", "rag_sources", "embedding_models"):
        op.drop_table(table)
    op.drop_column("app_registry", "ai_enabled")
    op.drop_column("projects", "ai_index")
