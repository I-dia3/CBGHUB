"""Request/response models for the AI gateway (Phase 03, spec §2.3). This is the
v1 AI contract with Branch: ``Source``, ``dropped`` and the error codes
``fair_use_limited``, ``ai_unavailable``, ``unsupported_request``."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.ai import contract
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


class AgentNamesIn(Req):
    """Phase 16 Stage B: the names the writer chose for their colleagues, so an agent calls itself (and the other) by
    them. Only the pinned contract's ``agent_choices`` are accepted; left out, the defaults."""
    kanu: Annotated[str, StringConstraints(min_length=1, max_length=20)] | None = None
    lead: Annotated[str, StringConstraints(min_length=1, max_length=20)] | None = None

    @model_validator(mode="after")
    def _known(self) -> AgentNamesIn:
        if not contract.names_supported(self.model_dump(exclude_none=True)):
            raise ValueError("not a name Branch offers for this agent")
        return self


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
    names: AgentNamesIn | None = None


class ThreadTurnIn(Req):
    """One turn of the writer's Assistant thread, as Branch holds it now."""
    role: Literal["writer", "assistant"]
    text: Annotated[str, StringConstraints(min_length=1, max_length=2000)]


class PassageIn(Req):
    """Phase 13 Stage 3: the passage a prose edit is about, as the writer's editor holds it now (the synced copy may
    be older). ``start``/``end`` are UTF-16 offsets into the scene; ``base_hash`` is Branch's hash of the scene text."""
    scene_id: BranchId
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(ge=0)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=40_000)]
    base_hash: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class DraftIn(Req):
    """Phase 13 Stage 4: the Brainstorm Lab draft Fit & Ripple reads (Branch sends at most 36,000 characters of it).
    Material for this one request: never stored, logged or indexed."""
    title: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    kind: Literal["chapter", "scene", "event_ending", "free"]
    text: Annotated[str, StringConstraints(min_length=1, max_length=40_000)]


class AssistIn(_AiBase):
    feature: Annotated[str, StringConstraints(max_length=64)]
    intent: Annotated[str, StringConstraints(max_length=64)]
    anchor: AnchorIn = AnchorIn()
    count: Annotated[int, Field(ge=1, le=20)] | None = None
    thread_id: Annotated[str, StringConstraints(max_length=200)] | None = None
    # The thread's last turns (oldest first): a reply typed a moment ago is not in the synced copy yet
    thread_turns: Annotated[list[ThreadTurnIn], Field(max_length=12)] = []
    # Phase 13 Stage 3: the attached passage (prose_edit only) and the names Branch resolved locally
    passage: PassageIn | None = None
    resolved: Annotated[str, StringConstraints(max_length=1000)] | None = None
    # Phase 13 Stage 4: the draft of a Fit & Ripple request (brainstorm/ripple only)
    draft: DraftIn | None = None


class ChatFunctionIn(Req):
    name: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    arguments: Annotated[str, StringConstraints(max_length=20_000)]


class ChatToolCallIn(Req):
    id: BranchId
    type: Literal["function"] = "function"
    function: ChatFunctionIn


class ChatMessageIn(Req):
    """One message of the tool-calling chat (OpenAI format). No system role: the gateway writes the system prompt."""
    role: Literal["user", "assistant", "tool"]
    content: Annotated[str, StringConstraints(max_length=40_000)] | None = None
    tool_calls: Annotated[list[ChatToolCallIn], Field(max_length=16)] = []
    tool_call_id: BranchId | None = None


class ChatToolFunctionIn(Req):
    name: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    description: Annotated[str, StringConstraints(max_length=2000)]
    parameters: dict[str, Any]


class ChatToolIn(Req):
    """One of Branch's chat tools, exactly as Branch's pinned contract defines it (anything else is refused)."""
    type: Literal["function"]
    function: ChatToolFunctionIn


class CanvasSelectionIn(Req):
    """The passage of the canvas the writer attached: UTF-16 offsets into the canvas text, and its words."""
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(ge=0)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=60_000)]


