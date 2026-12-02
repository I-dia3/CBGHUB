"""Request/response models for the AI gateway (Phase 03, spec §2.3). This is the
v1 AI contract with Branch: ``Source``, ``dropped`` and the error codes
``fair_use_limited``, ``ai_unavailable``, ``unsupported_request``."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.api.schemas import Req

BranchId = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.:-]+$")]
Fingerprint = Annotated[str, StringConstraints(min_length=1, max_length=300)]
Lens = Literal["contradiction", "gap", "logic", "world", "relationship"]


class AnchorIn(Req):
    plot_node_id: BranchId | None = None
    scene_ids: Annotated[list[BranchId], Field(max_length=20)] = []
    entity_type: BranchId | None = None
    entity_id: BranchId | None = None
    field: Annotated[str, StringConstraints(max_length=100)] | None = None
    stage: Annotated[str, StringConstraints(max_length=100)] | None = None


class CanonRefIn(Req):
    entity_type: BranchId
    entity_id: BranchId


class _AiBase(Req):
    project_id: uuid.UUID
    story_id: BranchId | None = None
    universe_id: BranchId | None = None
    writer_input: Annotated[str, StringConstraints(max_length=4000)] | None = None
    # Branch builds the brief and honours send_brief live (D3-7). send_brief=false
    # means no brief at all; with no writer_brief the synced profile is used only
    # when it says include_in_files && send_brief.
    writer_brief: dict[str, Any] | None = None
    send_brief: bool | None = None
    recent_rejections: Annotated[list[Fingerprint], Field(max_length=500)] = []
    client_revision: Annotated[int, Field(ge=0)] | None = None


class AssistIn(_AiBase):
    feature: Annotated[str, StringConstraints(max_length=64)]
    intent: Annotated[str, StringConstraints(max_length=64)]
    anchor: AnchorIn = AnchorIn()
    count: Annotated[int, Field(ge=1, le=20)] | None = None
    thread_id: Annotated[str, StringConstraints(max_length=200)] | None = None


class ConsultIn(_AiBase):
    lens: Lens | Literal["all"] = "all"
    subjects: Annotated[list[CanonRefIn], Field(max_length=20)] = []


class RetrieveIn(Req):
    project_id: uuid.UUID
    query: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    k: Annotated[int, Field(ge=1, le=20)] = 8
    kinds: list[Literal["passage", "record"]] = ["passage", "record"]


class SourceOut(BaseModel):
    """A passage (verbatim excerpt, UTF-16 offsets into the head scene text) or a record id."""

    kind: Literal["passage", "record"]
    story_id: str | None = None
    chapter_id: str | None = None
    scene_id: str | None = None
    excerpt: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    book: int | None = None
    ref: str | None = None
    entity_type: str | None = None
    entity_id: str | None = None
    score: float | None = None


class DroppedOut(BaseModel):
    quotes: int = 0
    out_of_scope: int = 0
    rejected: int = 0
    prose: int = 0
    schema_: int = Field(0, alias="schema", serialization_alias="schema")

    model_config = {"populate_by_name": True}


class AssistOut(BaseModel):
    result: dict[str, Any] = Field(description="Branch AssistantResult wire object (WIRE_SCHEMA)")
    sources: list[SourceOut]
    dropped: DroppedOut
    request_id: str
    model: str
    revision: int
    index_lag: int


class ConsultOut(BaseModel):
    findings: list[dict[str, Any]] = Field(description="Finding drafts: certainty check|gap, verbatim quotes only")
    sources: list[SourceOut]
    dropped: DroppedOut
    request_id: str
    model: str
    revision: int
    index_lag: int


class RetrieveOut(BaseModel):
    sources: list[SourceOut]
    revision: int
    index_lag: int


class IndexStatusOut(BaseModel):
    indexed_revision: int
    head_revision: int
    state: Literal["off", "empty", "updating", "up_to_date", "failed"]
    sources: int
    chunks: int


class ModelOut(BaseModel):
    id: str
    object: Literal["model"] = "model"
    owned_by: str = "cbg"


class ModelListOut(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelOut]
