"""SQLAlchemy models. Migration 0001 creates exactly this schema (plus the
triggers, grants and seed that models can't express); ``alembic check`` in the
test-suite guards against drift.

Business timestamps come from the injected ``Clock``; ``server_default=now()``
is only a convenience for ``created_at``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    REAL,
    PrimaryKeyConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.dialects.postgresql.base import ischema_names
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import UserDefinedType


class CITEXT(UserDefinedType[str]):
    """PostgreSQL ``citext`` (case-insensitive text)."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "CITEXT"


# Let reflection (alembic check) recognise citext columns.
ischema_names["citext"] = CITEXT


class HalfVec(UserDefinedType[list[float]]):
    """pgvector ``halfvec(n)``. Never bound through the ORM: the indexer and
    retriever write and query it with ``CAST(CAST(:v AS text) AS halfvec)``."""

    cache_ok = True

    def __init__(self, dims: int = 1024) -> None:
        self.dims = dims

    def get_col_spec(self, **kw: Any) -> str:
        return f"HALFVEC({self.dims})"


ischema_names["halfvec"] = HalfVec

ACCOUNT_STATUSES = ("active", "paused", "frozen", "locked_out")
SUBSCRIPTION_STATUSES = ("trial", "active", "past_due", "canceled", "comped")
STAFF_ROLES = ("super_admin", "support", "billing")
AUDIT_CATEGORIES = ("auth", "account", "device", "entitlement", "staff", "system", "provenance")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Base(DeclarativeBase):
    pass