class CanvasIn(Req):
    """Phase 14 Stage 1: the Co-Writing Canvas Kanu writes in (a Brainstorm Lab draft, never canon), as the writer's
    editor holds it now. Material for this one request: never stored, logged or indexed."""
    draft_id: BranchId
    title: Annotated[str, StringConstraints(max_length=200)] = ""
    text: Annotated[str, StringConstraints(max_length=60_000)] = ""
    brief: Annotated[str, StringConstraints(max_length=6_000)] = ""
    selection: CanvasSelectionIn | None = None


class MemoryIn(Req):
    """Phase 14 Stage 1A: what the answering agent remembers of this scope, from the writer's device: its dossier lines
    and its newest conversation gists. Material for this request only: never stored, logged or indexed."""
    dossier: Annotated[list[Annotated[str, StringConstraints(max_length=280)]], Field(max_length=60)] = []
    markers: Annotated[list[Annotated[str, StringConstraints(max_length=280)]], Field(max_length=3)] = []


class DeskNoteIn(Req):
    """One note of the desk digest: who posted it (as the answering agent reads it), its status and age, its text."""
    author: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    status: Literal["open", "pinned"]
    age: Annotated[str, StringConstraints(min_length=1, max_length=12)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=600)]


class DeskIn(Req):
    """Phase 14 Stage 1A: the Desk Notes digest the answering agent reads (at most 15 notes). Never stored or logged."""
    notes: Annotated[list[DeskNoteIn], Field(max_length=15)] = []


class ChatIn(Req):
    """The tool-calling chat (Ask). A synced project by id (series memory from its index); a project that isn't in the
    cloud sends Branch's own ``context`` instead, and nothing of it is kept. Phase 14 Stage 1: ``mode`` "canvas" is Kanu
    in the Co-Writing Canvas: only the canvas tools, and ``canvas`` is required. Phase 14 Stage 1A: ``agent`` is who
    answers: Kanu (Ask, or a canvas from an earlier Branch) or the Lead, who works only in the Brainstorm Desk
    (``mode`` "desk") and canvases, and is never offered a canon tool. ``memory`` and ``desk`` are the agent's own
    memory and the Desk Notes digest, read for this request only."""
    project_id: uuid.UUID | None = None
    story_id: BranchId | None = None
    universe_id: BranchId | None = None
    client_revision: Annotated[int, Field(ge=0)] | None = None
    messages: Annotated[list[ChatMessageIn], Field(min_length=1, max_length=80)]
    # Phase 14 Stage 4: 24, so Kanu's whole Ask set (with the wiki tools, 21 offered) fits with room; a tool outside the
    # offered set is still refused by its hash
    tools: Annotated[list[ChatToolIn], Field(max_length=24)] = []
    tool_choice: Literal["auto", "none"] = "auto"
    anchor: AnchorIn = AnchorIn()
    writer_brief: dict[str, Any] | None = None
    send_brief: bool | None = None
    passage: PassageIn | None = None
    context: Annotated[str, StringConstraints(max_length=60_000)] | None = None
    mode: Literal["ask", "canvas", "desk"] = "ask"
    canvas: CanvasIn | None = None
    agent: Literal["kanu", "lead"] = "kanu"
    memory: MemoryIn | None = None
    desk: DeskIn | None = None
    names: AgentNamesIn | None = None
    # Phase 16 Stage B: the writer will hear the reply (Speak Replies, Live Co-Writer), so it is written for the ear
    spoken: bool = False


class ChatFunctionOut(BaseModel):
    name: str
    arguments: str


