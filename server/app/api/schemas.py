"""Pydantic v2 request/response models. Every request body forbids extra keys."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, StringConstraints

from app.security.passwords import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH


class Req(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _aware(v: datetime | None) -> datetime | None:
    if v is not None and v.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return v


Password = Annotated[str, Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)]
Hex64 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Token = Annotated[str, StringConstraints(min_length=16, max_length=512, pattern=r"^[A-Za-z0-9_-]+$")]
AppId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
AwareDatetime = Annotated[datetime, AfterValidator(_aware)]

# ------------------------------------------------------------------ customer


# Where to go after sign-in/sign-up (the gateway's ?next=). Validated by the API,
# never trusted: anything not allowed comes back as `return_to: null` (Branch Phase 12, D2).
ReturnTo = Annotated[str, StringConstraints(max_length=2048)]


class RegisterIn(Req):
    email: EmailStr
    password: Password
    display_name: DisplayName
    return_to: ReturnTo | None = None


class LoginIn(Req):
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320)]
    password: Annotated[str, Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)]
    return_to: ReturnTo | None = None


class TokenIn(Req):
    token: Token


class ForgotIn(Req):
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320)]


class ResetIn(Req):
    token: Token
    password: Password


class MePatchIn(Req):
    display_name: DisplayName | None = None
    pen_name: DisplayName | None = None


class EntitlementOut(BaseModel):
    entitled: bool
    code: str | None
    reason: str | None
    message: str | None
    entitlement_ends_at: datetime | None


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    email_verified: bool
    display_name: str
    account_status: str
    subscription_status: str
    trial_ends_at: datetime | None
    past_due_since: datetime | None
    story_cloud_quota: int
    device_seat_limit: int
    created_at: datetime


class StampOut(BaseModel):
    creator_stamp_id: str
    pen_name: str
    public_key: str  # base64url, no padding


class DeviceOut(BaseModel):
    id: uuid.UUID
    app_id: str
    device_name: str
    platform: str
    status: str
    activated_at: datetime
    last_seen_at: datetime | None
    lease_expires_at: datetime | None
    revoked_at: datetime | None


class MeOut(BaseModel):
    user: UserOut
    creator_stamp: StampOut | None
    entitlement: EntitlementOut
    devices: list[DeviceOut]
    support_email: str


class AuthOut(BaseModel):
    user: UserOut
    creator_stamp: StampOut | None
    entitlement: EntitlementOut
    # Login/register only: the validated destination (an in-app path, or an
    # allow-listed app origin such as Branch), or null → the Hub.
    return_to: str | None = None


class AuthorizeIn(Req):
    app_id: AppId
    redirect_uri: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    code_challenge: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
    code_challenge_method: Literal["S256"]
    device_id_hash: Hex64
    device_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    platform: Literal["windows", "macos", "linux"]
    state: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._~-]{8,256}$")]


class AuthorizeOut(BaseModel):
    redirect_to: str


class ActivateIn(Req):
    code: Token
    code_verifier: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._~-]{43,128}$")]
    device_id_hash: Hex64


class RefreshIn(Req):
    device_token: Token
    device_id_hash: Hex64
    app_id: AppId


class LeaseOut(BaseModel):
    lease: str
    device_token: str
    lease_key_id: str
    lease_expires_at: datetime
    entitlement: EntitlementOut
    # Phase 02 (additive): 15-minute bearer token for the sync API
    access_token: str
    access_token_expires_at: datetime


class LicenseKey(BaseModel):
    kid: str
    alg: Literal["Ed25519"]
    public_key: str  # base64url, no padding
    not_before: datetime | None = None
    not_after: datetime | None = None


class LicenseKeysOut(BaseModel):
    keys: list[LicenseKey]


# --------------------------------------------------------------------- staff


class StaffLoginIn(Req):
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320)]
    password: Annotated[str, Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)]
    totp_code: Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")] | None = None


class StaffOut(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    role: str
    capabilities: list[str]


class StatusActionIn(Req):
    action: Literal["pause", "freeze", "unlock", "lockout", "reactivate"]
    reason: Reason
    expected_version: Annotated[int, Field(ge=1)]


class DeviceActionIn(Req):
    reason: Reason
    expected_version: Annotated[int, Field(ge=1)]


class EntitlementsPatchIn(Req):
    reason: Reason
    expected_version: Annotated[int, Field(ge=1)]
    subscription_status: Literal["trial", "active", "past_due", "canceled", "comped"] | None = None
    trial_ends_at: AwareDatetime | None = None
    past_due_since: AwareDatetime | None = None
    device_seat_limit: Annotated[int, Field(ge=0, le=100)] | None = None
    story_cloud_quota: Annotated[int, Field(ge=0, le=100_000)] | None = None


class AuditEntryOut(BaseModel):
    id: int
    occurred_at: datetime
    staff_id: uuid.UUID | None
    actor_email: str
    actor_role: str | None
    category: str
    action: str
    target_type: str | None
    target_user_id: uuid.UUID | None
    target_device_id: uuid.UUID | None
    target_staff_id: uuid.UUID | None
    reason: str | None
    before_state: dict[str, Any] | None
    after_state: dict[str, Any] | None
    ip: str | None
    request_id: str | None
    entry_hash: str  # hex


class AdminUserSummary(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    account_status: str
    subscription_status: str
    creator_stamp_id: str | None
    created_at: datetime


class AdminUserList(BaseModel):
    items: list[AdminUserSummary]
    next_cursor: str | None


class AdminStampOut(BaseModel):
    creator_stamp_id: str
    pen_name: str
    created_at: datetime


class VaultSummaryOut(BaseModel):
    """Counts and sizes only: never titles, paths or content (D-P15)."""

    projects: int
    stories_used: int
    story_cloud_quota: int
    bytes_used: int
    revisions: int
    last_sync_at: datetime | None


class AdminStampKeyOut(BaseModel):
    key_number: int
    status: str
    valid_from: datetime
    retired_at: datetime | None
    compromised_at: datetime | None
    public_key_fingerprint: str


class AiUsageDayOut(BaseModel):
    day: date
    requests: int
    input_tokens: int
    output_tokens: int
    dropped: int
    errors: int
    # Phase 04 (additive)
    characters: int = 0
    cache_hits: int = 0
    images: int = 0


class AiIndexOut(BaseModel):
    """One cloud project's search index: state and counts only (no title, ids or content)."""

    kind: str
    ai_index: bool
    state: str
    sources: int
    chunks: int
    lag: int


