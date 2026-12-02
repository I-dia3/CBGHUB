"""Settings loaded from the environment. Secrets never have prod defaults.

Key material formats (generate with ``python -m app.cli gen-secrets``):

* ``CBG_LICENSE_SIGNING_KEY``, ``CBG_KEK``, ``CBG_STAFF_TOTP_KEY`` — 32 bytes,
  as 64 hex chars or 43-char URL-safe base64 (no padding).
* ``CBG_JWT_SECRET_CUSTOMER`` — at least 32 characters.

Outside ``prod`` a non-conforming value (e.g. the ``dev-insecure-*`` defaults)
is stretched with SHA-256 so local setups work without generating keys; in
``prod`` the server refuses to start instead.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from pydantic import ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET_PREFIX = "dev-insecure-"

_SECRET_FIELDS = (
    "cbg_license_signing_key",
    "cbg_kek",
    "cbg_jwt_secret_customer",
    "cbg_staff_totp_key",
    "cbg_stamp_authority_key",
    "cbg_jwt_secret_device",
)
_KEY32_FIELDS = ("cbg_license_signing_key", "cbg_kek", "cbg_staff_totp_key", "cbg_stamp_authority_key")
_JWT_FIELDS = ("cbg_jwt_secret_customer", "cbg_jwt_secret_device")


def parse_key32(value: str) -> bytes | None:
    """Decode a 32-byte key from hex or unpadded URL-safe base64."""
    value = value.strip()
    if len(value) == 64:
        try:
            return bytes.fromhex(value)
        except ValueError:
            return None
    if len(value) == 43:
        try:
            raw = base64.urlsafe_b64decode(value + "=")
        except (binascii.Error, ValueError):
            return None
        return raw if len(raw) == 32 else None
    return None


@dataclass(frozen=True, slots=True)
class LlmModel:
    upstream: str
    context_window: int
    max_output: int
    json_schema: bool


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    cbg_env: Literal["dev", "test", "prod"] = "dev"

    database_url: str = "postgresql+asyncpg://cbg_app:cbg_app_dev@localhost:55432/cbg"
    migration_database_url: str = (
        "postgresql+asyncpg://cbg_owner:cbg_owner_dev@localhost:55432/cbg"
    )

    # --- secrets -------------------------------------------------------------
    cbg_license_signing_key: str = f"{DEV_SECRET_PREFIX}license-signing-key"
    cbg_license_key_id: str = "dev-1"
    # Previously-used public keys still published for installed apps:
    # "kid=<base64url pk>[;not_before;not_after],..."
    cbg_license_retired_keys: str = ""
    cbg_kek: str = f"{DEV_SECRET_PREFIX}kek"
    cbg_kek_id: str = "dev-1"
    cbg_jwt_secret_customer: str = f"{DEV_SECRET_PREFIX}jwt-customer"
    cbg_staff_totp_key: str = f"{DEV_SECRET_PREFIX}staff-totp"
    # Phase 02: Creator Stamp key certificates (spec §3.4) and desktop sync tokens (§4.1)
    cbg_stamp_authority_key: str = f"{DEV_SECRET_PREFIX}stamp-authority"
    cbg_stamp_authority_key_id: str = "dev-1"
    # Still-trusted older authority keys: "kid=<base64url pk>,..."
    cbg_stamp_authority_retired_keys: str = ""
    cbg_jwt_secret_device: str = f"{DEV_SECRET_PREFIX}jwt-device"
    # Older KEKs still accepted for unwrapping during rotation: "kek_id=<32-byte key>,..."
    cbg_kek_retired: str = ""

    # --- hosts / cookies / CORS ---------------------------------------------
    cbg_base_domain: str = "cbg.localhost"
    cbg_cookie_domain: str = ".cbg.localhost"
    cbg_cookie_secure: bool = True
    cbg_allowed_origins: str = ""
    # Exact origin of the admin SPA (CSRF Origin check for /admin/v1/*).
    cbg_admin_origin: str = ""
    # When set, /admin/v1/* is served only for this Host and /api/v1/* never is.
    cbg_admin_host: str = ""
    # Public URL of the auth gateway SPA, used in emailed links.
    cbg_auth_public_url: str = "http://cbg.localhost:8080/auth"
    cbg_support_email: str = "support@createbegreat.com"

    # --- policy defaults (D13) ------------------------------------------------
    cbg_lease_ttl_days_default: int = 14
    cbg_past_due_grace_days: int = 7
    cbg_trial_days: int = 14
    cbg_default_device_seat_limit: int = 2
    cbg_default_story_cloud_quota: int = 3
    cbg_require_verified_email_for_devices: bool = True

    # --- sessions -------------------------------------------------------------
    cbg_access_token_ttl_seconds: int = 15 * 60
    cbg_refresh_token_ttl_days: int = 30
    cbg_staff_session_absolute_hours: int = 8
    cbg_staff_session_idle_minutes: int = 30
    cbg_staff_mfa_required: bool = True
    cbg_device_token_grace_seconds: int = 600

    # --- password hashing (Argon2id; lowered only under CBG_ENV=test) ---------
    cbg_argon2_time_cost: int = 3
    cbg_argon2_memory_kib: int = 64 * 1024
    cbg_argon2_parallelism: int = 1

    # --- cloud vault (Phase 02) ------------------------------------------------------
    cbg_blob_store: Literal["local", "s3"] = "local"
    cbg_blob_dir: str = "var/blobs"
    cbg_s3_endpoint: str = ""
    cbg_s3_bucket: str = ""
    cbg_s3_region: str = "auto"
    cbg_s3_access_key_id: str = ""
    cbg_s3_secret_access_key: str = ""
    cbg_vault_max_blob_bytes: int = 64 * 1024 * 1024
    cbg_vault_max_project_bytes: int = 1024 * 1024 * 1024
    cbg_vault_max_user_bytes: int = 5 * 1024 * 1024 * 1024
    cbg_revision_retention_days: int = 90
    cbg_revision_keep_min: int = 50
    cbg_deleted_project_purge_days: int = 30
    cbg_device_access_token_ttl_seconds: int = 15 * 60

    # --- AI gateway & series RAG (Phase 03) -------------------------------------
    # Global kill switch (503 ai_unavailable when false).
    cbg_ai_enabled: bool = True
    # Chat upstream: any OpenAI-compatible server. Swapping providers is config-only.
    #   fireworks | together | openrouter (ZDR-only routing) | vllm | cassette (tests/e2e only)
    cbg_llm_provider: Literal["fireworks", "together", "openrouter", "vllm", "cassette"] = "vllm"
    cbg_llm_base_url: str = "http://127.0.0.1:8001/v1"
    cbg_llm_api_key: str = ""
    # alias=upstream_model|context_window|max_output|json_schema(0/1), comma-separated
    cbg_llm_models: str = (
        "cbg-standard=Qwen/Qwen3-30B-A3B-Instruct-2507|32768|4096|1,"
        "cbg-fast=Qwen/Qwen3-30B-A3B-Instruct-2507|32768|2048|1,"
        "cbg-review=Qwen/Qwen3-30B-A3B-Instruct-2507|32768|4096|1"
    )
    cbg_llm_cassette_dir: str = ""
    cbg_llm_timeout_seconds: float = 90.0
    cbg_llm_review_timeout_seconds: float = 180.0
    cbg_llm_connect_timeout_seconds: float = 5.0
    cbg_llm_retries: int = 2
    cbg_llm_breaker_failures: int = 5
    cbg_llm_breaker_cooldown_seconds: int = 30
    # Embeddings: OpenAI /v1/embeddings (self-hosted TEI on the VPS, D3-3), or a deterministic fake.
    cbg_embed_provider: Literal["http", "fake"] = "http"
    cbg_embed_base_url: str = "http://embedder:80/v1"
    cbg_embed_api_key: str = ""
    cbg_embed_model: str = "Qwen/Qwen3-Embedding-0.6B"
    cbg_embed_model_id: str = "qwen3-embed-0.6b@1024"
    cbg_embed_dims: int = 1024
    cbg_embed_batch: int = 32
    # Fair use (D3-8): invisible ceilings, never shown as meters.
    cbg_ai_burst: int = 20
    cbg_ai_refill_seconds: float = 3.0
    cbg_ai_concurrency: int = 2
    cbg_ai_lease_seconds: int = 120
    cbg_ai_daily_soft_ceiling: int = 600
    cbg_ai_soft_ceiling_slowdown: float = 4.0
    cbg_ai_consult_per_day: int = 30
    cbg_ai_max_input_tokens: int = 32_000
    cbg_ai_max_output_tokens: int = 4096
    # Worker
    cbg_worker_poll_seconds: float = 2.0
    cbg_index_max_attempts: int = 5
    cbg_index_lease_seconds: int = 600

    # --- features ---------------------------------------------------------------
    cbg_oauth_enabled: bool = False

    # --- mail (D3) --------------------------------------------------------------
    cbg_mailer: Literal["console", "outbox", "smtp"] = "console"
    cbg_mail_from: str = "CreateBeGreat <no-reply@createbegreat.com>"
    cbg_smtp_host: str = ""
    cbg_smtp_port: int = 587
    cbg_smtp_username: str = ""
    cbg_smtp_password: str = ""
    cbg_smtp_starttls: bool = True

    # --- test only ---------------------------------------------------------------
    # ISO-8601 start for the frozen clock when CBG_ENV=test.
    cbg_test_clock_start: str = "2027-01-01T00:00:00+00:00"

    @property
    def allowed_origins(self) -> list[str]:
        return [o.strip() for o in self.cbg_allowed_origins.split(",") if o.strip()]

    @cached_property
    def llm_models(self) -> dict[str, LlmModel]:
        """Alias → upstream model. Upstream names are never exposed to clients."""
        out: dict[str, LlmModel] = {}
        for item in filter(None, (x.strip() for x in self.cbg_llm_models.split(","))):
            alias, _, spec = item.partition("=")
            parts = spec.split("|")
            if not alias.startswith("cbg-") or len(parts) != 4 or not parts[0]:
                raise ValueError("cbg_llm_models must be alias=model|context|max_output|json_schema")
            try:
                out[alias.strip()] = LlmModel(parts[0], int(parts[1]), int(parts[2]), parts[3].strip() == "1")
            except ValueError:
                raise ValueError("cbg_llm_models: context and max_output must be integers") from None
        if not {"cbg-standard", "cbg-fast", "cbg-review"} <= out.keys():
            raise ValueError("cbg_llm_models must map cbg-standard, cbg-fast and cbg-review")
        return out

    @property
    def test_hooks_enabled(self) -> bool:
        return self.cbg_env == "test"

    @property
    def mfa_required(self) -> bool:
        return self.cbg_env == "prod" or self.cbg_staff_mfa_required

    def _key32(self, field: str) -> bytes:
        value = getattr(self, field)
        key = parse_key32(value)
        if key is not None:
            return key
        if self.cbg_env == "prod":  # unreachable: rejected by the validator
            raise ValueError(f"{field} is not a 32-byte key")
        return hashlib.sha256(value.encode()).digest()

    @cached_property
    def license_signing_seed(self) -> bytes:
        return self._key32("cbg_license_signing_key")

    @cached_property
    def kek_bytes(self) -> bytes:
        return self._key32("cbg_kek")

    @cached_property
    def staff_totp_key_bytes(self) -> bytes:
        return self._key32("cbg_staff_totp_key")

    @cached_property
    def stamp_authority_seed(self) -> bytes:
        return self._key32("cbg_stamp_authority_key")

    @cached_property
    def retired_keks(self) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for item in filter(None, (x.strip() for x in self.cbg_kek_retired.split(","))):
            kid, _, value = item.partition("=")
            key = parse_key32(value)
            if key is None:
                key = hashlib.sha256(value.encode()).digest() if self.cbg_env != "prod" else b""
            if len(key) != 32:
                raise ValueError(f"cbg_kek_retired: {kid} is not a 32-byte key")
            out[kid.strip()] = key
        return out

    @field_validator(*_SECRET_FIELDS, "cbg_license_key_id", "cbg_kek_id", "cbg_stamp_authority_key_id", mode="after")
    @classmethod
    def _blank_means_dev_default(cls, value: str, info: ValidationInfo) -> str:
        """A blank line copied from .env.example must not become an empty key.
        Outside prod it falls back to the dev default; prod rejects it below."""
        if value.strip() or info.data.get("cbg_env") == "prod":
            return value
        return "dev-1" if info.field_name.endswith("_id") else f"{DEV_SECRET_PREFIX}{info.field_name}"

    @model_validator(mode="after")
    def _guard_prod(self) -> Settings:
        if self.cbg_env == "test":
            # Argon2 cost is lowered for test runs only (spec §7).
            self.cbg_argon2_time_cost = 1
            self.cbg_argon2_memory_kib = 1024
        if self.cbg_env != "prod":
            return self
        problems: list[str] = []
        values = {name: getattr(self, name) for name in _SECRET_FIELDS}
        for name, value in values.items():
            if not value or value.startswith(DEV_SECRET_PREFIX):
                problems.append(f"{name} is missing or a dev default")
            elif name in _KEY32_FIELDS and parse_key32(value) is None:
                problems.append(f"{name} must be 32 bytes (64 hex or 43 base64url chars)")
            elif name in _JWT_FIELDS and len(value) < 32:
                problems.append(f"{name} must be at least 32 characters")
        if len(set(values.values())) != len(values):
            problems.append("secrets must all be distinct")
        key_ids = (self.cbg_license_key_id.strip(), self.cbg_kek_id.strip(), self.cbg_stamp_authority_key_id.strip())
        if not all(key_ids) or any(k.startswith("dev-") for k in key_ids):
            problems.append("key ids must not be dev defaults")
        for kid_field in ("cbg_license_key_id", "cbg_stamp_authority_key_id"):
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", getattr(self, kid_field)):
                problems.append(f"{kid_field} must match [A-Za-z0-9._-]{{1,64}} (it is embedded in signed tokens)")
        if self.cbg_blob_store == "s3" and not (self.cbg_s3_bucket and self.cbg_s3_access_key_id and self.cbg_s3_secret_access_key):
            problems.append("cbg_blob_store=s3 needs cbg_s3_bucket and credentials")
        if not self.allowed_origins:
            problems.append("cbg_allowed_origins must be set")
        if any(not o.startswith("https://") for o in self.allowed_origins):
            problems.append("cbg_allowed_origins must all be https")
        if not self.cbg_admin_origin.startswith("https://"):
            problems.append("cbg_admin_origin must be set to an https origin")
        if not self.cbg_admin_host:
            problems.append("cbg_admin_host must be set")
        if not self.cbg_cookie_secure:
            problems.append("cbg_cookie_secure must be true")
        if self.cbg_mailer != "smtp" or not self.cbg_smtp_host:
            problems.append("cbg_mailer must be smtp with cbg_smtp_host set")
        if self.cbg_ai_enabled:
            if self.cbg_llm_provider == "cassette" or self.cbg_embed_provider == "fake":
                problems.append("cassette upstreams and fake embeddings are for tests only")
            if not self.cbg_llm_base_url.startswith(("https://", "http://")):
                problems.append("cbg_llm_base_url must be set when AI is enabled")
            if self.cbg_llm_provider != "vllm" and not self.cbg_llm_api_key:
                problems.append("cbg_llm_api_key is required for hosted providers when AI is enabled")
            if self.cbg_llm_provider != "vllm" and not self.cbg_llm_base_url.startswith("https://"):
                problems.append("hosted LLM providers must use https")
            try:
                self.llm_models  # noqa: B018 - parse check
            except ValueError as exc:
                problems.append(str(exc))
        if problems:
            raise ValueError("refusing to start in prod: " + "; ".join(problems))
        return self
