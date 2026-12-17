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
from urllib.parse import urlsplit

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


@dataclass(frozen=True, slots=True)
class Plan:
    key: str
    price_id: str
    story_cloud_quota: int
    device_seat_limit: int
    label: str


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
    # Embeddings: OpenAI /v1/embeddings, self-hosted TEI or a hosted provider over https
    # (D3-3 as amended 2026-12-08), or a deterministic fake.
    cbg_embed_provider: Literal["http", "fake"] = "http"
    cbg_embed_base_url: str = "http://embedder:80/v1"
    cbg_embed_api_key: str = ""  # empty: cbg_llm_api_key is used when both URLs are the same https host
    cbg_embed_model: str = "Qwen/Qwen3-Embedding-0.6B"
    cbg_embed_model_id: str = "qwen3-embed-0.6b@1024"
    cbg_embed_dims: int = 1024
    cbg_embed_batch: int = 32
    # Ask for cbg_embed_dims via the `dimensions` field (Matryoshka models served by hosted providers)
    cbg_embed_send_dimensions: bool = False
    # The operator confirms the provider-side zero-data-retention setting for a remote (https) embedder.
    cbg_embed_zdr_attested: bool = False
    # Fair use (D3-8): invisible ceilings, never shown as meters.
    cbg_ai_burst: int = 20
    cbg_ai_refill_seconds: float = 3.0
    cbg_ai_concurrency: int = 2
    cbg_ai_lease_seconds: int = 120
    cbg_ai_daily_soft_ceiling: int = 600
    cbg_ai_soft_ceiling_slowdown: float = 4.0
    cbg_ai_consult_per_day: int = 30
    # Tool-calling chat (/ai/chat): a writer turn is one generation; each continuation round (the model reading its tool
    # results) costs this fraction of a bucket token and is recorded as "chat:step", outside the daily generation count.
    # A full turn (1 + 5 rounds) costs 2.25 tokens, so a burst of 20 holds 8 such turns and the refill ~9 a minute.
    cbg_ai_chat_step_cost: float = 0.25
    cbg_ai_max_input_tokens: int = 32_000
    cbg_ai_max_output_tokens: int = 4096
    # Phase 14 Stage 1: Kanu writing in the Co-Writing Canvas (/ai/chat mode "canvas") may write up to this many tokens
    # in one round (about 6,000 words), at Ask's rates. Its prompt is kept small enough that prompt + output fit the
    # model's context window; a longer one is refused (413), never truncated.
    cbg_ai_canvas_max_output_tokens: int = 8192
    # Structured (JSON) calls on Fireworks: how much hidden reasoning a reasoning model may spend before it
    # answers. Reasoning tokens count against max_tokens, so a long Consultant lens ran out before its JSON
    # closed (Dec 2026: 5 lenses x 2 attempts x 4,096). "none" answers directly; "" leaves the provider default.
    cbg_llm_reasoning_effort: Literal["", "none", "low", "medium", "high"] = "none"
    # Consultant lenses generate at once (retrieval stays one at a time), so a review takes one lens's time.
    cbg_consult_parallel: int = 5
    # Branch Gallery (schema 13): describe one image the writer asks about (cbg-fast vision). The image is
    # cleaned, sent once and never stored or logged; only the description the writer approves is kept, in Branch.
    cbg_describe_max_bytes: int = 4_000_000
    cbg_describe_max_side: int = 1568
    cbg_describe_max_output_tokens: int = 400
    # --- Phase 04: background reviews, speech, images ----------------------------
    cbg_audits_enabled: bool = True
    cbg_audit_concurrency: int = 2  # background generations at once, across all users
    cbg_audit_debounce_seconds: int = 15 * 60
    cbg_audit_cooldown_seconds: int = 6 * 3600
    cbg_audit_auto_per_day: int = 6
    # Background reviews read drafting scenes too, but only once this many words changed since the last read
    # (a completed scene qualifies on any change, as before). Typos never spend tokens.
    cbg_audit_min_words_changed: int = 100
    cbg_audit_result_days: int = 30
    cbg_audit_decided_keep_days: int = 7
    cbg_tts_enabled: bool = True
    cbg_tts_provider: Literal["http", "fake"] = "http"
    cbg_tts_base_url: str = "http://tts:8880/v1"  # Kokoro-FastAPI, internal network only
    cbg_tts_model: str = "kokoro"
    cbg_tts_engine_version: str = "kokoro-82m@v1.0"  # part of every cache key
    # Curated voices: "id|Label|language|gender", comma-separated (Kokoro-82M v1.0 ids).
    cbg_tts_voices: str = (
        "af_heart|Heart|en-US|female,af_bella|Bella|en-US|female,af_nicole|Nicole|en-US|female,"
        "af_sarah|Sarah|en-US|female,af_sky|Sky|en-US|female,af_nova|Nova|en-US|female,af_alloy|Alloy|en-US|female,"
        "am_adam|Adam|en-US|male,am_michael|Michael|en-US|male,am_eric|Eric|en-US|male,am_echo|Echo|en-US|male,"
        "am_onyx|Onyx|en-US|male,am_fenrir|Fenrir|en-US|male,am_puck|Puck|en-US|male,"
        "bf_emma|Emma|en-GB|female,bf_isabella|Isabella|en-GB|female,bf_alice|Alice|en-GB|female,"
        "bf_lily|Lily|en-GB|female,bm_george|George|en-GB|male,bm_lewis|Lewis|en-GB|male,"
        "bm_daniel|Daniel|en-GB|male,bm_fable|Fable|en-GB|male"
    )
    cbg_tts_narrator_voice: str = "af_heart"
    cbg_tts_unattributed_voice: str = "bf_emma"
    cbg_tts_concurrency: int = 2
    cbg_tts_queue_wait_seconds: float = 10.0
    cbg_tts_timeout_seconds: float = 60.0
    cbg_tts_cache_bytes: int = 1024 * 1024 * 1024
    cbg_tts_cache_days: int = 60
    cbg_tts_burst_chars: int = 8000
    cbg_tts_refill_chars_per_second: float = 150.0
    cbg_tts_daily_soft_ceiling_chars: int = 300_000
    cbg_images_enabled: bool = False  # on once a ZDR image provider is configured (prod guard below)
    cbg_image_provider: Literal["fireworks", "together", "openai", "fake"] = "fireworks"
    cbg_image_base_url: str = "https://api.fireworks.ai/inference/v1"
    cbg_image_api_key: str = ""
    # alias=upstream model, comma-separated; clients only ever see the aliases
    cbg_image_models: str = (
        "cbg-image=accounts/fireworks/models/flux-1-dev-fp8,"
        "cbg-image-fast=accounts/fireworks/models/flux-1-schnell-fp8"
    )
    # The operator confirms the provider-side zero-data-retention setting (D4-9).
    cbg_image_zdr_attested: bool = False
    cbg_image_timeout_seconds: float = 60.0
    cbg_image_burst: int = 6
    cbg_image_refill_seconds: float = 60.0
    cbg_image_daily_soft_ceiling: int = 60

    # --- Phase 05: Creators' Hub & billing -------------------------------------
    cbg_hub_public_url: str = "http://cbg.localhost:8080/hub"
    cbg_api_public_url: str = "http://api.cbg.localhost:8080"
    cbg_unlinks_per_30_days: int = 2
    # Billing is off until Stripe is configured (prod guard below).
    cbg_billing_enabled: bool = False
    cbg_billing_provider: Literal["stripe", "fake"] = "stripe"
    cbg_stripe_api_base: str = "https://api.stripe.com/v1"
    cbg_stripe_api_version: str = ""  # pin the version your account/webhook endpoint uses
    cbg_stripe_secret_key: str = ""  # restricted live key in prod (rk_live_… or sk_live_…)
    cbg_stripe_webhook_secret: str = ""
    cbg_stripe_webhook_secret_previous: str = ""  # accepted during webhook secret rotation
    cbg_stripe_webhook_tolerance_seconds: int = 300
    cbg_stripe_automatic_tax: bool = False  # D5-9: Stripe Tax on Checkout
    # key|stripe price id|story_cloud_quota|device_seat_limit|label, comma-separated (D5-2)
    cbg_billing_plans: str = (
        "writer_monthly|price_writer_monthly|3|2|Writer · monthly,"
        "writer_annual|price_writer_annual|3|2|Writer · annual,"
        "series_monthly|price_series_monthly|10|3|Series · monthly,"
        "series_annual|price_series_annual|10|3|Series · annual"
    )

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

    @property
    def embed_is_remote(self) -> bool:
        """An https embedder is a third-party provider; the self-hosted TEI is plain http on the internal network."""
        return self.cbg_embed_provider == "http" and self.cbg_embed_base_url.startswith("https://")

    @property
    def embed_api_key(self) -> str:
        """cbg_embed_api_key, else cbg_llm_api_key when the embedder is the LLM's own https host.
        The chat key is never sent to any other host, the internal TEI included."""
        if self.cbg_embed_api_key:
            return self.cbg_embed_api_key
        embed, llm = urlsplit(self.cbg_embed_base_url), urlsplit(self.cbg_llm_base_url)
        if embed.scheme == llm.scheme == "https" and embed.hostname and embed.hostname == llm.hostname:
            return self.cbg_llm_api_key
        return ""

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

    @cached_property
    def billing_plans(self) -> dict[str, Plan]:
        out: dict[str, Plan] = {}
        for item in filter(None, (x.strip() for x in self.cbg_billing_plans.split(","))):
            parts = item.split("|")
            if len(parts) != 5:
                raise ValueError("cbg_billing_plans entries must be key|price|quota|seats|label")
            key, price, quota, seats, label = (p.strip() for p in parts)
            try:
                out[key] = Plan(key, price, int(quota), int(seats), label)
            except ValueError:
                raise ValueError("cbg_billing_plans: quota and seats must be integers") from None
        if not out:
            raise ValueError("cbg_billing_plans must define at least one plan")
        return out

    @cached_property
    def image_models(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for item in filter(None, (x.strip() for x in self.cbg_image_models.split(","))):
            alias, _, model = item.partition("=")
            if not alias.startswith("cbg-image") or not model.strip():
                raise ValueError("cbg_image_models must be alias=model with cbg-image aliases")
            out[alias.strip()] = model.strip()
        if not {"cbg-image", "cbg-image-fast"} <= out.keys():
            raise ValueError("cbg_image_models must map cbg-image and cbg-image-fast")
        return out

    @cached_property
    def tts_voices(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for item in filter(None, (x.strip() for x in self.cbg_tts_voices.split(","))):
            vid, label, lang, gender = (item.split("|") + ["", "", ""])[:4]
            out[vid] = {"id": vid, "label": label or vid, "language": lang, "gender": gender}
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
            if self.embed_is_remote:
                if not self.embed_api_key:
                    problems.append("a remote (https) embedder needs cbg_embed_api_key, or the LLM's host and key")
                if not self.cbg_embed_zdr_attested:
                    problems.append("cbg_embed_zdr_attested must be true: confirm zero data retention with the provider")
            if self.cbg_tts_enabled and self.cbg_tts_provider == "fake":
                problems.append("cbg_tts_provider=fake is for tests only")
            if self.cbg_images_enabled:
                if self.cbg_image_provider not in ("fireworks", "together"):
                    problems.append("cbg_image_provider must be fireworks or together in prod (D4-9)")
                if not self.cbg_image_base_url.startswith("https://") or not self.cbg_image_api_key:
                    problems.append("image upstream needs https and cbg_image_api_key")
                if not self.cbg_image_zdr_attested:
                    problems.append("cbg_image_zdr_attested must be true: confirm zero data retention with the provider")
                try:
                    self.image_models  # noqa: B018 - parse check
                except ValueError as exc:
                    problems.append(str(exc))
        if self.cbg_billing_enabled:
            key = self.cbg_stripe_secret_key
            if self.cbg_billing_provider != "stripe":
                problems.append("cbg_billing_provider=fake is for tests only")
            if not key.startswith(("sk_live_", "rk_live_")):
                problems.append("cbg_stripe_secret_key must be a live key (sk_live_/rk_live_) in prod")
            if not self.cbg_stripe_webhook_secret.startswith("whsec_"):
                problems.append("cbg_stripe_webhook_secret must be set (whsec_…)")
            if not self.cbg_hub_public_url.startswith("https://"):
                problems.append("cbg_hub_public_url must be https")
            try:
                plans = self.billing_plans
                if any(not p.price_id.startswith("price_") or p.price_id == f"price_{p.key}" for p in plans.values()):
                    problems.append("cbg_billing_plans must use your real Stripe price ids")
            except ValueError as exc:
                problems.append(str(exc))
        if problems:
            raise ValueError("refusing to start in prod: " + "; ".join(problems))
        return self