class AdminAiOut(BaseModel):
    """Counts, tokens, drops and index status only (D3-15). Never prompts, queries or content."""

    usage: list[AiUsageDayOut]
    index: list[AiIndexOut]
    # Phase 04 (additive): background reviews and speech cache, counts only
    background_jobs: dict[str, int] = {}
    background_results: dict[str, int] = {}
    speech_cache_bytes: int = 0


class AdminBillingEventOut(BaseModel):
    """Ids, types and statuses only (no Stripe payloads)."""

    stripe_event_id: str
    type: str
    status: str
    created: datetime
    processed_at: datetime | None


class AdminSubscriptionOut(BaseModel):
    id: str
    plan_key: str | None
    status: str
    current_period_end: datetime | None
    cancel_at_period_end: bool


class AdminBillingOut(BaseModel):
    managed_by: str
    stripe_customer_id: str | None
    subscription: AdminSubscriptionOut | None
    story_cloud_quota_override: int | None
    device_seat_limit_override: int | None
    events: list[AdminBillingEventOut]
    can_manage: bool


class BillingActionIn(Req):
    reason: Reason
    expected_version: Annotated[int, Field(ge=1)]


class UnmatchedEventsOut(BaseModel):
    items: list[AdminBillingEventOut]


class AppRegistryPatchIn(Req):
    reason: Reason
    tagline: Annotated[str, StringConstraints(max_length=200)] | None = None
    availability: Literal["live", "coming_soon", "hidden"] | None = None
    sort_order: Annotated[int, Field(ge=0, le=10_000)] | None = None
    launch_url: Annotated[str, StringConstraints(max_length=300, pattern=r"^https?://")] | None = None


class AppRegistryOut(BaseModel):
    app_id: str
    display_name: str
    status: str
    tagline: str
    availability: str
    sort_order: int
    launch_url: str | None


class AdminUserDetail(BaseModel):
    user: UserOut
    version: int
    last_login_at: datetime | None
    creator_stamp: AdminStampOut | None
    entitlement: EntitlementOut
    devices: list[DeviceOut]
    active_seats: dict[str, int]
    allowed_status_actions: list[str]
    editable_entitlement_fields: list[str]
    can_manage_devices: bool
    recent_audit: list[AuditEntryOut]
    # Phase 02 (additive)
    vault: VaultSummaryOut | None = None
    stamp_keys: list[AdminStampKeyOut] = []
    can_rotate_stamp: bool = False
    can_mark_compromised: bool = False
    # Phase 03 (additive)
    ai: AdminAiOut | None = None
    # Phase 05 (additive)
    billing: AdminBillingOut | None = None


class AdminActionOut(BaseModel):
    user: AdminUserDetail
    audit: list[AuditEntryOut]


class AuditListOut(BaseModel):
    items: list[AuditEntryOut]
    next_cursor: str | None


class ChainReportOut(BaseModel):
    ok: bool
    checked: int
    first_broken_id: int | None
    problem: str | None
    head_hash: str | None
