from __future__ import annotations

from datetime import date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from ge_api.gate_diagnostics import (
    GateSchemaDiagnostic,
    schema_diagnostics_from_notes,
)
from ge_api.schemas import (
    AuthoringRevisionRead,
    GateRunRequest,
    JobEnvSelectors,
    TaskRead,
    ValidityGateRead,
)
from ge_core.models.catalog import ImageOrigin
from ge_core.models.review import AuthoredRunStatus, ReviewState
from ge_core.models.task import GateError, GateOutcome
from ge_core.ports.runner import RunStatus


def _toml_as_json(value: object) -> object:
    """A parsed TOML value with its dates and times as ISO text, the one JSON form."""
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _toml_as_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_toml_as_json(item) for item in value]
    return value


#: A parsed TOML document as JSON; tomllib and tomlkit return dates JSON lacks.
TomlConfig = Annotated[dict[str, JsonValue], BeforeValidator(_toml_as_json)]

type AuthoringErrorCode = Literal[
    "authoring_not_found",
    "authoring_conflict",
    "revision_conflict",
    "schema_conflict",
    "authoring_validation",
    "request_validation",
    "layered_authoring_unavailable",
    "spend_refused",
    "credential_conflict",
    "gate_run_refused",
    "platform_revalidation_unavailable",
    "required_app_credentials_unsupported",
    "lane_refused",
]


type Aggregation = Literal[
    "weighted_mean", "all_pass", "any_pass", "threshold", "required_pass", "reported"
]


class AuthenticationErrorRead(BaseModel):
    detail: str


class AuthoringDraftRead(BaseModel):
    draft_id: UUID
    base_task_id: UUID | None
    forked_from_digest: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    org: str
    name: str
    current: AuthoringRevisionRead


class AuthoringDraftDetailRead(AuthoringDraftRead):
    contributor_id: str
    updated_at: datetime
    state: ReviewState
    submission_id: UUID | None = None
    author_run_status: AuthoredRunStatus


class AuthoringTreeEntryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    directory: bool
    digest: str | None
    size_bytes: int | None


class AuthoringTreeRead(BaseModel):
    entries: list[AuthoringTreeEntryRead]
    total: int
    limit: int
    offset: int


class AuthoringFileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    revision_id: UUID
    path: str
    content: str


class AuthoringFileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    content: str


class AuthoringConfigOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set", "remove", "insert", "move", "delete"]
    path: list[str | int] = Field(min_length=1)
    value: JsonValue | None = None
    index: int | None = Field(default=None, ge=0)
    from_index: int | None = Field(default=None, ge=0)


class AuthoringFileMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["write_text", "delete"]
    path: str
    content: str | None = None
    mode: Literal["0644", "0755"] | None = None


class AuthoringCompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    schema_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    config_operations: list[AuthoringConfigOperation] = Field(
        default_factory=list, max_length=500
    )
    file_mutations: list[AuthoringFileMutation] = Field(
        default_factory=list, max_length=500
    )


class AuthoringDiagnosticRead(BaseModel):
    severity: Literal["error", "warning", "info"]
    code: str
    message: str
    config_path: list[str | int] | None = None
    file_path: str | None = None
    source: Literal["harbor", "ge_profile", "provider", "authoring"]


class AuthoringPreviewRead(BaseModel):
    task_toml: str
    config: TomlConfig
    diagnostics: list[AuthoringDiagnosticRead]
    valid: bool
    would_change: bool


class AuthoringCompileRead(BaseModel):
    draft: AuthoringDraftRead
    task_toml: str
    config: TomlConfig
    diagnostics: list[AuthoringDiagnosticRead]
    changed: bool


class AuthoringTaskSchemaRead(BaseModel):
    harbor_version: str
    schema_version: str
    schema_digest: str
    root: dict[str, JsonValue]


class DraftEnvironmentPatch(BaseModel):
    """Structured [environment] fields the authoring form may set.

    Deliberately narrower than Harbor's EnvironmentConfig: identity fields
    (org/name) and infrastructure wiring (verifier images, canary) are not
    patchable here -- the form edits what an author owns, nothing else.
    """

    model_config = ConfigDict(extra="forbid")

    docker_image: str | None = None
    cpus: int | None = Field(default=None, ge=1)
    memory_mb: int | None = Field(default=None, ge=1)
    storage_mb: int | None = Field(default=None, ge=1)
    gpus: int | None = Field(default=None, ge=0)
    network_mode: Literal["no-network", "public", "allowlist"] | None = None
    allowed_hosts: list[str] | None = None
    workdir: str | None = None


