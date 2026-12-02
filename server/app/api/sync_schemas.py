"""Request/response models for the sync, provenance and stamp APIs (Phase 02)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.api.schemas import AppId, AwareDatetime, Hex64, Reason, Req

ProjectKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,200}$")]
Path = Annotated[str, StringConstraints(min_length=1, max_length=1024)]


class QuotaOut(BaseModel):
    stories_used: int
    story_cloud_quota: int
    bytes_used: int
    max_blob_bytes: int
    max_project_bytes: int
    max_user_bytes: int


class ProjectCreateIn(Req):
    project_key: ProjectKey
    app_id: AppId = "branch"
    kind: Literal["story", "universe"]
    title: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    story_count: Annotated[int, Field(ge=1, le=10_000)] = 1


class ProjectOut(BaseModel):
    id: uuid.UUID
    project_key: str
    kind: str
    title: str
    story_count: int
    head_revision: int
    head_root: str | None
    last_save_id: str | None
    format_version: int | None
    schema_version: int | None
    app_version: str | None
    total_bytes: int
    created_at: datetime
    updated_at: datetime
    # Phase 03 (additive): "Include in AI" and the search index state (never contents)
    ai_index: bool = True
    ai_state: Literal["off", "empty", "updating", "up_to_date", "failed"] | None = None
    # Phase 04 (additive): opt-in background reviews and how many results wait (a count only)
    ai_background: bool = False
    ai_results_pending: int = 0


class ProjectPatchIn(Req):
    ai_index: bool | None = None
    ai_background: bool | None = None


class ProjectListOut(BaseModel):
    items: list[ProjectOut]


class MissingIn(Req):
    hashes: Annotated[list[Hex64], Field(max_length=2000)]


class MissingOut(BaseModel):
    missing: list[str]


class BlobPutOut(BaseModel):
    sha256: str
    stored: bool  # false when this account already had it (deduplicated)


class EntryIn(Req):
    path: Path
    sha256: Hex64
    size: Annotated[int, Field(ge=0)]


class CommitIn(Req):
    base_revision: Annotated[int, Field(ge=0)]
    idempotency_key: uuid.UUID
    root_hash: Hex64
    entries: Annotated[list[EntryIn], Field(min_length=1, max_length=50_000)]
    client_saved_at: AwareDatetime | None = None


class CommitOut(BaseModel):
    revision: int
    root_hash: str
    replayed: bool


class RevisionOut(BaseModel):
    revision: int
    parent_revision: int
    root_hash: str
    entry_count: int
    total_bytes: int
    story_count: int
    save_id: str | None
    via: str
    created_at: datetime


class RevisionListOut(BaseModel):
    items: list[RevisionOut]


class TreeEntryOut(BaseModel):
    path: str
    sha256: str
    size: int
    kind: str


class TreeRecordOut(BaseModel):
    key: str
    fingerprint: str


class RevisionTreeOut(RevisionOut):
    entries: list[TreeEntryOut]
    records: list[TreeRecordOut]


class ChangeOut(BaseModel):
    key: str
    from_: str | None = Field(alias="from")
    to: str | None

    model_config = {"populate_by_name": True}


class ChangesOut(BaseModel):
    since: int
    head_revision: int
    changes: list[ChangeOut]


class ProvenanceSignIn(Req):
    archive_hash: Hex64
    entry_count: Annotated[int, Field(ge=1)]
    kind: Literal["story", "universe"]
    project_id: ProjectKey
    format_version: int
    schema_version: int
    save_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    app_version: Annotated[str, StringConstraints(min_length=1, max_length=50)]


class ProvenanceSignOut(BaseModel):
    """Write these bytes (base64) as cbg-provenance/manifest.json and signature.json."""

    manifest: str
    signature: str
    creator_stamp_id: str
    stamp_key: int
    signed_at: datetime
    key_certificate: str


class StampKeyOut(BaseModel):
    key_number: int
    public_key: str
    status: str
    valid_from: datetime
    retired_at: datetime | None
    compromised_at: datetime | None
    certificate: str | None


class PublicStampOut(BaseModel):
    creator_stamp_id: str
    pen_name: str
    keys: list[StampKeyOut]


class RegistryOut(BaseModel):
    issued: bool
    signed_at: datetime | None = None
    creator_stamp_id: str | None = None
    stamp_key: int | None = None
    key_status: str | None = None
    signed_after_compromise: bool | None = None


class RotateIn(Req):
    password: Annotated[str, Field(min_length=1, max_length=1024)]


class RotateOut(BaseModel):
    retired_key: int
    active_key: int


class AuthorityKeyOut(BaseModel):
    kid: str
    alg: Literal["Ed25519"]
    public_key: str


class AuthorityKeysOut(BaseModel):
    keys: list[AuthorityKeyOut]


# --- staff --------------------------------------------------------------------


class StampRotateIn(Req):
    reason: Reason
    expected_version: Annotated[int, Field(ge=1)]


class StampCompromiseIn(Req):
    reason: Reason
    expected_version: Annotated[int, Field(ge=1)]
    key_number: Annotated[int, Field(ge=1)]
    compromised_at: AwareDatetime | None = None