class ChatToolCallOut(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: ChatFunctionOut


class ConsultIn(_AiBase):
    lens: Lens | Literal["all"] = "all"
    subjects: Annotated[list[CanonRefIn], Field(max_length=20)] = []


class DescribeImageIn(Req):
    """Branch Gallery (schema 13): one image to describe. Base64 of a PNG, JPEG or WebP of at most 4 MB."""
    image_b64: Annotated[str, StringConstraints(min_length=1, max_length=5_400_000)]
    kind: Literal["character", "world", "location", "event", "plot_node", "faction", "artifact"] | None = None


class DescribeImageOut(BaseModel):
    description: str
    model: Literal["cbg-fast"]
    request_id: str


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


class SideOut(BaseModel):
    """Phase 14 Stage 1A: what the agent posted on the side this round, checked against the pinned side caps (Branch
    stores it on the writer's device). Each item carries only the fields that were given."""
    desk_notes: list[dict[str, Any]] = Field([], description="{text, links?: [{entity_type, entity_id}], supersedes_id?}")
    markers: list[dict[str, Any]] = Field([], description="At most one: {gist, decisions?, rejections?, remember?}")
    thoughts: list[dict[str, Any]] = Field([], description="Lead only: {text, kind: observation|risk|ripple, links?}")
    questions: list[dict[str, Any]] = Field([], description="Lead only, at most 2: {question, options?, why?}")
    dropped: int = Field(0, description="Side calls refused: invalid, over the caps, prose, or not this agent's")


class ChatOut(BaseModel):
    message: str | None = Field(description="The model's words this round (the final reply when there are no tool calls)")
    tool_calls: list[ChatToolCallOut] = Field(description="Calls of the offered tools only; Branch runs them")
    sources: list[SourceOut]
    dropped: DroppedOut
    request_id: str
    model: str
    revision: int | None
    index_lag: int
    rounds: int = Field(description="Rounds of tool calls since the writer's message, before this one")
    side: SideOut | None = Field(None, description="Phase 14 Stage 1A: the side calls, checked and taken out of "
                                 "tool_calls; absent when there were none")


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


# ------------------------------------------------------------------ Phase 04 --


class AuditScopeIn(Req):
    scene_ids: Annotated[list[BranchId], Field(max_length=200)] = []
    chapter_id: BranchId | None = None
    story_id: BranchId | None = None


class AuditIn(Req):
    project_id: uuid.UUID
    scope: AuditScopeIn | Literal["project"] = "project"
    lenses: Annotated[list[Lens], Field(max_length=5)] = []


class AuditJobOut(BaseModel):
    id: uuid.UUID
    trigger: str
    status: str
    target_revision: int
    results: int
    created_at: datetime
    finished_at: datetime | None


class AuditJobsOut(BaseModel):
    items: list[AuditJobOut]


class ResultOut(BaseModel):
    id: uuid.UUID
    kind: Literal["finding", "proposal"]
    job_id: uuid.UUID | None
    revision: int
    created_at: datetime
    item: dict[str, Any] = Field(description="A Phase 11 Finding draft or a Phase 10 wire proposal, valid at the head")


class ResultsOut(BaseModel):
    results: list[ResultOut]
    next: uuid.UUID | None
    revision: int


class AckIn(Req):
    ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=200)]
    outcome: Literal["seen", "accepted", "rejected", "dismissed", "intentional"]


class AckOut(BaseModel):
    updated: int


class VoiceOut(BaseModel):
    id: str
    label: str
    language: str
    gender: str


class VoicesOut(BaseModel):
    voices: list[VoiceOut]


class CastIn(Req):
    narrator: Annotated[str, StringConstraints(max_length=64)] | None = None
    unattributed: Annotated[str, StringConstraints(max_length=64)] | None = None
    characters: dict[BranchId, Annotated[str, StringConstraints(max_length=64)]] = {}


class ScriptIn(Req):
    project_id: uuid.UUID
    scene_id: BranchId
    cast: CastIn | None = None


class ScriptSegmentOut(BaseModel):
    kind: Literal["narration", "dialogue"]
    start: int
    end: int
    speaker: str | None
    voice: str


class ScriptOut(BaseModel):
    scene_id: str
    revision: int
    narrator: str
    unattributed: str
    segments: list[ScriptSegmentOut]


class EntityImageIn(Req):
    project_id: uuid.UUID
    entity_type: Literal["character", "world", "location", "event", "plot_node", "faction", "artifact"]
    entity_id: BranchId
    slot: Literal["image", "map"] = "image"
    style: Annotated[str, StringConstraints(max_length=40)] | None = None
    setting: Annotated[str, StringConstraints(max_length=300)] | None = None
    mood: Annotated[str, StringConstraints(max_length=300)] | None = None
    writer_prompt: Annotated[str, StringConstraints(max_length=2000)] | None = None
    model: Literal["cbg-image", "cbg-image-fast"] = "cbg-image"


class EntityImageOut(BaseModel):
    image_b64: str
    mime_type: Literal["image/png"]
    width: int
    height: int
    byte_size: int
    prompt: str
    style: str
    seed: int
    generator: Literal["provider"]
    slot: Literal["image", "map"]