class DraftConfigPatch(BaseModel):
    """One structured edit to the draft's task.toml.

    Absent fields are left untouched; the write lands as a normal file
    revision through the same path as a raw task.toml edit, so identity
    enforcement and optimistic concurrency apply identically.
    """

    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    description: str | None = Field(default=None, max_length=10_000)
    keywords: list[str] | None = None
    metadata: dict[str, str | int | float | bool] | None = None
    environment: DraftEnvironmentPatch | None = None
    agent_timeout_sec: float | None = Field(default=None, gt=0)
    verifier_timeout_sec: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _require_one_change(self) -> DraftConfigPatch:
        # Same contract as DraftCriterionUpdate: a patch that changes nothing
        # is a caller bug, not a no-op to silently 200.
        changed = self.model_dump(exclude={"expected_revision_id"}, exclude_none=True)
        if not changed:
            raise ValueError("config patch carries no changes")
        return self


class DraftAppSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    base_image_id: UUID
    app_ids: list[UUID]
    wire_state_dumps: bool = True


class AppSelectionBaseImageRead(BaseModel):
    image_id: UUID
    reference: str
    origin: ImageOrigin


class AppSelectionBaseImagesRead(BaseModel):
    items: list[AppSelectionBaseImageRead]


class AppSelectionRead(BaseModel):
    app_slugs: list[str]


class AppSelectionBuildRead(BaseModel):
    status: Literal["ready", "pending", "failed"]
    spec_digest: str | None
    image: str
    error: str | None = None


class DraftAppSelectionRead(BaseModel):
    draft: AuthoringDraftRead
    selection: AppSelectionRead
    build: AppSelectionBuildRead


class JudgeRubricRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    type: Literal["binary", "likert", "numeric"]
    judge: str
    prompt: str
    files: list[str]
    negated: bool
    optional: bool


class DraftCriterionRead(BaseModel):
    """One criterion with its source and supported editing capabilities."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    statement: str
    kind: Literal["programmatic", "judge"]
    path: str
    dimension: str
    function: str
    config: TomlConfig
    weight: float
    rubric: JudgeRubricRead | None
    shared: bool
    editable: bool = True


class RubricDocumentRead(BaseModel):
    """One immutable rubric in its source format."""

    model_config = ConfigDict(from_attributes=True)
    path: str
    content: str


class TaskCriteriaRead(BaseModel):
    """Structured criteria and preserved native rubric documents."""

    model_config = ConfigDict(from_attributes=True)

    aggregation: Aggregation
    criteria: list[DraftCriterionRead]
    rubric_documents: list[RubricDocumentRead] = Field(default_factory=list)


class DraftCriteriaRead(TaskCriteriaRead):
    revision_id: UUID


class TaskVerifierModesRead(BaseModel):
    """Harbor's resolved verifier mode for the task and for each `[[steps]]` entry."""

    task: Literal["shared", "separate"]
    steps: list[Literal["shared", "separate"]]


class TaskWorkspaceRead(BaseModel):
    """Task content and caller capabilities for editing, saving and execution."""

    task: TaskRead
    validity_gate: ValidityGateRead | None
    instruction: str
    task_toml: str
    #: The parsed task.toml, as the draft read states it; None when it does not parse.
    config: TomlConfig | None
    #: None when the pinned Harbor no longer accepts the stored task.toml.
    verifier_modes: TaskVerifierModesRead | None
    criteria: TaskCriteriaRead
    can_edit: bool
    can_save_private: bool = False
    can_run: bool = False
    #: The launch toggle's default from task.toml; None when that file is invalid.
    continue_until_budget: bool | None = None


class DraftCriterionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    statement: str | None = None
    weight: float | None = Field(default=None, ge=0, le=10_000)

    @model_validator(mode="after")
    def require_one_change(self) -> DraftCriterionUpdate:
        if self.statement is None and self.weight is None:
            raise ValueError("criterion update is empty")
        return self


class NewAuthoringDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=10_000)


class ForkAuthoringDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    org: str | None = Field(default=None, min_length=1, max_length=128)


class PrivateVersionCreate(BaseModel):
    """Save the exact revision the owner saw as their private task's next version."""

    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID


class AuthoringErrorRead(BaseModel):
    code: AuthoringErrorCode
    detail: str
    current_revision_id: UUID | None = None


class DraftGateRunRequest(GateRunRequest):
    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    estimated_usd: float | None = Field(
        default=None, ge=0, description="NOP and oracle ladder estimate."
    )
    quality_estimated_usd: float | None = Field(
        default=None, ge=0, description="Claude quality-check estimate."
    )
    max_estimated_usd: float | None = Field(
        default=None,
        ge=0,
        description=(
            "Maximum server estimate confirmed by the caller's preflight. "
            "Admission refuses if current settings exceed it."
        ),
    )


class DraftGateRunRead(BaseModel):
    job_id: UUID
    draft_id: UUID
    revision_id: UUID
    digest: str
    kind: str
    status: str
    estimated_usd: float | None = Field(
        default=None, description="Whole draft-gate workflow estimate."
    )
    quality_estimated_usd: float | None = Field(
        default=None, description="Quality-check allocation within the workflow."
    )
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)


class DraftValidityGateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    revision_id: UUID
    digest: str
    nop_reward: float | None
    oracle_reward: float | None
    nop_exceptions: int | None
    oracle_exceptions: int | None
    gate_error: GateError | None
    canary_present: bool
    schema_valid: bool
    quality_check_passed: bool
    quality_check_job_id: UUID | None = None
    quality_check_status: RunStatus | None = None
    quality_failed_criteria: list[str] = Field(default_factory=list)
    schema_diagnostics: list[GateSchemaDiagnostic] = Field(
        default_factory=list,
        validation_alias=AliasChoices("schema_diagnostics", "quality_check_notes"),
    )
    checked_at: datetime | None
    passed: bool
    outcome: GateOutcome

    @field_validator("schema_diagnostics", mode="before")
    @classmethod
    def parse_schema_diagnostics(cls, value: object) -> object:
        if not isinstance(value, str):
            return [] if value is None else value
        return schema_diagnostics_from_notes(value)


class DraftRevisionGateRead(BaseModel):
    draft_id: UUID
    revision_id: UUID
    sequence: int
    manifest_digest: str
    harbor_digest: str
    estimated_usd: float = Field(
        ge=0,
        description=(
            "Configured total for the next gate when estimate overrides are omitted."
        ),
    )
    active_job_id: UUID | None = None
    active_job_status: RunStatus | None = None
    active_live_trial_ids: list[str]
    validity_gate: DraftValidityGateRead | None = None


class DraftWorkspaceRead(BaseModel):
    draft: AuthoringDraftDetailRead
    parent_task_id: UUID | None
    revision_id: UUID
    sequence: int
    manifest_digest: str
    harbor_digest: str
    forked_from_digest: str | None
    instruction: str
    task_toml: str
    app_slugs: list[str]
    base_image_id: UUID | None
    criteria: TaskCriteriaRead
    estimated_usd: float = Field(ge=0)
    active_job_id: UUID | None = None
    active_job_status: RunStatus | None = None
    active_live_trial_ids: list[str]
    validity_gate: DraftValidityGateRead | None = None
    config: TomlConfig
    tree: AuthoringTreeRead
    diagnostics: list[AuthoringDiagnosticRead] = Field(default_factory=list)
    schema_digest: str
    #: The launch toggle's default from task.toml; None when that file is invalid.
    continue_until_budget: bool | None = None


class ForkDraftLineageRead(BaseModel):
    draft_id: UUID
    contributor_id: str
    org: str
    name: str
    current_revision_id: UUID


class ForkTaskLineageRead(BaseModel):
    task_id: UUID
    contributor_id: str
    org: str
    name: str
    version: int
    digest: str


class TaskForkLineageRead(BaseModel):
    parent_task_id: UUID
    parent_digest: str
    drafts: list[ForkDraftLineageRead]
    tasks: list[ForkTaskLineageRead]
