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
    CheckConstraint,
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

ACCOUNT_STATUSES = ("active", "paused", "frozen", "locked_out")
SUBSCRIPTION_STATUSES = ("trial", "active", "past_due", "canceled", "comped")
STAFF_ROLES = ("super_admin", "support", "billing")
AUDIT_CATEGORIES = ("auth", "account", "device", "entitlement", "staff", "system")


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
    )

    app_id: Mapped[str] = mapped_column(Text, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    allowed_redirect_uris: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    lease_ttl_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default="14")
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