class AppRegistry(Base):
    __tablename__ = "app_registry"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="ck_app_registry_status"),
        CheckConstraint("lease_ttl_days BETWEEN 14 AND 30", name="ck_app_registry_lease_ttl_days"),
        CheckConstraint("availability IN ('live', 'coming_soon', 'hidden')", name="ck_app_registry_availability"),
    )

    app_id: Mapped[str] = mapped_column(Text, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    allowed_redirect_uris: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    lease_ttl_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default="14")
    # Phase 03: per-app AI kill switch
    ai_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Phase 05: Creators' Hub app launcher
    tagline: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    launch_url: Mapped[str | None] = mapped_column(Text)
    icon: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    availability: Mapped[str] = mapped_column(Text, nullable=False, server_default="hidden")
    created_at: Mapped[datetime] = _created_at()


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(_in("account_status", ACCOUNT_STATUSES), name="ck_users_account_status"),
        CheckConstraint(_in("subscription_status", SUBSCRIPTION_STATUSES), name="ck_users_subscription_status"),
        CheckConstraint("device_seat_limit >= 0", name="ck_users_device_seat_limit"),
        CheckConstraint("story_cloud_quota >= 0", name="ck_users_story_cloud_quota"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(CITEXT(), nullable=False, unique=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    password_hash: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    account_status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    subscription_status: Mapped[str] = mapped_column(Text, nullable=False, server_default="trial")
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    past_due_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    story_cloud_quota: Mapped[int] = mapped_column(Integer, nullable=False, server_default="3")
    device_seat_limit: Mapped[int] = mapped_column(Integer, nullable=False, server_default="2")
    # Phase 05 (D5-5): staff overrides that billing never changes (NULL = follow the plan)
    story_cloud_quota_override: Mapped[int | None] = mapped_column(Integer)
    device_seat_limit_override: Mapped[int | None] = mapped_column(Integer)
    session_epoch: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    login_throttle_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OAuthIdentity(Base):
    __tablename__ = "oauth_identities"
    __table_args__ = (
        UniqueConstraint("provider", "provider_subject", name="uq_oauth_identities_provider_subject"),
        CheckConstraint("provider IN ('google', 'github')", name="ck_oauth_identities_provider"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    provider_subject: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(CITEXT())
    created_at: Mapped[datetime] = _created_at()


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    refresh_token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    prev_refresh_token_hash: Mapped[bytes | None] = mapped_column(LargeBinary, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)


class DeviceAuthCode(Base):
    __tablename__ = "device_auth_codes"
    __table_args__ = (
        CheckConstraint("platform IN ('windows', 'macos', 'linux')", name="ck_device_auth_codes_platform"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    code_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    app_id: Mapped[str] = mapped_column(ForeignKey("app_registry.app_id"), nullable=False)
    code_challenge: Mapped[str] = mapped_column(Text, nullable=False)
    device_id_hash: Mapped[str] = mapped_column(Text, nullable=False)
    device_name: Mapped[str] = mapped_column(Text, nullable=False)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EmailToken(Base):
    __tablename__ = "email_tokens"
    __table_args__ = (
        CheckConstraint("purpose IN ('verify_email', 'reset_password')", name="ck_email_tokens_purpose"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CreatorStamp(Base):
    __tablename__ = "creator_stamps"
    __table_args__ = (
        CheckConstraint("octet_length(public_key) = 32", name="ck_creator_stamps_public_key_len"),
        CheckConstraint(
            "creator_stamp_id ~ '^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$'", name="ck_creator_stamps_id_format"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    creator_stamp_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, unique=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encrypted_private_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_envelope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    pen_name: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class LicensedDevice(Base):
    __tablename__ = "licensed_devices"
    __table_args__ = (
        UniqueConstraint("user_id", "app_id", "device_id_hash", name="uq_licensed_devices_user_app_device"),
        CheckConstraint("device_id_hash ~ '^[0-9a-f]{64}$'", name="ck_licensed_devices_device_id_hash"),
        CheckConstraint("platform IN ('windows', 'macos', 'linux')", name="ck_licensed_devices_platform"),
        CheckConstraint("status IN ('active', 'revoked')", name="ck_licensed_devices_status"),
        Index(
            "ix_licensed_devices_active_seats",
            "user_id",
            "app_id",
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    app_id: Mapped[str] = mapped_column(ForeignKey("app_registry.app_id"), nullable=False)
    device_id_hash: Mapped[str] = mapped_column(Text, nullable=False)
    device_name: Mapped[str] = mapped_column(Text, nullable=False)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    device_token_hash: Mapped[bytes | None] = mapped_column(LargeBinary, unique=True)
    prev_device_token_hash: Mapped[bytes | None] = mapped_column(LargeBinary, index=True)
    device_token_rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StaffUser(Base):
    __tablename__ = "staff_users"
    __table_args__ = (
        CheckConstraint(_in("role", STAFF_ROLES), name="ck_staff_users_role"),
        CheckConstraint("status IN ('active', 'disabled')", name="ck_staff_users_status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(CITEXT(), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    totp_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)
    mfa_enrolled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    login_throttle_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class StaffSession(Base):
    __tablename__ = "staff_sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff_users.id"), nullable=False, index=True)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)


class AdminAuditLog(Base):
    """Append-only, hash-chained. cbg_app has INSERT/SELECT only; triggers
    reject UPDATE/DELETE/TRUNCATE; ``entry_hash`` chains every row."""

    __tablename__ = "admin_audit_logs"
    __table_args__ = (
        CheckConstraint(_in("category", AUDIT_CATEGORIES), name="ck_admin_audit_logs_category"),
        CheckConstraint(
            "category = 'auth' OR length(btrim(reason)) >= 10", name="ck_admin_audit_logs_reason"
        ),
        CheckConstraint("octet_length(entry_hash) = 32", name="ck_admin_audit_logs_entry_hash_len"),
        Index("ix_admin_audit_logs_target_user_id", "target_user_id"),
        Index("ix_admin_audit_logs_target_device_id", "target_device_id"),
        Index("ix_admin_audit_logs_staff_id", "staff_id"),
        Index("ix_admin_audit_logs_occurred_at", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff_users.id"))
    actor_email: Mapped[str] = mapped_column(Text, nullable=False)
    actor_role: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str | None] = mapped_column(Text)
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    target_device_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    target_staff_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    reason: Mapped[str | None] = mapped_column(Text)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    prev_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    entry_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)


# ============================================================== Phase 02 ====


class CreatorStampKey(Base):
    """Signing-key history of a Creator Stamp (spec §3). Key 1 is the genesis
    key the stamp id derives from; later keys are bound by certificates."""

    __tablename__ = "creator_stamp_keys"
    __table_args__ = (
        UniqueConstraint("stamp_id", "key_number", name="uq_creator_stamp_keys_stamp_number"),
        CheckConstraint("status IN ('active', 'retired', 'compromised')", name="ck_creator_stamp_keys_status"),
        CheckConstraint("key_number >= 1", name="ck_creator_stamp_keys_number"),
        CheckConstraint("octet_length(public_key) = 32", name="ck_creator_stamp_keys_public_key_len"),
        Index(
            "uq_creator_stamp_keys_one_active", "stamp_id", unique=True, postgresql_where=text("status = 'active'")
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    stamp_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("creator_stamps.id", ondelete="RESTRICT"), nullable=False)
    key_number: Mapped[int] = mapped_column(Integer, nullable=False)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encrypted_private_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_envelope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    certificate: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    compromised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    compromise_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class VaultKey(Base):
    """Per-user data key (DEK) for the cloud vault, wrapped by the KEK."""

    __tablename__ = "vault_keys"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'retired')", name="ck_vault_keys_status"),
        Index("uq_vault_keys_one_active", "user_id", unique=True, postgresql_where=text("status = 'active'")),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    key_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_envelope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Project(Base):
    """A cloud-synced Branch project, keyed by Branch story_id / universe_id."""

    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("user_id", "app_id", "project_key", name="uq_projects_user_app_key"),
        CheckConstraint("kind IN ('story', 'universe')", name="ck_projects_kind"),
        CheckConstraint("status IN ('active', 'deleted')", name="ck_projects_status"),
        CheckConstraint("story_count >= 1", name="ck_projects_story_count"),
        CheckConstraint("head_revision >= 0", name="ck_projects_head_revision"),
        Index("ix_projects_user_active", "user_id", postgresql_where=text("status = 'active'")),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    app_id: Mapped[str] = mapped_column(ForeignKey("app_registry.app_id"), nullable=False)
    project_key: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    story_count: Mapped[int] = mapped_column(Integer, nullable=False)
    title_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    format_version: Mapped[int | None] = mapped_column(Integer)
    schema_version: Mapped[int | None] = mapped_column(Integer)
    app_version: Mapped[str | None] = mapped_column(Text)
    last_save_id: Mapped[str | None] = mapped_column(Text)
    head_revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    head_root: Mapped[bytes | None] = mapped_column(LargeBinary)
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    # Phase 03: "Include in AI" (D3-14); false purges the project's vectors.
    ai_index: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Phase 04: opt-in background reviews (D4-1)
    ai_background: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProjectRevision(Base):
    """Revision history: no UPDATE (trigger); deleted only by retention GC."""

    __tablename__ = "project_revisions"
    __table_args__ = (
        UniqueConstraint("project_id", "revision", name="uq_project_revisions_number"),
        UniqueConstraint("project_id", "idempotency_key", name="uq_project_revisions_idempotency"),
        CheckConstraint("via IN ('device', 'web')", name="ck_project_revisions_via"),
        CheckConstraint("octet_length(root_hash) = 32", name="ck_project_revisions_root_len"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    root_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    tree_blob: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    entry_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    story_count: Mapped[int] = mapped_column(Integer, nullable=False)
    save_id: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    device_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    via: Mapped[str] = mapped_column(Text, nullable=False)
    client_saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProjectEntry(Base):
    """The head revision file index (paths are Branch ids only, D-P13)."""

    __tablename__ = "project_entries"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    path: Mapped[str] = mapped_column(Text, primary_key=True)
    blob_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)


class ProjectRecord(Base):
    """The head revision entity records (fingerprints only; payloads stay encrypted)."""

    __tablename__ = "project_records"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    source_path: Mapped[str] = mapped_column(Text, primary_key=True)
    table_name: Mapped[str] = mapped_column(Text, primary_key=True)
    record_key: Mapped[str] = mapped_column(Text, primary_key=True)
    fingerprint: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    updated_revision: Mapped[int] = mapped_column(Integer, nullable=False)


class Blob(Base):
    """Per-user content index. Never shared across users (no cross-user dedup)."""

    __tablename__ = "blobs"
    __table_args__ = (CheckConstraint("octet_length(content_hash) = 32", name="ck_blobs_hash_len"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    content_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stored_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    vault_key_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProvenanceSignature(Base):
    """Registry of every signature CBG issued (append-only, spec §3.6)."""

    __tablename__ = "provenance_signatures"
    __table_args__ = (CheckConstraint("via IN ('device', 'web', 'revision')", name="ck_provenance_signatures_via"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    creator_stamp_id: Mapped[str] = mapped_column(Text, nullable=False)
    stamp_key: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest_sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    archive_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    signed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    project_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    revision: Mapped[int | None] = mapped_column(Integer)
    device_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    via: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created_at()


# ------------------------------------------------------------------ Phase 03 --
# Series RAG: vectors, offsets and hashes only. No chunk text, no lexemes, no
# prompts and no completions are ever stored (spec §6).

EMBED_DIMS = 1024


class EmbeddingModel(Base):
    __tablename__ = "embedding_models"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'retired')", name="ck_embedding_models_status"),
        Index("uq_embedding_models_one_active", "status", unique=True, postgresql_where=text("status = 'active'")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    dims: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class RagSource(Base):
    """One indexed unit (a scene or a record card) at the revision it was indexed. RLS: owner only."""

    __tablename__ = "rag_sources"
    __table_args__ = (
        PrimaryKeyConstraint("project_id", "source_key", "model_id", name="pk_rag_sources"),
        CheckConstraint("kind IN ('scene', 'record')", name="ck_rag_sources_kind"),
        Index("ix_rag_sources_user_project", "user_id", "project_id"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(ForeignKey("embedding_models.id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    story_id: Mapped[str | None] = mapped_column(Text)
    chapter_id: Mapped[str | None] = mapped_column(Text)
    scene_id: Mapped[str | None] = mapped_column(Text)
    table_name: Mapped[str | None] = mapped_column(Text)
    record_key: Mapped[str | None] = mapped_column(Text)
    content_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    indexed_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RagChunk(Base):
    """A chunk's vector and UTF-16 offsets into its scene (or card). RLS: owner only."""

    __tablename__ = "rag_chunks"
    __table_args__ = (
        Index("ix_rag_chunks_user_project_model", "user_id", "project_id", "model_id"),
        Index("ix_rag_chunks_source", "project_id", "source_key", "model_id"),
        CheckConstraint("char_end > char_start AND char_start >= 0", name="ck_rag_chunks_offsets"),
        CheckConstraint("octet_length(text_sha256) = 32", name="ck_rag_chunks_sha_len"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(ForeignKey("embedding_models.id"), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False)
    text_sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(HalfVec(EMBED_DIMS), nullable=False)


INDEX_JOB_STATUSES = ("queued", "running", "done", "failed", "superseded")


class IndexJob(Base):
    __tablename__ = "index_jobs"
    __table_args__ = (
        CheckConstraint(_in("status", INDEX_JOB_STATUSES), name="ck_index_jobs_status"),
        Index("uq_index_jobs_one_queued", "project_id", unique=True, postgresql_where=text("status = 'queued'")),
        Index("ix_index_jobs_claim", "status", "run_after"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    target_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    locked_by: Mapped[str | None] = mapped_column(Text)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(Text)
    sources_changed: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    embedded_chunks: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AiUsage(Base):
    """Daily per-user aggregates for ops and abuse review. Counts only, never content."""

    __tablename__ = "ai_usage"
    __table_args__ = (PrimaryKeyConstraint("user_id", "day", "feature", name="pk_ai_usage"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    day: Mapped[Any] = mapped_column(Date, nullable=False)
    feature: Mapped[str] = mapped_column(Text, nullable=False)
    requests: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    dropped: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    errors: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Phase 04: speech characters synthesised, speech cache hits, images generated
    characters: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    cache_hits: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    images: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class AiBucket(Base):
    """Fair-use token bucket and in-flight generation lease per user (invisible to writers)."""

    __tablename__ = "ai_buckets"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tokens: Mapped[float] = mapped_column(REAL, nullable=False)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    inflight: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    inflight_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Phase 04: separate invisible buckets for speech (characters) and images
    speech_tokens: Mapped[float | None] = mapped_column(REAL)
    speech_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    image_tokens: Mapped[float | None] = mapped_column(REAL)
    image_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ------------------------------------------------------------------ Phase 04 --

AI_JOB_STATUSES = ("queued", "running", "done", "failed", "superseded", "deferred")
AI_RESULT_STATUSES = (
    "pending", "delivered", "accepted", "rejected", "dismissed", "intentional", "superseded", "expired",
)


class AiJob(Base):
    """A background review (Showrunner lenses + Story Architect summaries). Ids only, no content."""

    __tablename__ = "ai_jobs"
    __table_args__ = (
        CheckConstraint("kind IN ('audit', 'summary')", name="ck_ai_jobs_kind"),
        CheckConstraint("trigger IN ('auto', 'manual')", name="ck_ai_jobs_trigger"),
        CheckConstraint(_in("status", AI_JOB_STATUSES), name="ck_ai_jobs_status"),
        Index("uq_ai_jobs_one_queued", "project_id", "kind", unique=True, postgresql_where=text("status = 'queued'")),
        Index("ix_ai_jobs_claim", "status", "run_after"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    trigger: Mapped[str] = mapped_column(Text, nullable=False)
    target_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    lenses: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    locked_by: Mapped[str | None] = mapped_column(Text)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(Text)
    results: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AiResult(Base):
    """A pending background Proposal or Finding, sealed with the user's vault key. RLS: owner only."""

    __tablename__ = "ai_results"
    __table_args__ = (
        CheckConstraint("kind IN ('finding', 'proposal')", name="ck_ai_results_kind"),
        CheckConstraint(_in("status", AI_RESULT_STATUSES), name="ck_ai_results_status"),
        Index("ix_ai_results_user_project_status", "user_id", "project_id", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text)
    payload_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    vault_key_id: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AudioCache(Base):
    """Per-user sealed sentence audio, keyed by an HMAC under the vault key. RLS: owner only."""

    __tablename__ = "audio_cache"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "cache_key", name="pk_audio_cache"),
        CheckConstraint("octet_length(cache_key) = 32", name="ck_audio_cache_key_len"),
        Index("ix_audio_cache_lru", "user_id", "last_used_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    cache_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    voice: Mapped[str] = mapped_column(Text, nullable=False)
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ------------------------------------------------------------------ Phase 05 --
# Stripe ids, statuses and timestamps only: no payloads, cards, names or emails.

BILLING_EVENT_STATUSES = ("applied", "ignored", "stale", "skipped_comped", "unmatched", "failed")


class BillingCustomer(Base):
    __tablename__ = "billing_customers"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    stripe_customer_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    created_at: Mapped[datetime] = _created_at()


class Subscription(Base):
    """Last known state of a Stripe subscription, with the ordering guard (D5-4)."""

    __tablename__ = "subscriptions"
    __table_args__ = (Index("ix_subscriptions_user", "user_id"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    plan_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    last_event_created: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BillingEvent(Base):
    """One row per Stripe event id: idempotency and reconciliation (no payloads)."""

    __tablename__ = "billing_events"
    __table_args__ = (
        CheckConstraint(_in("status", BILLING_EVENT_STATUSES), name="ck_billing_events_status"),
        Index("ix_billing_events_user", "user_id", "received_at"),
        Index("ix_billing_events_status", "status"),
    )

    stripe_event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(Text)


class DeviceUnlink(Base):
    """Owner-initiated device unlinks: the 2-per-30-days window (D5-6)."""

    __tablename__ = "device_unlinks"
    __table_args__ = (Index("ix_device_unlinks_window", "user_id", "app_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    app_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
