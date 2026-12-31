"""Wire models -- what the API actually returns.

Separate from both the ORM classes and `ge_core`'s domain models, on purpose.

The ORM classes carry Harbor payloads, foreign keys, and internal columns that
have no business in a response. `ge_core`'s models are the *domain*; they are
shared with the worker and the CLI and must not acquire pagination envelopes or
`_url` fields just because HTTP needs them.

Where a response is genuinely the domain model, it says so by reusing the field
names verbatim -- `TrialRead` is `ge_core.models.trial.TrialRecord` minus the
payload, and keeping the names identical is what lets a caller move between the
two without a translation table.

Every list endpoint returns a `Page`, never a bare array. An endpoint that
returns an unbounded list is a denial of service with good intentions, and
adding pagination to a shipped array response is a breaking change.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import (
    MISSING,
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    RootModel,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    WithJsonSchema,
    computed_field,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from ge_api.analysis_targets import (
    ANALYZE_PLUGIN,
    AnalysisStatus,
    AnalysisTarget,
    IssueState,
    MeasuredVerdict,
    PluginLaunch,
)
from ge_api.custom_benchmark_limits import FORK_BATCH_LIMIT
from ge_api.gate_diagnostics import (
    GateSchemaDiagnostic,
    schema_diagnostics_from_notes,
)
from ge_api.human_review_schemas import HumanReviewOutcome
from ge_api.retry_spend import (
    RETRY_SPEND_DECIMAL_PLACES,
    RETRY_SPEND_MAX_DIGITS,
)
from ge_api.services.effective_effort import effective_effort
from ge_api.services.evaluation_config import (
    NO_STORED_REASON_TEXT,
    UNRECORDED_REASON_TEXT,
)
from ge_api.services.orgs import org_name_problem
from ge_api.services.sandbox_stage import SandboxPhase, SandboxStage
from ge_api.services.trial_analysis import BlockedCode
from ge_cli_core.human_review import MachineResultRole
from ge_cli_core.models.job_env import (
    is_claude_judge_model,
    is_codex_judge_model,
    is_openrouter_judge_route,
)
from ge_cli_core.models.model_providers import (
    CODEX_MODEL_EFFORTS,
    PROXY_PROVIDERS,
    admits_own_key_judge,
    gateway_only_credential_providers,
)
from ge_cli_core.models.model_shapes import (
    CLAUDE_CODE_EFFORT_VALUES,
    MODEL_JUDGE_EFFORT_VALUES,
    agy_model_efforts,
    is_agy_model_id,
    is_cheaperinference_judge_route,
    is_self_hosted_judge_route,
)
from ge_cli_core.repo_manifest import MAX_MANIFEST_PATH, manifest_path
from ge_cli_core.scrubber import without_stray_whitespace
from ge_cli_core.secret_scan import MAX_ALLOW_GLOB_CHARS, MAX_ALLOW_GLOBS
from ge_cli_core.team import (
    TEAM_HARNESS,
    LineupChoices,
    SeatOverride,
    SeatTarget,
    normalize_member_labels,
)
from ge_core.credentials.usage import MAX_STATED_BALANCE, UsageStatus
from ge_core.harbor.harness_releases import VersionCheck
from ge_core.harbor.launch_options import EFFORT_OPTION, GATEWAY_OPTION_PROVIDERS
from ge_core.harbor.provider_support import KeyResolution
from ge_core.harbor.team_environment import (
    DEFAULT_TEAM_AGENTS,
    TEAM_AGENT_ADMITTED_KWARGS,
    TEAM_AGENT_NAME,
)
from ge_core.models.agent_roster import (
    AgentAvailability,
    HarnessRoutingClass,
    HarnessRoutingMechanism,
    ModelCatalogState,
)
from ge_core.models.catalog import ComponentKind, SecurityReviewState
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.load_settings import LOAD_SETTINGS, LoadSettingValues
from ge_core.models.market import CredentialSource
from ge_core.models.review import (
    AuthoredRunStatus,
    ReviewDecision,
    ReviewState,
    SubmissionTarget,
)
from ge_core.models.sampling import SamplingValues, validate_sampling
from ge_core.models.saved_key_routes import SAVED_KEY_NAME_PATTERN
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    ServerKind,
    validate_public_base_url,
)
from ge_core.models.start_env import JUDGE_ENV_PREFIX, LoginPart, SavedLogin, StartEnv
from ge_core.models.task import (
    GateCredentialPolicy,
    GateError,
    GateOutcome,
    GateRung,
    TaskProvenance,
    TaskVisibility,
)
from ge_core.models.trial import (
    CostMeasurementSource,
    RewardStatus,
    validate_reward_outcome,
)
from ge_core.ports.identity import (
    Capability,
    OrganizationKind,
    OrganizationRole,
    Role,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    ModelTarget,
)
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import SystemErrorKind

#: A launch option value as Harbor's flag kinds take it (str, int, bool, enum).
LaunchOptionValue = str | int | bool


class Page[T](BaseModel):
    """One page of results.

    `total` is the unfiltered-by-page count, so a UI can render "1-50 of 812"
    without a second request.
    """

    items: list[T]
    total: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------


class PrincipalRead(BaseModel):
    """Who the server thinks you are.

    Returned by `/health/whoami` because with a dev-header identity (D2) the
    single most common confusion is acting as the wrong fixture user.
    """

    user_id: str
    role: Role
    capabilities: list[Capability]
    display_name: str | None = None


# --------------------------------------------------------------------------
# tasks + bundles (categories C)
# --------------------------------------------------------------------------


class TaskTaxonomyAssignmentRead(BaseModel):
    key: str
    label: str
    primary: bool
    confidence: float = Field(ge=0, le=1)


class RunAdmission(StrEnum):
    """How a version is admitted to run, or what it is missing."""

    IMAGE = "image"
    ACCEPTED = "accepted"
    TRUSTED = "trusted"
    GENERATED = "generated"
    NEEDS_TRUST = "needs_trust"
    NEEDS_REVIEW = "needs_review"
    NEEDS_REVALIDATION = "needs_revalidation"
    NO_BUNDLE = "no_bundle"
    UNINDEXED = "unindexed"


class RunReadinessRead(BaseModel):
    """A pre-run check by the rule a launch applies (`services.run_admission`); lane
    readiness is the launch's own and is not part of it."""

    runnable: bool
    admission: RunAdmission
    reason: str | None = None


def _readiness_required(schema: dict[str, Any]) -> None:
    """Publish `run_readiness` as required and non-null: every task response fills it
    (`task_reads`); only the row-to-model step before that leaves it unset."""
    field = schema["properties"]["run_readiness"]
    (present,) = [
        option for option in field.pop("anyOf") if option.get("type") != "null"
    ]
    field.pop("default", None)
    field.update(present)
    schema.setdefault("required", []).append("run_readiness")


class ForkOriginRead(BaseModel):
    """The origin version a fork follows, from a catch-up or else its lineage, and the
    newest accepted one above it, each only if the reader may open it (`task_reads`)."""

    version: int
    #: Null when the reader can open no newer accepted version, so the fork is current.
    latest_version: int | None = None
    #: The reader owns the fork's newest version and may run the newer origin version.
    can_update: bool = False


class TaskMemberCountsRead(BaseModel):
    """Viewer-scoped counts requested for a canonical dataset's task page."""

    run_count: int
    graded_trial_count: int


class TaskRead(ORMModel):
    model_config = ConfigDict(
        from_attributes=True, json_schema_extra=_readiness_required
    )

    task_id: UUID
    org: str
    name: str
    version: int
    #: Harbor's content digest -- the identity, and what trials join on.
    digest: str
    #: Where the bytes live in object storage. An address, not an identity.
    archive_digest: str | None
    state: ReviewState
    #: Commercial eligibility (SPEC 8.6), orthogonal to `state`. Exposed
    #: because the task explorer lists the benchmark corpus and the catalog
    #: must not -- one field answers both, and hiding it would leave the
    #: frontend guessing from the contributor id.
    provenance: TaskProvenance
    #: Who may read this version (D17, R1). Exposed because the author's own
    #: task list has to show which of their drafts are still private, and
    #: because a client that cannot see the value would have to infer it from
    #: whether a request 404s.
    visibility: TaskVisibility
    contributor_id: str
    #: The digest this version was forked from (SPEC 8.4g), or null. A digest
    #: rather than a task id: diagnostics join parent to fork by digest.
    forked_from_digest: str | None
    title: str
    summary: str | None
    domain: str | None
    category: str | None
    domains: list[TaskTaxonomyAssignmentRead] = Field(default_factory=list)
    capabilities: list[TaskTaxonomyAssignmentRead] = Field(default_factory=list)
    environments: list[TaskTaxonomyAssignmentRead] = Field(default_factory=list)
    difficulty: str | None
    tags: list[str]
    profile_version: str | None
    task_format_version: str | None
    has_structured_prompt: bool
    has_golden_trajectory: bool
    app_slugs: list[str]
    created_at: datetime
    superseded_by_task_id: UUID | None
    author_run_status: AuthoredRunStatus | None = None
    #: Whether this version may run: unset only between the row and `task_reads`,
    #: which fills it on every response, so the published schema requires it.
    run_readiness: RunReadinessRead | None = None
    #: The published benchmark a fork's lineage leads to, from `task_reads`; else null.
    source_benchmark: str | None = None
    #: A fork's origin versions, from `task_reads`; null on a non-fork, or when the
    #: reader cannot open the origin version.
    fork_origin: ForkOriginRead | None = None
    #: Present only when a dataset-scoped task search explicitly requests counts.
    member_counts: TaskMemberCountsRead | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.org}/{self.name}"


GateRungName = Literal["nop", "oracle", "check"]
GateRungStatus = Literal["not_run", "pending", "running", "pass", "fail", "void"]
QualityCheckOutcome = Literal["pass", "fail", "not_applicable"]


class ValidityGateRungRead(BaseModel):
    """One gate rung's latest server-owned lifecycle and evidence state."""

    rung: GateRungName
    status: GateRungStatus
    job_id: UUID | None = None
    trial_id: UUID | None = None
    environment: str | None = None
    region: str | None = None


class QualityCheckCriterionRead(BaseModel):
    """One bounded criterion from Harbor's retained analyze report."""

    id: str
    outcome: QualityCheckOutcome
    explanation: str | None


class QualityCheckReportRead(BaseModel):
    """The normalized Harbor analyze report retained for a completed check."""

    trial_id: UUID
    agent: str
    model: str
    criteria: list[QualityCheckCriterionRead]


class ValidityGateRead(ORMModel):
    """The public, categorical view of the recorded SPEC 3.4 gate.

    `nop_reward` and `oracle_reward` are nullable and that nullability is
    meaningful: NULL means the check has not run, which is different from
    having run and failed. A client that renders them as 0 is wrong.

    `outcome` exists so no client has to work that out for itself. It is the
    server's reading of the row in SPEC 8.4b's vocabulary, and it is the field a
    UI should branch on -- a void trial produced no reward file and must not be
    drawn as a zero (R9).

    Free-text ``gate_error_detail`` and ``quality_check_notes`` deliberately
    remain internal ORM columns. Runner, verifier, provider, and bundle
    diagnostics can contain paths or credential material. Live authorized
    responses expose only the error enum, check booleans, and
    ``schema_diagnostics`` values mapped from the server's fixed ingest errors;
    the public static snapshot deliberately omits even that authoring aid.
    """

    task_id: UUID
    digest: str
    nop_reward: float | None
    oracle_reward: float | None
    nop_exceptions: int | None
    oracle_exceptions: int | None
    gate_error: GateError | None
    canary_present: bool
    schema_valid: bool
    quality_check_passed: bool
    schema_diagnostics: list[GateSchemaDiagnostic] = Field(
        default_factory=list,
        validation_alias=AliasChoices("schema_diagnostics", "quality_check_notes"),
        description=(
            "Safe categories derived only from fixed bundle-schema errors. "
            "Raw quality notes are never returned."
        ),
    )
    checked_at: datetime | None
    passed: bool
    outcome: GateOutcome
    rungs: list[ValidityGateRungRead] = Field(default_factory=list)
    quality_report: QualityCheckReportRead | None = None

    @field_validator("schema_diagnostics", mode="before")
    @classmethod
    def parse_schema_diagnostics(cls, value: object) -> object:
        if not isinstance(value, str):
            return [] if value is None else value
        return schema_diagnostics_from_notes(value)

    @model_validator(mode="after")
    def suppress_stale_schema_diagnostics(self) -> ValidityGateRead:
        if self.schema_valid:
            self.schema_diagnostics = []
        return self


class CredentialProvenanceRungRead(BaseModel):
    """Credential snapshots captured for one immutable gate rung."""

    rung: GateRung
    job_credential_source: CredentialSource | None
    trial_credential_source: CredentialSource | None


class CredentialProvenanceRead(BaseModel):
    """Fail-closed commercial provenance for exact gate evidence."""

    status: Literal["recorded", "not_recorded"] = "not_recorded"
    evidence_history_id: UUID | None = None
    #: True when every rung's provenance was recorded. Since the 2026-08-26
    #: ruling that includes both BYO tiers -- a contributor's own credential is
    #: what the platform is *for*, so what this now reports is whether the
    #: evidence is attributable at all, not which tier paid.
    commercial_delivery_eligible: bool = False
    rungs: list[CredentialProvenanceRungRead] = Field(default_factory=list)


class TaskDetail(TaskRead):
    """A task plus everything a detail page needs in one round trip."""

    can_save_private: bool = False
    can_run: bool = False
    can_run_gate: bool = False

    validity_gate: ValidityGateRead | None = None
    credential_provenance: CredentialProvenanceRead = Field(
        default_factory=CredentialProvenanceRead
    )
    #: Legacy field. Use the authenticated task archive endpoint.
    bundle_url: str | None = None


def _unset_level() -> Any:
    """An optional judge level that a dump leaves out when no level is named."""
    return Field(default=None, exclude_if=lambda value: value is None)


class NoJobEnvSelectors(BaseModel):
    """The default: no per-job selector overrides."""

    model_config = ConfigDict(extra="forbid")


class ClaudeJobEnvSelectors(BaseModel):
    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: Literal["claude-code"]


class CodexJobEnvSelectors(BaseModel):
    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: Literal["codex"]


class CodexModelJobEnvSelectors(BaseModel):
    """codex with a pinned judge model from the account catalog.

    The catalog is queryable (`codex debug models`), not freezable -- the
    frozen `gpt-5.2` literal this replaced rotted into an account-side 400.
    Shape-validated here; catalog membership is the judge-catalog endpoint's
    business.
    """

    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: Literal["codex"]
    REWARDKIT_MODEL: str
    CODEX_MODEL_EFFORT: str | None = _unset_level()

    @field_validator("REWARDKIT_MODEL")
    @classmethod
    def _shaped_codex_model(cls, value: str) -> str:
        # Message must not restate any supplied value.
        if not is_codex_judge_model(value):
            raise ValueError(
                "REWARDKIT_MODEL is not an admissible model slug for the "
                "named judge backend"
            )
        return value

    @field_validator("CODEX_MODEL_EFFORT")
    @classmethod
    def _reviewed_codex_effort(cls, value: str | None) -> str | None:
        if value is not None and value not in CODEX_MODEL_EFFORTS:
            raise ValueError("CODEX_MODEL_EFFORT is not a supported Codex level")
        return value


class ClaudeModelJobEnvSelectors(BaseModel):
    """claude-code with a model from the live account catalog."""

    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: Literal["claude-code"]
    REWARDKIT_MODEL: str
    CLAUDE_CODE_MODEL_EFFORT: str | None = _unset_level()

    @field_validator("CLAUDE_CODE_MODEL_EFFORT")
    @classmethod
    def _reviewed_claude_effort(cls, value: str | None) -> str | None:
        """A level `claude --effort` takes, or none."""
        if value is not None and value not in CLAUDE_CODE_EFFORT_VALUES:
            raise ValueError("CLAUDE_CODE_MODEL_EFFORT is not a supported Claude level")
        return value

    @field_validator("REWARDKIT_MODEL")
    @classmethod
    def _reviewed_for_claude(cls, value: str) -> str:
        # The message must not restate any supplied value (the judge name
        # included) -- `_validation_error_without_echo` keeps `msg` verbatim.
        if not is_claude_judge_model(value):
            raise ValueError(
                "REWARDKIT_MODEL is not reviewed for the named judge backend"
            )
        return value


class AgyJobEnvSelectors(BaseModel):
    """`agy`, registered by the pinned RewardKit fork alongside the other two."""

    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: Literal["agy"]


class AgyModelJobEnvSelectors(BaseModel):
    """agy with a pinned judge model, shape-validated (462: a frozen list went
    stale); `AGY_MODEL_EFFORT` is required for a tier-suffixed slug, else refused."""

    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: Literal["agy"]
    REWARDKIT_MODEL: str
    AGY_MODEL_EFFORT: str | None = _unset_level()

    @model_validator(mode="after")
    def _measured_pairing(self) -> AgyModelJobEnvSelectors:
        # Messages must not restate any supplied value (the judge name
        # included) -- `_validation_error_without_echo` keeps `msg` verbatim.
        if not is_agy_model_id(self.REWARDKIT_MODEL):
            raise ValueError(
                "REWARDKIT_MODEL is not an admissible model slug for the "
                "named judge backend"
            )
        # No level named: submit fills the default (`with_default_judge_effort`),
        # and `build_job_env` still refuses a tiered slug left without one.
        if self.AGY_MODEL_EFFORT is None:
            return self
        required = agy_model_efforts(self.REWARDKIT_MODEL)
        if not required:
            raise ValueError("this slug rejects an effort argument")
        if self.AGY_MODEL_EFFORT not in required:
            raise ValueError("AGY_MODEL_EFFORT must be the slug's measured effort")
        return self


class OpenRouterJudgeJobEnvSelectors(BaseModel):
    """A provider LLM judge: `openrouter/<vendor>/<model>` goes to rewardkit's
    LLMJudge (litellm routing -- the same consumer as its shipped default).
    Takes no REWARDKIT_MODEL, the route IS the model pick; REWARDKIT_JUDGE_EFFORT
    sets its level.
    """

    model_config = ConfigDict(extra="forbid")

    REWARDKIT_JUDGE: str
    REWARDKIT_JUDGE_EFFORT: str | None = _unset_level()

    @field_validator("REWARDKIT_JUDGE_EFFORT")
    @classmethod
    def _reviewed_model_judge_effort(cls, value: str | None) -> str | None:
        """A level LiteLLM's `REASONING_EFFORT` takes, or none."""
        if value is not None and value not in MODEL_JUDGE_EFFORT_VALUES:
            raise ValueError("REWARDKIT_JUDGE_EFFORT is not a supported judge level")
        return value

    @field_validator("REWARDKIT_JUDGE")
    @classmethod
    def _shaped_route(cls, value: str) -> str:
        # Message must not restate the supplied value.
        if not (
            is_openrouter_judge_route(value)
            or is_self_hosted_judge_route(value)
            or is_cheaperinference_judge_route(value)
            or admits_own_key_judge(value)
        ):
            raise ValueError(
                "REWARDKIT_JUDGE must be a CLI judge name, an "
                "openrouter/<vendor>/<model> route, a self-hosted openai/sh-… "
                "route, an openai/cheaperinference/<model> route, or an "
                "openai/byok/<provider>/<model> route"
            )
        return value


type JobEnvSelectorVariant = (
    NoJobEnvSelectors
    | ClaudeModelJobEnvSelectors
    | ClaudeJobEnvSelectors
    | CodexModelJobEnvSelectors
    | CodexJobEnvSelectors
    | AgyModelJobEnvSelectors
    | AgyJobEnvSelectors
    | OpenRouterJudgeJobEnvSelectors
)


class JobEnvSelectors(RootModel[JobEnvSelectorVariant]):
    """The complete selector objects accepted by API and runner."""

    root: JobEnvSelectorVariant = Field(default_factory=NoJobEnvSelectors)

    def as_mapping(self) -> dict[str, str]:
        # exclude_none: the agy model variant's absent effort is "not sent",
        # never AGY_MODEL_EFFORT=null in the persisted mapping.
        return self.root.model_dump(mode="json", exclude_none=True)

    @classmethod
    def from_mapping(cls, env: dict[str, str]) -> JobEnvSelectors:
        return cls.model_validate(env)


class GateRunRequest(BaseModel):
    """Ask for a server-side validity gate run on one task version.

    `estimated_usd` is a required judgement, not a default of zero. The
    pre-flight ceiling check is the only point at which spend can still be
    refused (SPEC 5.5), and `check_ceiling` with an estimate of 0.0 always
    allows -- so a zero default would make the refusal ceremonial. Nullable
    means "use the server's configured estimate for a two-rung gate", which is
    a real answer; zero would be a claim that the run is free.
    """

    estimated_usd: float | None = Field(default=None, ge=0)
    #: The check rung's own estimate (ticket 135), metered separately because
    #: it is a separate job queued minutes later. Null means "use the server's
    #: configured estimate"; it is ignored entirely when the caller holds no
    #: credential the check agent can authenticate with, since then the ladder
    #: stops at oracle and there is nothing to price.
    quality_estimated_usd: float | None = Field(default=None, ge=0)
    credential_policy: GateCredentialPolicy = GateCredentialPolicy.AUTO
    #: Parity with `POST /jobs` and with both CLI verbs. Without these the
    #: 409 this route returns ("name one explicitly with credential_id") named
    #: a field the request had no way to carry, so an R27 user holding two
    #: subscriptions could not gate a task at all over HTTP.
    credential_id: UUID | None = None
    judge_credential_id: UUID | None = None
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)

    @model_validator(mode="after")
    def platform_policy_excludes_byo_credentials(self) -> GateRunRequest:
        if self.credential_policy is GateCredentialPolicy.OWNER_KEYS_REQUIRED and (
            self.credential_id is not None or self.judge_credential_id is not None
        ):
            raise ValueError(
                "owner_keys_required cannot be combined with BYO credential ids"
            )
        return self


class GateRunRead(BaseModel):
    """A queued gate run. The gate *result* is on `GET /tasks/{id}`."""

    job_id: UUID
    task_id: UUID
    #: The digest the run was aimed at. A result that lands against a different
    #: one is refused rather than written, so this is the value to quote when
    #: asking why a gate run produced nothing.
    digest: str
    kind: str
    status: str
    estimated_usd: float | None = None
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)


class HarborChecksRequest(BaseModel):
    """Press Harbor checks: nop, oracle, analyze, check and lint, in order."""

    model_config = ConfigDict(extra="forbid")

    #: The draft revision the presser saw; required for a draft, unused for a task.
    expected_revision_id: UUID | None = None
    judge_credential_id: UUID | None = None
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)


class HarborChecksLineRead(BaseModel):
    """One numbered line of the report card; `passed` is null until it ran."""

    number: int
    step: str
    label: str
    passed: bool | None
    result: str


class HarborChecksRunRead(BaseModel):
    """The latest run behind a card: its lines and the evidence each one read."""

    job_id: UUID
    digest: str
    agent: str
    model: str
    harbor_version: str
    job_status: str
    created_at: datetime
    recorded_at: datetime | None
    lines: list[HarborChecksLineRead]
    #: The tail's report: analyze per trial, check per criterion, lint findings.
    report: dict[str, Any] | None
    nop_trial_id: UUID | None
    oracle_trial_id: UUID | None
    #: The judge the grader ran with ("claude-code claude-sonnet-5-5 medium"), or None.
    judge: str | None = None
    #: The task's grader calls an AI judge, so a run with no judge cannot score it;
    #: None for a run pressed before this was recorded.
    judge_needed: bool | None = None


class HarborChecksRead(BaseModel):
    """A version's report card, readable by anyone who can see the version."""

    state: Literal["none", "running", "failed_lines", "passed"]
    #: The caller may press now: allowed to run, nothing running, not all passed.
    can_run: bool
    #: The caller may press under the switch with a pick in place (Settings, Plugins).
    has_pick: bool = False
    #: Why they may not, in the plugins' words: switched off, admins only, no pick.
    refusal: str | None = None
    estimated_usd: float
    run: HarborChecksRunRead | None = None


HarnessVersionPicks = dict[
    Annotated[str, StringConstraints(min_length=1, max_length=200)],
    Annotated[str, StringConstraints(min_length=1, max_length=64)],
]


#: Harness -> whether that agent compacts at 90% of the model's frozen window; an
#: agent left out is off, so a request states only what is on.
CompactionChoices = dict[
    Annotated[str, StringConstraints(min_length=1, max_length=200)], bool
]


class ModelTargetRequest(BaseModel):
    """An exact target a launch names, parsed into the id ModelTarget holds."""

    model_config = ConfigDict(extra="forbid")

    harness: str = Field(min_length=1, max_length=200)
    provider_model_id: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _as_model_target(self) -> Self:
        """Refuse what ModelTarget refuses here, as a 422; store the id it keeps."""
        # Round completion rebuilds stored targets, which their launch already built
        # as ModelTargets; no client sends both `x` and `openrouter/x` in one launch.
        self.provider_model_id = ModelTarget(
            self.harness, self.provider_model_id
        ).provider_model_id
        return self


def _lane_provider_schema(schema: dict[str, Any]) -> None:
    """OpenAPI lists the registry's providers without a second literal."""
    from ge_api.services.run_group_lanes import lane_providers

    schema["enum"] = list(lane_providers())


class SandboxSelection(BaseModel):
    """Where the trial runs (121): a registered execution lane by provider.
    Names only, never credentials; estate names default from configuration."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(default="docker", json_schema_extra=_lane_provider_schema)
    project_id: str | None = Field(default=None, max_length=64)
    region: str | None = Field(default=None, max_length=32)
    machine_type: str | None = Field(
        default=None, max_length=64, pattern=r"^[a-z][a-z0-9-]{1,62}$"
    )
    #: `STANDARD` (default) or `SPOT`; spot needs PREEMPTIBLE_CPUS quota.
    provisioning_model: Literal["STANDARD", "SPOT"] | None = None
    #: GCP Batch boot disk in GB (415); the worker default applies when absent.
    #: Google's stock Batch image is 30 GB, so nothing smaller can boot.
    disk_gb: int | None = Field(default=None, ge=30, le=2000)

    @field_validator("provider")
    @classmethod
    def provider_is_a_registered_lane(cls, value: str) -> str:
        from ge_api.services.run_group_lanes import lane_providers

        if value not in lane_providers():
            raise ValueError(f"unknown execution lane {value!r}")
        return value

    @model_validator(mode="after")
    def gcpbatch_names_its_estate(self) -> SandboxSelection:
        if self.provider != "gcpbatch" and (
            self.project_id or self.region or self.machine_type
        ):
            raise ValueError(
                f"sandbox {self.provider} takes no project, region, or machine"
            )
        if self.provisioning_model is not None:
            from ge_api.services.run_group_lanes import lane_for

            if not lane_for(self.provider).takes_provisioning_model:
                raise ValueError(f"sandbox {self.provider} takes no provisioning model")
        if self.disk_gb is not None:
            from ge_api.services.run_group_lanes import lane_for

            if not lane_for(self.provider).sizes_boot_disk:
                raise ValueError(f"sandbox {self.provider} sizes its own storage")
        return self

    def kwargs(self) -> dict[str, str | int]:
        if self.provider != "gcpbatch":
            return {}
        out: dict[str, str | int] = {
            k: v
            for k, v in (("project_id", self.project_id), ("region", self.region))
            if v
        }
        if self.machine_type:
            out["machine_type"] = self.machine_type
        if self.provisioning_model:
            out["provisioning_model"] = self.provisioning_model
        if self.disk_gb is not None:
            out["disk_gb"] = self.disk_gb
        return out


class TeamLaunchConfig(BaseModel):
    """Per-job team runner sizing and hub proxy dollar caps (`TeamEnvironment`)."""

    model_config = ConfigDict(extra="forbid")

    n_agents: int = Field(default=DEFAULT_TEAM_AGENTS, ge=1)
    budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    agent_budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    hub_cpus: int | None = Field(default=None, ge=1)
    # Upstream minimum in `multi_agent_harness/harbor/environment.py:236`.
    hub_memory_mb: int | None = Field(default=None, ge=512)

    def as_env_kwargs(self) -> dict[str, Any]:
        """Return non-null `TeamEnvironment` kwargs for `harbor_job_config`."""
        out: dict[str, Any] = {"n_agents": self.n_agents}
        if self.budget_usd is not None:
            out["budget_usd"] = self.budget_usd
        if self.agent_budget_usd is not None:
            out["agent_budget_usd"] = self.agent_budget_usd
        if self.hub_cpus is not None:
            out["hub_cpus"] = self.hub_cpus
        if self.hub_memory_mb is not None:
            out["hub_memory_mb"] = self.hub_memory_mb
        return out


class StartShLaunchRequest(BaseModel):
    """Run the task's own `start.sh` on the run's machine."""

    model_config = ConfigDict(extra="forbid")

    #: What `start.sh` gets, word for word; empty starts a live run unless
    #: `literal_args` is true.
    args: list[str] = Field(default_factory=list)
    #: Pass `args` as given even when empty, without adding Harbor flags.
    literal_args: bool = Field(default=False, exclude_if=lambda value: not value)
    #: The names of its `.env`, each a saved login of the caller's or a plain value.
    env: StartEnv = Field(default_factory=dict)


class JobSubmitRequest(BaseModel):
    """Ask for one Harbor run against one stored task version (SPEC 8.7).

    `agents` is Harbor's fan-out dimension and it stays a list here for exactly
    that reason: a caller asking for two agents is asking Harbor for two trials,
    which is Harbor's concern, not a loop of ours (D11). Same for `models` and
    `n_attempts` -- they are passed through into the `JobConfig` untouched.

    The server always computes a conservative fan-out estimate. A caller may
    supply a larger `estimated_usd` when it knows this task will cost more, but
    zero can never lower the server estimate and bypass the spend ceiling.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: UUID | None = None
    draft_id: UUID | None = None
    expected_revision_id: UUID | None = None
    agents: list[str] = Field(default_factory=list)
    models: list[str] | None = None
    #: Launch options for the one native agent, keyed by Harbor kwarg; the roster's
    #: `launch_options` says what each agent accepts (launch-options layer 2).
    agent_options: dict[str, LaunchOptionValue] = Field(
        default_factory=dict, max_length=16
    )
    #: Alias for `agent_options[<effort kwarg>]`, kept one release for callers.
    model_effort: str | None = Field(default=None, min_length=1, max_length=32)
    #: Per agent: true sets its harness's own compaction at 90% of the model's
    #: window; false or left out sends no setting. Never part of scoring.
    compaction: CompactionChoices = Field(default_factory=dict, max_length=32)
    #: Harness -> picked CLI release; a pickable harness left out takes the newest.
    harness_versions: HarnessVersionPicks = Field(default_factory=dict, max_length=32)
    targets: list[ModelTargetRequest] | None = Field(default=None, max_length=32)
    #: Explicit platform route. Omitted preserves direct/BYO selection.
    gateway: Literal["litellm"] | None = None
    n_attempts: int = Field(default=1, ge=1)
    estimated_usd: float | None = Field(default=None, ge=0)
    #: Run on one of the caller's own stored credentials (SPEC 5.3c, D14).
    #:
    #: Null does **not** mean platform-metered: it means "pick mine", and the
    #: server selects the caller's unambiguous credential for the agents named,
    #: leaving the run unattributed when there is no unambiguous answer.
    #: Naming an id is how a contributor with several says which subscription
    #: this run should bill.
    credential_id: UUID | None = None
    #: The credential the verifier's *judge* authenticates with (R24, R27).
    #:
    #: **Never auto-selected, only named.** It is the rubric that picks the
    #: judge model, and we do not parse rubrics -- guessing "their other
    #: credential" would bill a subscription the submitter never pointed at
    #: this run. Omitting it on a judged task is what produces rewardkit's
    #: `Missing credentials` failure, which is why it is a first-class field
    #: rather than something to discover.
    judge_credential_id: UUID | None = None
    #: Reviewed per-job selectors. Only exact shared-registry name/value pairs
    #: are accepted; credentials and arbitrary strings belong elsewhere.
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)
    #: Execution site. Omitted means the worker's own default lane.
    sandbox: SandboxSelection | None = None
    #: Skill folders every agent runs with in place of the task image's own.
    skill_overlay_id: UUID | None = None
    #: Team runner sizing and hub proxy dollar caps (`agents=["team-agent"]` only).
    team: TeamLaunchConfig | None = None
    #: The task's own team in one of these lineups; more go to `POST /run-groups`.
    team_lineup: LineupChoices | None = None
    #: Seat or profile name -> the caller's saved key for every seat it runs.
    profile_credentials: dict[str, UUID] = Field(default_factory=dict)
    #: Set only by the version's own contributor; its `team_lineup` changes the agents
    #: it names in the run's copy of the roster, and the launcher keeps the others.
    start_sh: StartShLaunchRequest | None = None

    @model_validator(mode="after")
    def exact_target_matrix_or_legacy_fanout(self) -> JobSubmitRequest:
        """Validate task selection and the shared launch-option routing policy."""
        draft_selector = (
            self.draft_id is not None or self.expected_revision_id is not None
        )
        if (self.task_id is None) == (self.draft_id is None) or (
            draft_selector
            and (self.draft_id is None or self.expected_revision_id is None)
        ):
            raise ValueError(
                "provide task_id or draft_id with expected_revision_id, but not both"
            )
        if self.start_sh is not None:
            if self.task_id is None or self.agents != [TEAM_HARNESS]:
                raise ValueError(
                    f"start_sh runs a stored task with agents=['{TEAM_HARNESS}']"
                )
            beside = {
                "task_id",
                "agents",
                "sandbox",
                "estimated_usd",
                "start_sh",
                "team_lineup",
                # The judge, for our grader or, as names, for the launcher's own. Review
                # finding (its login is in the secret the launcher's machine can read)
                # shown invalid: only the person who added the version launches it, and
                # the login, or the gateway key made from it, spends that person's own.
                "env",
                "judge_credential_id",
            }
            ignored = [
                name
                for name, field in type(self).model_fields.items()
                if name not in beside
                and getattr(self, name) != field.get_default(call_default_factory=True)
            ]
            for agent, seat in (
                self.team_lineup.seats.items() if self.team_lineup else ()
            ):
                if isinstance(seat, SeatOverride):
                    ignored.append(f"override of agent {agent!r}")
                if isinstance(seat, SeatTarget):
                    named = seat.options.keys() - {EFFORT_OPTION}
                    if seat.compaction is not None:
                        named.add("compaction")
                    if seat.gateway and seat.credential_id is None:
                        named.add("gateway")
                    ignored += [f"{name} of agent {agent!r}" for name in named]
            if ignored:
                raise ValueError(f"start.sh never sees {', '.join(sorted(ignored))}")
            return self
        if names_a_team(self):
            if self.n_attempts != 1:
                raise ValueError(
                    "a team job runs one round; launch more through POST /run-groups"
                )
            return self
        if self.targets:
            if self.agents or self.models:
                raise ValueError("targets cannot be combined with agents or models")
            if self.estimated_usd is not None:
                raise ValueError("exact targets use the server price snapshot estimate")
        elif not self.agents:
            raise ValueError("a job needs agents or an exact target matrix")
        if self.team is not None and self.agents != [TEAM_AGENT_NAME]:
            raise ValueError("team options apply only to agents=['team-agent']")
        require_valid_launch_options(self)
        return self

    @property
    def seat_credential_ids(self) -> list[UUID]:
        """Every saved key this launch names for a team seat."""
        return named_seat_keys(self)


class RunGroupAllSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["all"]


#: The most tasks one run group's subset may name; round completion splits by it.
RUN_GROUP_SUBSET_LIMIT = 500
#: The targets one group holds, as exact models or as team lineups.
RUN_GROUP_TARGET_LIMIT = 32


class RunGroupSubsetSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["subset"]
    task_ids: list[UUID] = Field(min_length=1, max_length=RUN_GROUP_SUBSET_LIMIT)

    @field_validator("task_ids")
    @classmethod
    def task_ids_are_unique(cls, value: list[UUID]) -> list[UUID]:
        if len(set(value)) != len(value):
            raise ValueError("task_ids must be unique")
        return value


RetrySpendCeiling = Annotated[
    Decimal,
    Field(
        ge=0,
        max_digits=RETRY_SPEND_MAX_DIGITS,
        decimal_places=RETRY_SPEND_DECIMAL_PLACES,
    ),
]


class RunGroupAutomaticRetryPolicy(BaseModel):
    """Extra retry spend beyond the launch's own attempts, frozen at submit. 194:
    `None` derives launch cost x `max_retries`; an explicit `0` adds nothing."""

    model_config = ConfigDict(extra="forbid")

    max_retries: int = Field(default=1, ge=0, le=8)
    spend_ceiling_usd: RetrySpendCeiling | None = None


class RunGroupAutomaticRetryPolicyRead(BaseModel):
    """Stored retry authority, including values accepted by older releases."""

    max_retries: int = Field(ge=0)
    spend_ceiling_usd: Decimal = Field(ge=0, allow_inf_nan=False)


class SkillOverlayRead(BaseModel):
    """Uploaded skill folders a run may inject in place of its task image's own."""

    model_config = ConfigDict(from_attributes=True)

    overlay_id: UUID
    label: str | None = None
    folders: list[str]
    file_count: int = Field(ge=1)
    unpacked_bytes: int = Field(ge=0)
    manifest_digest: str
    created_at: datetime


class GithubStartRead(BaseModel):
    """Where to send a user: GitHub's sign-in, or the App's install page; both carry a
    `state` only this caller can complete."""

    authorize_url: str
    install_url: str


class GithubConnectRequest(BaseModel):
    """What GitHub's post-install redirect carried back."""

    code: str = Field(min_length=1, max_length=200)
    #: The `state` the caller's own start URL carried, returned by GitHub.
    state: str = Field(min_length=1, max_length=200)


class GithubRepositoryRead(BaseModel):
    """A repository the caller reaches through an installation."""

    model_config = ConfigDict(from_attributes=True)

    github_repo_id: int
    full_name: str
    default_branch: str
    private: bool
    #: Not listed by the caller's previous connect for this installation.
    added: bool = False


class GithubInstallationRead(BaseModel):
    """One installation the caller proved access to, and what they reach in it."""

    installation_id: int
    account_login: str
    account_type: str
    repositories: list[GithubRepositoryRead]


class GithubConnectRead(BaseModel):
    """Every installation of the App the caller may use; empty until it is installed."""

    installations: list[GithubInstallationRead]


class RepoSourceCreate(BaseModel):
    """Connect one repository the caller's grant reaches."""

    installation_id: int = Field(gt=0)
    github_repo_id: int = Field(gt=0)
    #: None keeps a re-added source's stored path; a new source gets `se.toml`.
    manifest_path: str | None = Field(
        default=None, min_length=1, max_length=MAX_MANIFEST_PATH
    )

    @field_validator("manifest_path")
    @classmethod
    def _relative_manifest_path(cls, value: str | None) -> str | None:
        """A relative path inside the repository under the manifest's newest name."""
        return None if value is None else manifest_path(value)


class OrgMemberRead(BaseModel):
    """One member of an org; `via_github` marks membership through its GitHub org."""

    model_config = ConfigDict(from_attributes=True)

    user_id: str
    display_name: str | None
    email: str | None
    role: Literal["owner", "member"]
    via_github: bool


class OrgRead(BaseModel):
    """An org the caller belongs to: the `org` of the tasks its members publish."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    display_name: str | None
    github_login: str | None
    role: Literal["owner", "member"]
    members: list[OrgMemberRead]


class OrgsRead(BaseModel):
    """The caller's orgs, and the GitHub Organizations their grants could link."""

    # Review note (PR 811): unpaged on purpose. A user belongs to a handful of orgs,
    # each with its invited members; paging can be added beside this list later.
    orgs: list[OrgRead]
    github_organizations: list[str]


class OrgCreate(BaseModel):
    """Claim an unused org name under Settings, Task orgs or `POST /orgs`."""

    name: str
    display_name: str | None = Field(default=None, max_length=200)

    @field_validator("name")
    @classmethod
    def _claimable(cls, value: str) -> str:
        """The one org name rule every claim path applies (`org_name_problem`)."""
        if (problem := org_name_problem(value)) is not None:
            raise ValueError(problem)
        return value


class OrgMemberAdd(BaseModel):
    """Add a member by the email they signed in with."""

    email: str = Field(min_length=3, max_length=320)


class OrgGithubLink(BaseModel):
    """Link the org to one of the owner's GitHub Organizations, or null to unlink."""

    github_login: str | None = Field(default=None, min_length=1, max_length=100)


class OrganizationRead(BaseModel):
    """A billing organization the caller can use, and their role in it.

    The role is null for an admin or dev with no member row in the internal one."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: UUID
    name: str
    kind: OrganizationKind
    role: OrganizationRole | None


class ReceivedInvitationRead(BaseModel):
    """An invitation the caller can accept or decline, and who sent it."""

    model_config = ConfigDict(from_attributes=True)

    invitation_id: UUID
    organization_id: UUID
    organization_name: str
    invited_by_name: str | None
    role: OrganizationRole
    created_at: datetime


class OrganizationsRead(BaseModel):
    """The caller's organizations, and any invitations a build that sends them lists."""

    organizations: list[OrganizationRead]
    invitations: list[ReceivedInvitationRead]


class RepoSetBenchmarkRead(BaseModel):
    """One eval set's benchmark and the import it holds."""

    #: The set's `se.toml` path; null for a link from before eval sets not yet named.
    manifest_path: str | None
    benchmark_id: UUID
    current_import_id: UUID | None


class RepoSourceRead(BaseModel):
    """A connected repository."""

    model_config = ConfigDict(from_attributes=True)

    source_id: UUID
    installation_id: int
    github_repo_id: int
    full_name: str
    default_branch: str
    manifest_path: str
    created_at: datetime
    #: The benchmark each eval set keeps on its current import.
    benchmarks: list[RepoSetBenchmarkRead] = []
    #: The one benchmark when the repository keeps exactly one, for older clients.
    benchmark_id: UUID | None = None
    current_import_id: UUID | None = None


class RepoSourceTreeRead(BaseModel):
    """The files of a connected repository at its default branch's newest commit."""

    commit: str
    #: Whether GitHub cut the list short; then no file is listed.
    truncated: bool
    # Review, shown intended: the same paths as `sizes`' keys, because the page's
    # source browser takes the two together (`SourceTree` in source-browser.tsx).
    paths: list[str]
    sizes: dict[str, int]


class EvalTreeFileRead(BaseModel):
    """One file of a committed eval, by its path inside the eval's folder."""

    path: str
    size: int


class EvalTreeRead(BaseModel):
    """A committed eval's files at its default branch's newest commit."""

    source_id: UUID
    full_name: str
    path: str
    revision: str
    files: list[EvalTreeFileRead]


class EvalFileRead(BaseModel):
    """One file of a committed eval; `text` is null for a binary file."""

    model_config = ConfigDict(from_attributes=True)

    path: str
    size: int
    binary: bool
    truncated: bool
    text: str | None


class RepoImportCreate(BaseModel):
    """Which eval set to import; it may be left out when the repository has one."""

    manifest_path: str | None = Field(
        default=None, min_length=1, max_length=MAX_MANIFEST_PATH
    )

    @field_validator("manifest_path")
    @classmethod
    def _relative_manifest_path(cls, value: str | None) -> str | None:
        """A relative path inside the repository under the manifest's newest name."""
        return None if value is None else manifest_path(value)


class RepoImportTaskRead(BaseModel):
    """One task folder of an import and the private version it became."""

    model_config = ConfigDict(from_attributes=True)

    path: str
    state: Literal["pending", "done", "failed"]
    task_id: UUID | None
    trusted: bool
    history_summary: dict[str, int] | None = None
    #: Why the folder failed, or why its version is not trusted.
    reason: str | None


class RepoImportRead(BaseModel):
    """One import of a repository's committed eval tasks at one commit."""

    import_id: UUID
    source_id: UUID
    #: The eval set imported; null for an import from before eval sets not yet named.
    manifest_path: str | None = None
    commit_sha: str
    state: Literal["running", "done", "failed"]
    reason: str | None
    created_at: datetime
    finished_at: datetime | None
    tasks: list[RepoImportTaskRead]
    human_review_task_count: int = 0


class RepoBenchmarkLink(RepoImportCreate):
    """The caller's custom benchmark to keep on one eval set's imports."""

    benchmark_id: UUID


class RepoBenchmarkRead(BaseModel):
    """An eval set's benchmark and the import it holds."""

    model_config = ConfigDict(from_attributes=True)

    benchmark_id: UUID
    source_id: UUID
    manifest_path: str | None = None
    import_id: UUID | None


class RepoSetRead(BaseModel):
    """One eval set: its `se.toml`, found, missing (so `evals/` is read) or invalid."""

    path: str
    status: Literal["found", "missing", "invalid"]
    reason: str | None = None
    manifest: dict[str, Any] | None = None


class RepoManifestRead(BaseModel):
    """A source's eval sets at a commit, or why the repository could not be read."""

    status: Literal["found", "missing", "invalid", "disconnected", "no-access"]
    commit: str | None = None
    reason: str | None = None
    manifest: dict[str, Any] | None = None
    #: The one set's manifest path; null with several sets, which `sets` lists.
    path: str | None = None
    #: Every eval set, each imported and kept by a benchmark of its own.
    sets: list[RepoSetRead] = []
    #: The source's name and branch as now stored, refreshed when GitHub moved them.
    full_name: str
    default_branch: str


class RunSkillOverlayRead(BaseModel):
    """The skill overlay a run injected, as its job config froze it at launch."""

    overlay_id: UUID
    label: str | None = None
    folders: list[str]
    manifest_digest: str


class RunGroupTaskDraft(BaseModel):
    """The draft revision that runs in one member's slot of a run group."""

    model_config = ConfigDict(extra="forbid")

    draft_id: UUID
    expected_revision_id: UUID


class RunGroupLaunchRequest(BaseModel):
    """One exact run intent applied to every selected task."""

    model_config = ConfigDict(extra="forbid")

    agents: list[str] = Field(default_factory=list)
    models: list[str] | None = None
    #: Same rules as `JobSubmitRequest`, applied to every child job.
    agent_options: dict[str, LaunchOptionValue] = Field(
        default_factory=dict, max_length=16
    )
    model_effort: str | None = Field(default=None, min_length=1, max_length=32)
    #: Names no level, as a round recorded at the CLI's default ran; round fills set it.
    # Review finding shown invalid (PR 1762): any API caller may set it, as the approved
    # plan's rules box chose; it only reproduces a pre-#1686 default round, is refused
    # beside a level, and only server-built round plans set it, never the launcher.
    keeps_default_effort: bool = False
    #: Same as `JobSubmitRequest`, applied to every child job.
    compaction: CompactionChoices = Field(default_factory=dict, max_length=32)
    targets: list[ModelTargetRequest] | None = Field(
        default=None, max_length=RUN_GROUP_TARGET_LIMIT
    )
    #: Each task's own team in these lineups, one target per distinct lineup;
    #: `n_attempts` is its rounds and `env` its judge.
    team_lineup: LineupChoices | None = None
    #: Seat or profile name -> the caller's saved key for every seat it runs.
    profile_credentials: dict[str, UUID] = Field(default_factory=dict)
    gateway: Literal["litellm"] | None = None
    n_attempts: int = Field(default=1, ge=1, le=8)
    automatic_retry: RunGroupAutomaticRetryPolicy = Field(
        default_factory=RunGroupAutomaticRetryPolicy
    )
    estimated_usd: float | None = Field(default=None, ge=0)
    credential_id: UUID | None = None
    judge_credential_id: UUID | None = None
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)
    sandbox: SandboxSelection
    #: A user-set cap on concurrent trials for a run riding a subscription
    #: CLI's own rate limiter (429); every lane honours it.
    max_concurrency: int | None = Field(default=None, ge=1, le=2_147_483_647)
    #: Harness -> picked CLI release; a pickable harness left out takes the newest.
    harness_versions: HarnessVersionPicks = Field(default_factory=dict, max_length=32)
    #: Skill folders every agent runs with in place of the task image's own.
    skill_overlay_id: UUID | None = None
    #: Explicitly resolve the caller's active private benchmark skill for a new run.
    use_active_skill: bool = False
    #: Member task id -> the caller's draft revision that runs in its slot instead.
    task_drafts: dict[UUID, RunGroupTaskDraft] = Field(
        default_factory=dict, max_length=RUN_GROUP_SUBSET_LIMIT
    )
    #: Exact stored task version id -> its own package invocation.
    start_sh: dict[UUID, StartShLaunchRequest] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def exact_target_matrix_or_legacy_fanout(self) -> RunGroupLaunchRequest:
        """Validate target selection and the shared launch-option routing policy."""
        if self.start_sh is not None:
            if not self.start_sh:
                raise ValueError("start_sh needs an invocation for each selected task")
            if self.task_drafts or self.use_active_skill or self.keeps_default_effort:
                raise ValueError(
                    "start_sh runs stored tasks with their own launch options"
                )
            for task_id in self.start_sh:
                self.package_job(task_id)
            return self
        if names_a_team(self):
            return self
        if self.targets:
            if self.agents or self.models:
                raise ValueError("targets cannot be combined with agents or models")
            if self.estimated_usd is not None:
                raise ValueError("exact targets use the server price snapshot estimate")
        elif not self.agents:
            raise ValueError("a run group needs agents or an exact target matrix")
        require_valid_launch_options(self)
        return self

    def package_job(self, task_id: UUID) -> JobSubmitRequest:
        """Apply the individual package contract to one version and one round."""
        assert self.start_sh is not None
        fields = {
            name: getattr(self, name)
            for name in type(self).model_fields.keys()
            & JobSubmitRequest.model_fields.keys()
            if name not in {"start_sh", "n_attempts"}
        }
        fields["agents"] = self.agents or [TEAM_HARNESS]
        return JobSubmitRequest(
            task_id=task_id, start_sh=self.start_sh[task_id], **fields
        )

    @property
    def seat_credential_ids(self) -> list[UUID]:
        """Every saved key this launch names for a team seat."""
        return named_seat_keys(self)

    @property
    def package_credential_ids(self) -> set[UUID]:
        """The saved bindings explicitly selected for package environments."""
        return {
            entry.credential
            for invocation in (self.start_sh or {}).values()
            for entry in invocation.env.values()
            if isinstance(entry, SavedLogin)
        }


#: Launch fields that describe one agent, or a subject no team launch takes.
_NOT_BESIDE_A_TEAM = (
    "agents",
    "models",
    "targets",
    "gateway",
    "credential_id",
    "agent_options",
    "model_effort",
    "keeps_default_effort",
    "compaction",
    "skill_overlay_id",
    "use_active_skill",
    "task_drafts",
    "draft_id",
    "estimated_usd",
    "team",
)


def names_a_team(request: JobSubmitRequest | RunGroupLaunchRequest) -> bool:
    """Whether a launch names a team lineup, refusing any single-agent field beside
    it, since its seats name their own runtimes."""
    if request.team_lineup is None:
        if request.profile_credentials:
            raise ValueError("profile_credentials needs a team_lineup")
        return False
    if request.profile_credentials and request.team_lineup.seats:
        raise ValueError("a seat selection names its own credential_id")
    named = sorted(n for n in _NOT_BESIDE_A_TEAM if getattr(request, n, None))
    if named:
        raise ValueError(f"team_lineup cannot be combined with {', '.join(named)}")
    return True


def named_seat_keys(request: JobSubmitRequest | RunGroupLaunchRequest) -> list[UUID]:
    """Every saved key a launch names for its team's seats, each once."""
    seats = request.team_lineup.seats.values() if request.team_lineup else ()
    named = [*request.profile_credentials.values(), *(s.credential_id for s in seats)]
    return list(dict.fromkeys(key for key in named if key is not None))


def require_valid_launch_options(
    request: JobSubmitRequest | RunGroupLaunchRequest,
) -> None:
    """Apply one route and target-selection policy to both launch request kinds."""
    gateway_allowed = {
        name for name, providers in GATEWAY_OPTION_PROVIDERS.items() if providers
    }
    if isinstance(request, JobSubmitRequest) and request.agents == [TEAM_AGENT_NAME]:
        gateway_allowed |= TEAM_AGENT_ADMITTED_KWARGS
    if (request.model_effort is not None or request.agent_options) and (
        (
            request.gateway is not None
            and (
                request.model_effort is not None
                or set(request.agent_options) - gateway_allowed
            )
        )
        or (
            len(request.targets or []) != 1
            and (len(request.agents) != 1 or len(request.models or []) > 1)
        )
    ):
        raise ValueError(
            "launch options apply to one agent with at most one model, "
            "or one exact target; gateway routes accept registered options only"
        )


def require_one_task_source(
    dataset_id: UUID | None, custom_benchmark_id: UUID | None
) -> None:
    """A run group launches over a publication or a custom benchmark, never both."""
    if (dataset_id is None) == (custom_benchmark_id is None):
        raise ValueError("name exactly one of dataset_id or custom_benchmark_id")


def nonblank_idempotency_key(value: str) -> str:
    """The key as given, refused when it is only whitespace: one rule for every
    launch, rerun and retry form."""
    if not value.strip():
        raise ValueError("idempotency_key must not be blank")
    return value


#: What a rerun runs: the whole stored launch, or only failed tasks with a newer one.
RunGroupRerunScope = Literal["all", "newer_versions"]


class RunGroupRerunRequest(BaseModel):
    """Run a finished group's launch again; the same key replays the same rerun."""

    model_config = ConfigDict(extra="forbid")

    #: Bound to the run it reruns before it is stored, so one key names one rerun.
    idempotency_key: str = Field(min_length=1, max_length=190)
    #: `newer_versions` reruns only failed tasks the benchmark holds a newer version of.
    scope: RunGroupRerunScope = "all"
    #: With `newer_versions`, runs only this newer task (a trial page's one-task offer).
    newer_task_id: UUID | None = None

    @field_validator("idempotency_key")
    @classmethod
    def key_is_not_blank(cls, value: str) -> str:
        """Refuses a key of only whitespace, as every launch form does."""
        return nonblank_idempotency_key(value)


class RunGroupSubmitRequest(BaseModel):
    """Create one immutable benchmark selection and its child jobs."""

    model_config = ConfigDict(extra="forbid")

    #: Exactly one task source: a canonical publication or a custom benchmark.
    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    selection: RunGroupAllSelection | RunGroupSubsetSelection
    idempotency_key: str = Field(min_length=1, max_length=200)
    run: RunGroupLaunchRequest

    @model_validator(mode="after")
    def _one_task_source(self) -> Self:
        """Refuses a request naming both sources or neither."""
        require_one_task_source(self.dataset_id, self.custom_benchmark_id)
        return self

    @field_validator("idempotency_key")
    @classmethod
    def key_is_not_blank(cls, value: str) -> str:
        """Refuses a key of only whitespace."""
        return nonblank_idempotency_key(value)


class CampaignRangeRequest(BaseModel):
    """One contributor's range: benchmark ordinals, zero-based and inclusive."""

    model_config = ConfigDict(extra="forbid")

    from_ordinal: int = Field(ge=0)
    to_ordinal: int = Field(ge=0)
    #: Stored under `campaign:<id>:<key>`, so this leaves room for the prefix.
    idempotency_key: str = Field(min_length=1, max_length=150)
    run: RunGroupLaunchRequest

    @model_validator(mode="after")
    def _range_runs_forward(self) -> Self:
        """Refuses a range that ends before it starts."""
        if self.to_ordinal < self.from_ordinal:
            raise ValueError("to_ordinal cannot come before from_ordinal")
        if self.run.start_sh is not None:
            raise ValueError("campaigns do not take package launches")
        return self

    @field_validator("idempotency_key")
    @classmethod
    def key_is_not_blank(cls, value: str) -> str:
        """Refuses a key of only whitespace."""
        return nonblank_idempotency_key(value)


class DatasetRoundKey(BaseModel):
    """A Library round's published configuration digest, pool and round number."""

    model_config = ConfigDict(extra="forbid")

    config_digest: str = Field(min_length=1)
    round_pool: str = Field(min_length=1)
    round_number: int = Field(ge=1)


class CampaignDatasetRound(BaseModel):
    """A Library round to convert, named as its leaderboard panel names it."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["dataset"]
    config_digest: str = Field(min_length=1, max_length=128)
    incomplete_offset: int = Field(default=0, ge=0)
    round_key: DatasetRoundKey | None = None


class CampaignStandardRound(BaseModel):
    """A Community benchmark Standard row's round to convert, as its panel names it."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["standard"]
    configuration_id: str = Field(min_length=1, max_length=256)
    round_number: int = Field(ge=1)
    group_id: UUID | None = None
    partition_id: str | None = Field(default=None, max_length=256)


class CampaignModelGroupRound(BaseModel):
    """A Community benchmark model group's round to convert, as its panel names it."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["model_group"]
    model_group_id: UUID
    round_number: int = Field(ge=1)


CampaignRound = Annotated[
    CampaignDatasetRound | CampaignStandardRound | CampaignModelGroupRound,
    Field(discriminator="kind"),
]


class CampaignStartRequest(CampaignRangeRequest):
    """Start a campaign on a dataset or a published custom benchmark, exactly one, and
    launch the starter's own range."""

    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    #: Fire at start: every pledge runs as it is sent instead of waiting to fill.
    run_immediately: bool = False
    #: The most tasks the starter's range claims, so a converter can leave some open.
    max_tasks: int | None = Field(default=None, ge=1)
    #: Convert this incomplete round: its scored tasks start finished, credited to
    #: whoever ran them, and the campaign takes the round's setup.
    round: CampaignRound | None = None

    @model_validator(mode="after")
    def _one_task_source(self) -> Self:
        """Refuses a request naming both sources or neither, or a round whose kind
        does not match its source."""
        require_one_task_source(self.dataset_id, self.custom_benchmark_id)
        if self.round is not None and (self.round.kind == "dataset") != (
            self.dataset_id is not None
        ):
            raise ValueError(
                "a Library round converts on its dataset, and a Standard row's or model"
                " group's round on its Community benchmark"
            )
        return self


class CampaignJoinRequest(CampaignRangeRequest):
    """Join a campaign; *max_tasks* is the count the form showed, so tasks given back
    just before the click cannot raise how many tasks the join claims."""

    max_tasks: int | None = Field(default=None, ge=1)


class CampaignJoinRead(BaseModel):
    """What a start or join took: a range bigger than one launch continues past
    `last_ordinal` with a new key."""

    campaign_id: UUID
    group_id: UUID
    claimed: int
    last_ordinal: int


class CampaignRead(BaseModel):
    """One campaign; the reader's own fields are filled only on a single read."""

    campaign_id: UUID
    #: Exactly one is set: the campaign's dataset or its published custom benchmark.
    dataset_id: UUID | None
    custom_benchmark_id: UUID | None = None
    benchmark: str
    #: The dataset's org; a custom benchmark has none.
    benchmark_org: str | None
    status: str
    harness: str
    harness_version: str
    provider: str
    model: str
    reasoning_effort: str | None
    task_total: int
    finished_count: int
    running_count: int
    claimed_count: int
    contributor_count: int
    score_so_far: float | None
    config_digest: str | None
    publish_error: str | None
    created_at: datetime
    updated_at: datetime
    #: When it began running: its last pledge, or a Run immediately start; null while
    #: it fills, or from before filling.
    fired_at: datetime | None = None
    completed_at: datetime | None
    ended_at: datetime | None
    published_at: datetime | None
    #: The named fields a join must match.
    setup: dict[str, Any] | None = None
    #: This reader's `contributor_ref`, to pick out their own task rows.
    viewer_ref: str | None = None
    #: This reader's run groups, which give back their waiting tasks through cancel.
    viewer_group_ids: list[UUID] = Field(default_factory=list)
    viewer_can_end: bool = False


class CampaignTaskRead(BaseModel):
    """One claimed task, the same columns Zero publishes: no user id, no join key."""

    campaign_id: UUID
    task_id: UUID
    ordinal: int
    task_name: str
    state: str
    contributor_ref: str | None
    contributor_label: str | None
    job_id: UUID | None
    trial_id: UUID | None
    reward: float | None
    return_count: int
    last_failure: str | None
    finished_at: datetime | None
    updated_at: datetime


class CampaignComparisonRow(BaseModel):
    """One other run group on a campaign's benchmark: its setup and mean per ordinal."""

    config_digest: str
    harness: str
    harness_version: str
    model_provider: str
    model_name: str
    reasoning_effort: str
    #: What the board shows for `reasoning_effort`, as the leaderboard rows do.
    effective_reasoning_effort: str
    task_means: dict[int, float]


class CampaignComparisonRead(BaseModel):
    """What a campaign's standings need beyond its own cells."""

    rows: list[CampaignComparisonRow]
    #: Pool trials under the campaign's digest from outside its groups: they count on
    #: the leaderboard and never fill a cell, so the board says so.
    outside_trials: int


class CampaignComparisonBuilding(BaseModel):
    """A readable campaign whose shared comparison is being built."""

    status: Literal["building"] = "building"


class ComparisonOriginRequest(BaseModel):
    """What a comparison sets out to test: the report its launch came from, and the
    issue its measured verdict moves."""

    model_config = ConfigDict(extra="forbid")

    analysis_id: UUID | None = None
    issue_id: UUID | None = None


class RunGroupComparisonSubmitRequest(BaseModel):
    """Create every sibling group of one harness-version comparison, all or none."""

    model_config = ConfigDict(extra="forbid")

    #: Exactly one task source: a canonical publication or a custom benchmark.
    qa_proposal_id: UUID | None = None
    origin: ComparisonOriginRequest | None = None
    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    selection: RunGroupAllSelection | RunGroupSubsetSelection
    #: Sibling i is stored under `<idempotency_key>:<i>`, so this leaves room.
    idempotency_key: str = Field(min_length=1, max_length=190)
    #: Every version fans out inside one held transaction, so the count stays small.
    runs: list[RunGroupLaunchRequest] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def _one_task_source(self) -> Self:
        """Refuses a request naming both sources or neither, or a team lineup."""
        require_one_task_source(self.dataset_id, self.custom_benchmark_id)
        if any(run.team_lineup is not None for run in self.runs):
            raise ValueError(
                "a comparison cannot hold team lineups; one run group compares them"
            )
        if any(run.start_sh is not None for run in self.runs):
            raise ValueError("harness comparisons do not take package launches")
        return self

    @field_validator("idempotency_key")
    @classmethod
    def key_is_not_blank(cls, value: str) -> str:
        """Refuses a key of only whitespace."""
        return nonblank_idempotency_key(value)


class RunGroupLaneRead(BaseModel):
    """One execution lane from the registry, with its live readiness."""

    provider: str
    label: str
    description: str
    accepts_drafts: bool
    sizes_boot_disk: bool = False
    #: True when a launch on the lane may name `sandbox.provisioning_model`.
    takes_provisioning_model: bool = False
    #: False when the lane refuses a launch with a `team_lineup`.
    supports_team_harness: bool = False
    #: False when the lane refuses a version that starts its own agents.
    supports_start_sh: bool = False
    ready: bool
    can_prepare: bool = False
    reason: str | None = None


class RunGroupLaneReadinessRead(BaseModel):
    #: Registry order; the launcher renders exactly these, nothing hard-coded.
    lanes: list[RunGroupLaneRead]


class UnrecordedReasonRead(BaseModel):
    """Why a trial is not on any leaderboard: the stored label (null when none was
    kept) and the sentence a page shows for it."""

    reason: str | None
    text: str

    @classmethod
    def of(cls, reason: str | None) -> UnrecordedReasonRead:
        """The read for one stored label, worded by the server's own registry."""
        text = UNRECORDED_REASON_TEXT.get(reason or "", NO_STORED_REASON_TEXT)
        return cls(
            reason=reason if reason in UNRECORDED_REASON_TEXT else None, text=text
        )


class UnrecordedReasonCountRead(UnrecordedReasonRead):
    """How many trials one reason kept off the leaderboard."""

    count: int = Field(ge=1)

    @classmethod
    def listed(
        cls, counts: Mapping[str | None, int]
    ) -> list[UnrecordedReasonCountRead]:
        """One read per reason, most trials first; a label no longer in the registry
        counts with the trials that kept none."""
        merged: dict[str | None, int] = {}
        for label, count in counts.items():
            known = UnrecordedReasonRead.of(label).reason
            merged[known] = merged.get(known, 0) + count
        return [
            cls(**UnrecordedReasonRead.of(label).model_dump(), count=count)
            for label, count in sorted(
                merged.items(), key=lambda item: (-item[1], item[0] or "")
            )
            if count > 0
        ]


class TrialOutcomeCountsRead(BaseModel):
    """How many trials ended in each outcome class."""

    scored: int = Field(default=0, ge=0)
    void: int = Field(default=0, ge=0)
    unscored: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)


class VoidTrialRead(BaseModel):
    """One void or failed trial, named so it can be opened and rerun or regraded."""

    trial_id: UUID
    exception_type: str | None = None
    outcome: Literal["void", "failed"]
    #: A rerun names this trial as the one it replaces.
    rerun: bool = False
    #: The agent produced output, so it is regraded from its trial page, not rerun.
    regrade: bool = False
    #: A completed regrade superseded it; its new grade counts instead.
    regraded: bool = False


class RunGroupChildRead(BaseModel):
    """One task and the immutable version or draft revision the group ran."""

    task_id: UUID
    #: Qualified org/name, matching Harbor trial task_name; a display label,
    #: not a bare Task.name.
    task_name: str | None = None
    task_version: int | None = None
    draft_revision_sequence: int | None = None
    job_id: UUID
    #: The one current execution behind `status`; None when several are current.
    current_job_id: UUID | None = None
    #: The task `current_job_id` ran, which a slot's regrade on a newer version moves;
    #: None too for a newer version the reader cannot view.
    current_job_task_id: UUID | None = None
    status: RunStatus | None
    #: What a running child is doing right now (placing, acquiring capacity,
    #: booting, running, or grading).
    stage: SandboxStage | None = None
    #: Which VM `stage` describes (428); None when `stage` is None.
    phase: SandboxPhase | None = None
    error: str | None = None
    #: The failed execution's own stage and reason, from the same job row as
    #: `error`, so a trace never prints a bare third-party line.
    failure_stage: SandboxPhase | None = None
    failure_reason: str | None = None
    #: The trial whose stored attempt text or exception detail carries `error`;
    #: the only trial when a job has one, None when several attempts disagree.
    failure_trial_id: UUID | None = None
    #: The task's trials by outcome, net of reruns; its void trials not yet rerun.
    outcomes: TrialOutcomeCountsRead | None = Field(
        default_factory=TrialOutcomeCountsRead
    )
    void_trials: list[VoidTrialRead] = Field(default_factory=list)


class RunGroupProgressRead(BaseModel):
    queued_count: int | None = Field(ge=0)
    running_count: int | None = Field(ge=0)
    #: Partition of `running_count` by sandbox stage; docker jobs count as running.
    #: Pooled across the agent and grader VM (428's phase-tagged fields below
    #: are the breakdown a viewer needs to tell them apart).
    placing_count: int | None = Field(default=0, ge=0)
    #: Waiting on quota or a reservation; no VM secured yet (183).
    acquiring_capacity_count: int | None = Field(default=0, ge=0)
    #: A VM is secured and booting; the container has not started (183).
    booting_count: int | None = Field(default=0, ge=0)
    #: The grader VM is up and running the verifier; phase-unambiguous already.
    grading_count: int | None = Field(default=0, ge=0)
    #: 428: the stage counts split by VM; a running grader is `grading_count`.
    agent_placing_count: int | None = Field(default=0, ge=0)
    agent_acquiring_capacity_count: int | None = Field(default=0, ge=0)
    agent_booting_count: int | None = Field(default=0, ge=0)
    agent_running_count: int | None = Field(default=0, ge=0)
    grader_placing_count: int | None = Field(default=0, ge=0)
    grader_acquiring_capacity_count: int | None = Field(default=0, ge=0)
    grader_booting_count: int | None = Field(default=0, ge=0)
    grader_running_count: int | None = Field(default=0, ge=0)
    terminal_count: int | None = Field(ge=0)
    succeeded_count: int | None = Field(ge=0)
    failed_count: int | None = Field(ge=0)
    cancelled_count: int | None = Field(ge=0)


class JudgeSelectorsRead(BaseModel):
    """The reviewed judge selectors a job carried (`REWARDKIT_JUDGE`,
    `REWARDKIT_MODEL`, and the effort selector agy alone requires), read back
    from the job's own `JobEnv` rows -- the launch snapshot, never re-derived."""

    backend: str
    model: str | None = None
    effort: str | None = None


class RunGroupSeatRead(BaseModel):
    """One seat of a team target, without its command, prompt or credential."""

    model_config = ConfigDict(from_attributes=True)

    seat_name: str
    role: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    cli: str
    model: str | None = None
    reasoning: str | None = None
    harness_version: str | None = None
    gateway: str | None = None
    is_scripted: bool = False

    @field_validator("labels", mode="before")
    @classmethod
    def _default_labels(cls, value: object) -> dict[str, str]:
        """Coerce unset ORM defaults to an empty label map."""
        return normalize_member_labels(value)


class RunGroupTargetRead(BaseModel):
    harness: str
    model_name: str | None
    #: The harness CLI release frozen at launch; None when it ran unpinned.
    harness_version: str | None = None
    #: Harbor's `agents[].kwargs` value for this target's effort kwarg, read
    #: from a representative child job's persisted `harbor_job_config` (430).
    reasoning_effort: str | None = None
    #: `model_name`'s provider segment (`anthropic/sonnet` -> `anthropic`);
    #: `None` for a credentialless harness with no model (430).
    model_provider: str | None = None
    #: The group's `agent_credential_id` launch snapshot, shared by every
    #: target in the group today -- one credential funds the whole run (430).
    credential_source: CredentialSource | None = None
    judge: JudgeSelectorsRead | None = None
    #: The frozen or inferred team lineup for the target.
    lineup_digest: str | None = None
    seat_summary: list[RunGroupSeatRead] = Field(default_factory=list)


class RunGroupAttemptsRead(BaseModel):
    complete_count: int | None = Field(ge=0)
    scored_count: int | None = Field(ge=0)
    void_count: int | None = Field(ge=0)
    unscored_count: int | None = Field(ge=0)
    #: Attempts that failed before scoring, e.g. an agent that never reached a
    #: model; distinct from void, which is a grader that produced no verdict (166).
    failed_count: int | None = Field(default=0, ge=0)
    #: Scored attempts whose verifier never judged because the agent produced
    #: no final output; a subset of `scored_count` (166).
    no_answer_count: int | None = Field(default=0, ge=0)
    #: Scored attempts whose model refused the task; a subset of `scored_count`.
    refusal_count: int | None = Field(default=0, ge=0)
    total_count: int = Field(ge=0)


class RunGroupHarborAggregateRead(BaseModel):
    """One child eval aggregate retained verbatim from Harbor JobStats."""

    task_id: UUID
    job_id: UUID
    eval_name: str
    metrics: list[dict[str, float]]
    pass_at_k: dict[str, float]


class RunGroupComparisonFingerprintRead(BaseModel):
    version: str
    digest: str


class RunGroupCohortMemberRead(BaseModel):
    group_id: UUID
    submitted_by: str
    created_at: datetime


class RunGroupCohortRead(BaseModel):
    comparison_fingerprint: RunGroupComparisonFingerprintRead
    contributor_count: int = Field(ge=1)
    run_count: int = Field(ge=1)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
    members: list[RunGroupCohortMemberRead]


class RunGroupCohortIneligibleRead(BaseModel):
    """A cohort that cannot include the anchor, with the service's reason."""

    model_config = ConfigDict(extra="forbid")

    ineligible_reason: str


class RunGroupQuotaPacedRead(BaseModel):
    """The placement decision cannot yet take every sibling at once (180);
    `headroom`/`limit` are in `metric`'s unit (fobSq)."""

    metric: str | None
    headroom: float
    limit: float
    wave_size: int = Field(ge=0)
    group_size: int = Field(ge=1)
    #: GCP console quotas page filtered to `metric`, when a project is known.
    quota_console_url: str | None = None


class RunGroupStockoutMarkRead(BaseModel):
    """One zone's mark: the last time a reservation there found no stock."""

    zone: str
    observed_at: datetime


class RunGroupStockoutRead(BaseModel):
    """Recent reservation inserts in the decided region found no stock for the
    decided shape; placement ranks those zones last while the marks are recent."""

    machine_type: str
    region: str
    zones: list[str]
    last_seen_at: datetime
    #: Seconds from this read until the oldest mark ages out, which no write marks.
    expires_in_seconds: float
    #: Each zone's mark, so a stored read can age them out with no write.
    # Review (#1531, keep marks out of REST) declined: each is a listed zone's
    # observation time, platform-wide capacity data; a second stored shape would drift.
    marks: list[RunGroupStockoutMarkRead]


class RetainedMetricsRead(BaseModel):
    """Known agent usage and price estimates, with expected trajectory coverage."""

    total_trajectories: int = Field(ge=0)
    observed_trajectories: int = Field(ge=0)
    missing_trajectory_inventory: bool = False
    known_prompt_tokens: int | None = None
    prompt_tokens_covered_trajectories: int = 0
    known_cached_tokens: int | None = None
    cached_tokens_covered_trajectories: int = 0
    known_completion_tokens: int | None = None
    completion_tokens_covered_trajectories: int = 0
    known_cost_usd: float | None = None
    cost_usd_covered_trajectories: int = 0
    known_cost_source: Literal["hub"] | None = None
    priced_requests: int | None = None
    total_requests: int | None = None
    recorded_cost_scope: Literal["job"] | None = None
    estimated_cost_usd: float | None = None
    estimated_trajectories: int = 0
    pricing_basis: str | None = None


class WorkbenchTargets(BaseModel):
    """Exact task IDs the viewer may open directly or with a readable job."""

    tasks: list[UUID]
    jobs: dict[UUID, UUID]


class RunGroupRead(BaseModel):
    """Run-group configuration, execution progress and retained usage coverage."""

    #: A user-set cap on concurrent trials for a subscription-routed run
    #: (429); the launcher composes "N of M running - capped at N" from this
    #: and `progress.running_count`.
    max_concurrency: int | None = None
    group_id: UUID
    #: Exactly one of these names the task source the group launched over.
    dataset_id: UUID | None
    custom_benchmark_id: UUID | None = None
    dataset_manifest_digest: str
    task_set_digest: str
    comparison_fingerprint: RunGroupComparisonFingerprintRead | None
    comparison_id: UUID | None = None
    selected_task_count: int
    total_task_count: int | None
    target_count: int
    n_attempts: int
    automatic_retry: RunGroupAutomaticRetryPolicyRead
    planned_trial_count: int
    submitted_by: str
    created_at: datetime
    #: Set by a group cancel: queued trials stopped, launched ones finish and grade.
    cancel_requested_at: datetime | None = None
    #: Set while paused: queued trials and retries wait until a resume.
    paused_at: datetime | None = None
    environment: str
    root_error: str | None = None
    #: #2281: the trial of the failed child whose error is *root_error*, if indexed.
    root_error_trial_id: UUID | None = None
    #: STA-67: the failed child whose error is *root_error*, so the trace names it.
    root_error_task_id: UUID | None = None
    targets: list[RunGroupTargetRead]
    _trial_lineup_targets: frozenset[int] = PrivateAttr(default_factory=frozenset)
    #: The skill overlay every child injects; None runs the image's own skills.
    skill_overlay: RunSkillOverlayRead | None = None
    children: list[RunGroupChildRead]
    progress: RunGroupProgressRead
    #: Whether this read includes every trial-derived value; shared rows fail closed.
    trial_data_visible: bool
    attempts: RunGroupAttemptsRead
    #: Scored trials no leaderboard can record, by the check that stopped each.
    leaderboard_unrecorded: list[UnrecordedReasonCountRead] = Field(
        default_factory=list
    )
    elapsed_seconds: float | None
    retained_metrics: RetainedMetricsRead | None = None
    cost_usd: float | None
    harbor_aggregates: list[RunGroupHarborAggregateRead]
    #: Null when the group's placement decision has a full fit, or none yet (180).
    quota_paced: RunGroupQuotaPacedRead | None = None
    #: Null unless the decided region has recent stock-outs for the decided shape
    #: and the group still has queued or running work.
    stockout: RunGroupStockoutRead | None = None
    #: Group detail only. Keep viewer-specific targets out of the stored row schema.
    workbench_targets: Annotated[
        WorkbenchTargets | None, WithJsonSchema(None, mode="validation")
    ] = Field(default=None, exclude_if=lambda value: value is None)


class RunGroupComparisonRead(BaseModel):
    """The sibling groups of one comparison, in request order."""

    comparison_id: UUID
    groups: list[RunGroupRead]


class OperatorRetryReason(StrEnum):
    RATE_LIMIT = SystemErrorKind.RATE_LIMIT
    TRANSIENT_PROVIDER_5XX = SystemErrorKind.TRANSIENT_PROVIDER_5XX
    SANDBOX_STARTUP_LOSS = SystemErrorKind.SANDBOX_STARTUP_LOSS
    WORKER_LEASE_LOSS = SystemErrorKind.WORKER_LEASE_LOSS
    CAPACITY_UNAVAILABLE = SystemErrorKind.CAPACITY_UNAVAILABLE
    PLATFORM_FAILURE = SystemErrorKind.PLATFORM_FAILURE
    VOID_TRIAL = SystemErrorKind.VOID_TRIAL
    CANCELLED_TRIAL = SystemErrorKind.CANCELLED_TRIAL


class RunGroupOperatorRetryRequest(BaseModel):
    """Select typed failed slots, succeeded jobs' void trials (`void_trial`) and a
    cancelled group's stopped ones (`cancelled_trial`); no codes means all present."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=200)
    reason_codes: list[OperatorRetryReason] | None = Field(
        default=None, max_length=len(OperatorRetryReason)
    )
    max_replacements: int = Field(ge=1, le=256)
    #: `rerun` runs the agent again; `regrade` grades the retained agent output again.
    action: Literal["rerun", "regrade"] = "rerun"

    @field_validator("idempotency_key")
    @classmethod
    def key_is_not_blank(cls, value: str) -> str:
        """Refuses a key of only whitespace."""
        return nonblank_idempotency_key(value)

    @field_validator("reason_codes")
    @classmethod
    def reasons_are_nonempty_and_unique(
        cls, value: list[OperatorRetryReason] | None
    ) -> list[OperatorRetryReason] | None:
        if value is None:
            return value
        if not value:
            raise ValueError("reason_codes must be omitted or nonempty")
        if len(value) != len(set(value)):
            raise ValueError("reason_codes must be unique")
        return value


class RunGroupOperatorRetryRead(BaseModel):
    group_id: UUID
    affected_count: int = Field(ge=0)
    created_count: int = Field(ge=0)
    skipped_count: int = Field(ge=0)
    replayed: bool
    replacement_job_ids: list[UUID]
    #: 458: refusal reason to slot count, so a retry that created nothing says why.
    skipped_reasons: dict[str, int] = Field(default_factory=dict)
    #: Each refusal's own text to its slot count, for the owner who pressed retry.
    skipped_details: dict[str, int] = Field(default_factory=dict)


class RunGroupAdditionalGradingRequest(BaseModel):
    """Add a judge to a run group: one more grading of every scored trial, each press a
    new one; a dry run only counts them and estimates the spend."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=200)
    #: The judge's reviewed selectors, `REWARDKIT_JUDGE` included.
    env: dict[str, str]
    judge_credential_id: UUID | None = None
    dry_run: bool = False

    @field_validator("idempotency_key")
    @classmethod
    def key_is_not_blank(cls, value: str) -> str:
        """Refuses a key of only whitespace."""
        return nonblank_idempotency_key(value)


class RunGroupAdditionalGradingRead(BaseModel):
    """What a press queued, or on a dry run would queue, for one run group."""

    group_id: UUID
    dry_run: bool
    replayed: bool
    to_grade_count: int = Field(ge=0)
    queued_count: int = Field(ge=0)
    skipped_count: int = Field(ge=0)
    refused_count: int = Field(ge=0)
    job_ids: list[UUID]
    #: Reason to trial count (`not scored`); empty on a
    #: replay, which keeps only the counts.
    skipped_reasons: dict[str, int] = Field(default_factory=dict)
    #: Each refusal's own text to its trial count.
    refused_reasons: dict[str, int] = Field(default_factory=dict)
    estimated_usd: Decimal = Field(ge=0)

    @field_serializer("estimated_usd")
    def _fixed_point(self, value: Decimal) -> str:
        """A plain decimal string, as the retry state's estimate is written."""
        return format(value, "f")


class RunGroupOperatorRetryStateRead(BaseModel):
    """Operator retry counts and current authority to launch the source again."""

    can_run_again: bool = False
    active_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    retryable_count: int = Field(ge=0)
    unavailable_count: int = Field(ge=0)
    #: 445: failed runs whose finished result can be read again at no cost.
    recoverable_count: int = Field(default=0, ge=0)
    #: 458: the estimated cost of replacing every retryable slot.
    retryable_estimated_usd: Decimal = Field(default=Decimal(0), ge=0)
    #: The retryable runs a regrade would grade again without running the agent.
    regradable_count: int = Field(default=0, ge=0)
    #: The runs Regrade withholds from that count, by the refusal a press would name.
    regrade_skipped_details: dict[str, int] = Field(default_factory=dict)
    #: Whether no such run grades an older version than its benchmark has.
    regrade_on_newest: bool = False
    #: The void or failed trials of succeeded jobs a rerun would replace; counted in
    #: `retryable_count` and priced in `retryable_estimated_usd`.
    void_rerun_count: int = Field(default=0, ge=0)
    #: The newer task ids Use latest version would run, once each, in member order.
    newer_version_task_ids: list[UUID] = Field(default_factory=list)

    @field_serializer("retryable_estimated_usd")
    def _fixed_point(self, value: Decimal) -> str:
        # `str(Decimal)` writes 4E-8; the runs table reads a plain decimal string.
        return format(value, "f")


class RunGroupResultRecoveryRead(BaseModel):
    group_id: UUID
    recovered_job_ids: list[UUID]


class RunGroupAttemptExecutionRead(BaseModel):
    """One attempt of a run-group slot in the lineage response."""

    slot_id: UUID
    task_id: UUID
    task_ordinal: int = Field(ge=0)
    target_ordinal: int = Field(ge=0)
    sample_ordinal: int = Field(ge=0)
    attempt_number: int = Field(ge=0)
    job_id: UUID
    #: The task `job_id` ran (a newer-version regrade's differs from `task_id`);
    #: None once that version is deleted, or where the reader cannot view it.
    job_task_id: UUID | None
    predecessor_job_id: UUID | None
    status: RunStatus
    reason_code: SystemErrorKind | None
    failure_reason: str | None
    operator_retry_reason: OperatorRetryReason | None
    next_attempt_at: datetime | None
    automatic_retry_decision: str | None
    automatic_retry_error: str | None
    automatic_retry_evaluated_at: datetime | None
    automatic_retry_state: Literal["pending", "evaluated", "not_applicable"]
    is_current: bool
    #: The execution's job: its trials by outcome and every void one, so a succeeded
    #: job with void trials does not look clean; shared by `job_slot_count` slots.
    job_outcomes: TrialOutcomeCountsRead = Field(default_factory=TrialOutcomeCountsRead)
    void_trials: list[VoidTrialRead] = Field(default_factory=list)
    job_slot_count: int = Field(default=1, ge=1)


class RunGroupLineagePage(BaseModel):
    items: list[RunGroupAttemptExecutionRead]
    workbench_targets: WorkbenchTargets
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    next_cursor: str | None


class AgentRetryRequest(BaseModel):
    """Optional fresh credential choices for a linked agent replacement."""

    model_config = ConfigDict(extra="forbid")

    credential_id: UUID | None = None
    judge_credential_id: UUID | None = None


class GradingRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge_credential_id: UUID | None = None
    #: Reviewed judge selectors (`REWARDKIT_JUDGE`, `REWARDKIT_MODEL`, effort)
    #: applied over the source job's; validated like a submission's `env`.
    env: dict[str, str] | None = None
    #: The version of the trial's task an `additional` grade runs, its own when None;
    #: a counted regrade always grades the latest version, whatever this names.
    task_id: UUID | None = None
    #: The lane to regrade on, admitted as a fresh run's; None keeps the source's.
    environment: str | None = Field(default=None, max_length=32)
    #: `replace` makes a complete regrade the counted grade; `additional` stores another
    #: judge's grade beside it, as many as are asked for, never counted.
    purpose: Literal["replace", "additional"] = "replace"


class GradingTaskVersionRead(BaseModel):
    """One version of a trial's task a grading retry may target."""

    task_id: UUID
    version: int
    #: Why Harbor cannot regrade against this version; None when it can.
    refusal: str | None = None
    #: The latest version, which a counted regrade always grades against.
    default: bool = False


class GradingRetryRead(BaseModel):
    job_id: UUID
    status: str
    retry_of_trial_id: UUID
    grading_purpose: str = "replace"


class TrialGradingRead(BaseModel):
    """One grading of a run for the trial page Grades panel, the counted one first."""

    #: None while the grading is queued or running, or when it failed before a trial.
    trial_id: UUID | None
    job_id: UUID | None
    #: `original`, `replace` (a regrade) or `additional` (another judge, never counted).
    purpose: Literal["original", "replace", "additional"]
    #: Whether this grade is the run's counted score.
    counted: bool
    job_status: str | None
    submitted_at: datetime | None
    judge: JudgeSelectorsRead | None
    reward_dimension: str | None
    reward: float | None
    rewards: list[TrialRewardRead]
    criterion_results: list[TrialCriterionResultRead]


class JobSubmissionRead(BaseModel):
    """A queued or running job. The *results* are on `/trials`."""

    job_id: UUID
    task_id: UUID | None = None
    draft_revision_id: UUID | None = None
    kind: str
    status: str
    #: What a running job is doing right now, as the runs list reports it.
    stage: SandboxStage | None = None
    #: Execution lane (121): `docker` on the worker, or `gcpbatch`.
    environment: str = "docker"
    #: Durable accepted intent. Status remains RUNNING until the worker proves
    #: shutdown and completes credential cleanup.
    cancel_requested_at: datetime | None = None
    terminal_status: str | None = None
    terminalization_attempts: int = 0
    estimated_usd: float | None = None
    #: Populated as ingestion commits trials. Polling this field bridges the
    #: launch-to-result gap until ticket 105's live stream exists.
    trial_ids: list[UUID] = Field(default_factory=list)
    #: Worker-published references exist before Harbor assigns durable UUIDs.
    live_trial_ids: list[str] = Field(default_factory=list)
    submitted_by: str | None = None
    model_quantization: str | None = None
    judge_model_quantization: str | None = None
    #: The self-hosted model's sampling frozen at submission; null is its default.
    model_sampling: dict[str, float | int | str] | None = None
    #: The same for a self-hosted judge; null when it had none or the judge is not one.
    judge_model_sampling: dict[str, float | int | str] | None = None
    #: The Studio model's load settings and lanes frozen at submission, by
    #: `LOAD_SETTINGS` name; a setting that is absent was not set.
    model_load_settings: dict[str, str | list[str]] = Field(default_factory=dict)
    model_parallel_slots: int | None = None
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)
    #: Historical/raw-insert rows may predate the exact selector registry.
    #: Values remain hidden because this channel may have been abused to store
    #: credentials; names and count are enough to repair or re-submit the job.
    refused_env_names: list[str] = Field(default_factory=list)
    refused_env_count: int = Field(default=0, ge=0)
    #: Populated once the worker has launched Harbor: a pid locally, a GKE job
    #: name in cloud. Its presence is what distinguishes "queued" from
    #: "running somewhere we can find again".
    external_ref: str | None = None
    attempts: int = 0
    last_error: str | None = None
    failure_stage: str | None = None
    failure_reason: str | None = None
    failure_retryable: bool | None = None
    retry_of_job_id: UUID | None = None
    retry_of_trial_id: UUID | None = None
    replaced_by_job_id: UUID | None = None
    replaced_by_job_status: str | None = None
    submitted_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    #: Job detail only when requested. Null means the viewer has no task target.
    navigation_task_id: UUID | None | MISSING = MISSING  # type: ignore[valid-type]


class VisibilityUpdate(BaseModel):
    """Move a task along D17's ladder.

    Typed as the full `TaskVisibility` rather than a restricted subset so the
    three curation-only values produce a *reasoned* 403 -- "that value records
    an accepted review, not a preference" -- instead of an enum validation
    error listing three values with no explanation of why they are missing.
    """

    visibility: TaskVisibility


class ApiKeyCreate(BaseModel):
    """A key the caller makes for themselves; the name is how they tell keys apart."""

    label: str = Field(min_length=1, max_length=100)
    #: 90 days unless chosen, a year at most; a workflow's key takes none (ADR-0013).
    expires_in_days: int = Field(default=90, ge=1, le=365)
    #: Optional trace folder for this key; set only at creation, cleared on delete.
    workflow_id: UUID | None = None


class GatewayCallsSetting(BaseModel):
    """Settings' "Keep a record of my gateway calls": on, each call through the
    gateway is kept; off, none is, once the gateway has the change."""

    record: bool


class GatewayCallDeletionStatus(BaseModel):
    """The caller's deletion status and generation, null before the first request."""

    requested: bool
    pending: bool
    generation: int | None


class GatewayCallRecordRead(ORMModel):
    """One indexed gateway call owned by the caller, omitting its raw GCS path."""

    call_id: str
    key_kind: str
    se_key_prefix: str | None = None
    job_id: str | None = None
    trial_id: str | None = None
    saved_key: str | None = None
    session: str | None = None
    agent: str | None = None
    parent_agent: str | None = None
    trace_id: str | None = None
    traceparent: str | None = None
    model: str | None = None
    provider: str | None = None
    status: str
    error_code: str | None = None
    started_at: datetime | None = None
    first_token_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None
    size_bytes: int | None = None
    created_at: datetime


class GatewayCallRecordPage(BaseModel):
    """One keyset-paginated page of the caller's indexed gateway calls."""

    items: list[GatewayCallRecordRead]
    limit: int
    next_cursor: str | None = None


class GatewayCallSessionRead(ORMModel):
    """One grouped gateway-call session summary for the caller."""

    se_key_prefix: str | None = None
    session: str | None = None
    job_id: str | None = None
    trial_id: str | None = None
    call_count: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    last_created_at: datetime


class GatewayCallSessionPage(BaseModel):
    """One keyset-paginated page of the caller's grouped gateway-call sessions."""

    items: list[GatewayCallSessionRead]
    limit: int
    next_cursor: str | None = None


FollowOriginMode = Literal["manual", "auto"]


class FollowOriginWrite(BaseModel):
    """Explicit follow-origin setting (`manual` or `auto`), or `null` to inherit."""

    model_config = ConfigDict(extra="forbid")

    follow_origin: FollowOriginMode | None


class FollowOriginRead(BaseModel):
    """Stored follow-origin override (`null` when inherited) and resolved mode."""

    follow_origin: FollowOriginMode | None
    effective_follow_origin: FollowOriginMode


class ApiKeyRead(ORMModel):
    """One key as Settings lists it: never its secret or hash."""

    prefix: str
    #: How the key's text begins: this deployment's key prefix, then `prefix`.
    starts_with: str
    label: str | None
    workflow_id: UUID | None = None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    #: True when this key has a minted, unreleased LiteLLM gateway key.
    reaches_models: bool = False


class ApiKeyCreated(BaseModel):
    """The new key, shown this once; only `api_key.prefix` can be seen again."""

    key: str
    api_key: ApiKeyRead
    #: False when the gateway did not take the key: it works for the API, not models.
    reaches_models: bool = False
    #: Where a tool calls models with this key; null with no gateway deployed.
    gateway_base_url: str | None = None


class ShareCreate(BaseModel):
    """Grant one user access to one task version."""

    user_id: str = Field(min_length=1)
    #: `false` is the `shared` rung, `true` the `collaborative` one. Defaulted
    #: to read-only: a grant that omits the field hands out reading, never
    #: writing.
    can_edit: bool = False


class ShareRead(ORMModel):
    task_id: UUID
    user_id: str
    can_edit: bool
    granted_by: str
    granted_at: datetime


class TrustCreate(BaseModel):
    """The local validity gate document (`se task validate --json`) it rests on."""

    evidence: dict[str, Any]


class TrustRead(ORMModel):
    """The receipt for one trusted version: its exact digest, by whom and when."""

    task_id: UUID
    digest: str
    trusted_by: str
    trusted_at: datetime


class StartLine(BaseModel):
    """One start sheet line; `fix` is set only where something is missing."""

    heading: str
    text: str
    fix: str | None = None


class StartSheetRead(BaseModel):
    """What will start on the site for a task and what is missing."""

    lines: list[StartLine]
    #: Files of an unsent task the sheet reads that came empty, for `se` to send.
    unread: list[str] = Field(default_factory=list)


class BundleIngestResponse(BaseModel):
    task: TaskRead
    #: Harbor's content digest for the bundle.
    digest: str
    archive_digest: str | None = None
    size_bytes: int
    #: False when the digest was already indexed. The status code says the same
    #: thing (201 vs 200); this makes it readable without inspecting it.
    created: bool
    validity_gate: ValidityGateRead
    #: The uploaded task's start sheet; a lookup by digest leaves it empty.
    start_sheet: list[StartLine] = Field(default_factory=list)


class UploadFileRef(BaseModel):
    """One file of a task to upload: its path in the task, sha256, size and mode."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=4096)
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    size: int = Field(ge=0)
    executable: bool = False


class UploadSessionCreate(BaseModel):
    """Task or trace-group file list sent ahead of bytes; omit `kind` for tasks.
    For `kind='trace_group'`, pass exactly one of `folder` or `folder_id`."""

    model_config = ConfigDict(extra="forbid")

    # Review (PR 3446), declined: user-facing in-app docs (`docs_seed/tasks.json`)
    # ship with the Agent Traces UI in STA-172 PR 7 once the UI and CLI exist.
    #: Upload target kind: `task` (default) or `trace_group` (STA-281).
    kind: Literal["task", "trace_group"] = "task"
    history_task_id: UUID | None = None
    #: The `org/name` being pushed; only the caller's versions of it skip files.
    task: str | None = Field(default=None, max_length=512)
    #: Target trace folder name for `kind='trace_group'` (created if missing).
    folder: str | None = Field(default=None, min_length=1)
    #: Target owned trace folder id for `kind='trace_group'` (owner-only).
    folder_id: UUID | None = None
    #: Optional display label for the finalized `TraceGroup`.
    label: str | None = Field(default=None, min_length=1)
    # Review finding (STA-349, cap files or pre-parse body) shown invalid:
    # STA-349 removes the undated schema bound under Code rule 12; a new
    # pre-parse cap needs a dated incident, while open_session still enforces
    # MAX_BUNDLE_ENTRIES.
    files: list[UploadFileRef] = Field(min_length=1)
    #: `se push --allow` globs, applied by the credential check at finalize.
    allow: list[Annotated[str, StringConstraints(max_length=MAX_ALLOW_GLOB_CHARS)]] = (
        Field(default_factory=list, max_length=MAX_ALLOW_GLOBS)
    )

    @model_validator(mode="after")
    def _check_kind_fields(self) -> UploadSessionCreate:
        """Keep task-only and trace_group-only fields mutually exclusive."""
        if self.kind == "trace_group":
            if (self.folder is None) == (self.folder_id is None):
                raise ValueError(
                    "trace_group uploads require exactly one of folder or folder_id"
                )
            if self.folder is not None:
                if "\x00" in self.folder:
                    raise ValueError("folder name must not contain NUL bytes")
                stripped = self.folder.strip()
                if not stripped:
                    raise ValueError("folder name must not be blank")
                self.folder = stripped
            if self.label is not None:
                if "\x00" in self.label:
                    raise ValueError("label must not contain NUL bytes")
                stripped_label = self.label.strip()
                if not stripped_label:
                    raise ValueError("label must not be blank")
                self.label = stripped_label
            if self.task is not None or self.allow or self.history_task_id is not None:
                raise ValueError(
                    "trace_group uploads do not accept task or allow or history_task_id"
                )
        else:
            if (
                self.folder is not None
                or self.folder_id is not None
                or self.label is not None
            ):
                raise ValueError(
                    "task uploads do not accept folder, folder_id, or label"
                )
        return self


class HistoryImportRead(BaseModel):
    """Trial counts from one private history upload."""

    history_summary: dict[str, int]
    created: bool


class UploadSessionRead(BaseModel):
    """An open upload: what the client still has to send, and until when."""

    session_id: UUID
    expires_at: datetime
    file_count: int
    #: Files whose bytes the caller's own versions do not already hold.
    needed_count: int
    needed_bytes: int


class UploadTargetRead(BaseModel):
    """Where one needed file goes: an API PUT, or a signed storage PUT, which must
    carry the header `x-goog-content-length-range: <size>,<size>`."""

    ordinal: int
    path: str
    size: int
    protocol: Literal["signed-put", "put"]
    #: Absolute for `signed-put`; relative to the API for `put`.
    url: str


class UploadTargetPage(BaseModel):
    """A page of upload targets; `next_start` asks for the next one."""

    items: list[UploadTargetRead]
    next_start: int | None = None


class TaskFacetField(StrEnum):
    """Which task columns may be tallied by `GET /tasks/facets`.

    A closed enum rather than a free-text column name. The value reaches a
    `GROUP BY`, so accepting an arbitrary string would be both an injection
    surface and an enumeration one -- a caller could tally `contributor_id` and
    read off the shape of everyone's estate from the counts alone.

    Both members are already `?`-filterable on `GET /tasks` and both are
    low-cardinality, which is what makes a facet chip useful: the tally is the
    index, and clicking a value hands it straight back as a filter.
    """

    DOMAIN = "domain"
    CATEGORY = "category"
    DIFFICULTY = "difficulty"


class TaskFacetValueRead(BaseModel):
    """One distinct value and how many tasks carry it."""

    value: str
    count: int


class TaskFacetRead(BaseModel):
    """A tally of one task column across the curated corpus.

    `total` counts every task in scope, including those whose facet value is
    null -- so `total` and the sum of `values[].count` are allowed to differ,
    and the gap is exactly the number of tasks with no value for this field.
    Reporting only the sum would quietly under-report the corpus; reporting
    only `total` would make the chips look like they cover everything.
    """

    field: TaskFacetField
    values: list[TaskFacetValueRead]
    total: int


class TaskTreeEntryRead(ORMModel):
    """One entry of a published task's layer manifest.

    Deliberately the same field names as `AuthoringTreeEntryRead`, plus `mode`.
    The two describe the same manifest at two points in its life -- a draft's
    working tree and the immutable task it was published as -- so a client that
    renders one must be able to render the other without a translation table.

    `mode` is the manifest's *text* spelling (`"0644"` / `"0755"`) rather than
    the integer the decoder hands back. JSON has no octal literal, so an
    integer would reach the frontend as `420` and every consumer would have to
    know to print it in base 8; the manifest already stores the text form, and
    returning it verbatim keeps one spelling from end to end.
    """

    path: str
    directory: bool
    digest: str | None
    size_bytes: int | None
    #: Null for directories, which carry no file metadata by construction.
    mode: str | None


class StartEnvNameRead(BaseModel):
    """One name a package's `.env.example` declares; a commented line is optional."""

    name: str
    optional: bool


class StartEnvLoginRead(BaseModel):
    """What one of the caller's saved logins can fill a name with, never its secret."""

    credential_id: UUID
    label: str
    part: LoginPart


class StartEnvAgentLoginRead(BaseModel):
    """The harnesses, and the programs they install, that a saved login can go to."""

    credential_id: UUID
    clis: list[str]
    gateway_clis: list[str] = Field(default_factory=list)


class StartEnvJudgeLoginRead(BaseModel):
    """The names that give the package's judge a saved login its grader can reach."""

    credential_id: UUID
    env: StartEnv


class TaskStartEnvRead(BaseModel):
    """What the task page offers for the `.env` of a version's own `start.sh`."""

    names: list[StartEnvNameRead]
    logins: list[StartEnvLoginRead]
    agent_logins: list[StartEnvAgentLoginRead]
    gateway_seats: list[str] = Field(default_factory=list)
    judge_logins: list[StartEnvJudgeLoginRead]
    site_grades: bool = False
    verifier_in_place_names: list[str] = Field(default_factory=list)
    verifier_required_names: list[str] = Field(default_factory=list)
    judge_env_prefix: str = JUDGE_ENV_PREFIX


class TaskTreeRead(BaseModel):
    """A page of a published task's file tree.

    Not `Page[TaskTreeEntryRead]`, for the same reason `AuthoringTreeRead` is
    not: the draft analogue shipped with `entries` and a client already parses
    that name. Renaming the field for symmetry with `Page` would break the one
    consumer this endpoint exists for.
    """

    entries: list[TaskTreeEntryRead]
    total: int
    limit: int
    offset: int


class TaskFileRead(ORMModel):
    """One verified text file from a published task's immutable bundle."""

    path: str
    content: str
    digest: str
    size_bytes: int
    mode: str


# --------------------------------------------------------------------------
# canonical dataset publications (ticket 116 M2, read side)
# --------------------------------------------------------------------------
#
# `canonical_dataset_publications` is the provenance record for one curated
# import: which upstream revision it came from, which converter produced it,
# and under what licence it may be used. The rows have existed since M2 and had
# no HTTP surface at all, so the frontend identified the corpus by
# `provenance=benchmark_reference` -- which is correct while exactly one
# publication exists and silently merges two the moment a second lands.


class DatasetFacetValue(ORMModel):
    key: str
    label: str
    value: str
    benchmark_count: int


class DatasetFacets(ORMModel):
    domains: list[DatasetFacetValue]
    capabilities: list[DatasetFacetValue]
    categories: list[DatasetFacetValue]


class DatasetRead(ORMModel):
    """One canonical publication, as a list row.

    `org` comes from the legacy `datasets` row this publication projects;
    everything else is the publication's own. The two are joined rather than
    denormalised because the FK is on `(dataset_id, name, version)` -- the
    publication already cannot disagree with the row it names.
    """

    dataset_id: UUID
    org: str
    name: str
    version: str
    task_count: int
    scored_run_count: int
    matching_task_count: int | None = None
    description: str | None
    license_expression: str
    source_revision_kind: str
    source_revision_value: str
    source_published_at: datetime | None
    created_at: datetime


class DatasetPage(Page[DatasetRead]):
    """A page stamped with the benchmark library's current ordering digest."""

    order_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    filtering_supported: Literal[True] = True


class DatasetComponentRead(ORMModel):
    """One app a publication depends on, bound to an approved catalog component.

    Only the `canonical_dataset_components` bindings appear here. The private
    ones (`canonical_dataset_private_components`) are deliberately absent: they
    name components that were never published to the catalog, and this is an
    endpoint any authenticated principal may read.
    """

    app_identity: str
    app_slug: str
    app_version: str
    component_id: UUID
    component_digest: str
    layer_manifest_digest: str


class DatasetDetail(DatasetRead):
    """One publication with the whole provenance record.

    Every field is a column on `canonical_dataset_publications`. Nothing is
    derived and nothing is inferred -- a provenance panel that showed a
    computed value would be claiming something the import never recorded.
    """

    manifest_digest: str
    manifest_format: str
    converter_name: str
    converter_version: str
    converter_source_commit: str | None
    converter_mapping_digest: str
    harbor_version: str
    harbor_source_commit: str | None
    source_upstream: str
    source_digest: str | None
    license_source: str | None
    notices: list[str]
    created_by: str
    components: list[DatasetComponentRead]


class DatasetTaskCountsRequest(BaseModel):
    """The member ids one Tasks page is showing."""

    task_ids: list[UUID] = Field(default_factory=list)


class DatasetTaskCountRead(BaseModel):
    """One member's viewer-scoped counts and per-page facts."""

    task_id: UUID
    run_count: int
    graded_trial_count: int
    run_readiness: RunReadinessRead | None = None
    source_benchmark: str | None = None
    fork_origin: ForkOriginRead | None = None


class DatasetTaskRead(BaseModel):
    """One membership row, in corpus order, with the task it names.

    The membership facts (`harbor_name`, `bundle_path`, the counts, the
    dimensions) live only on `canonical_dataset_tasks`: they are what the
    converter observed about this task *as a member of this dataset*, and
    reading them off the task row would be reading a different question's
    answer.

    `task` is nested rather than flattened so the frontend can reuse the
    `TaskRead` parser it already has, and so a field added to `TaskRead` cannot
    silently collide with a membership column of the same name.
    """

    ordinal: int
    source_task_id: str
    harbor_name: str
    bundle_path: str
    bundle_manifest_digest: str
    step_count: int
    criterion_count: int
    dimensions: list[str]
    app_identities: list[str]
    environment_type: str
    verifier_environment_mode: str
    run_count: int
    graded_trial_count: int = Field(default=0, ge=0)
    task: TaskRead


TaxonomyKey = Annotated[str, StringConstraints(max_length=128)]


class CustomBenchmarkWrite(BaseModel):
    """A custom benchmark's identity; taxonomy keys come from the registry."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    #: Ordered keys, first is primary; checked against the registry's caps. The
    #: schema bounds sit above any registry cap, so only oversized input stops here.
    domain_keys: list[TaxonomyKey] = Field(min_length=1, max_length=32)
    capability_keys: list[TaxonomyKey] = Field(min_length=1, max_length=32)
    environment_keys: list[TaxonomyKey] = Field(default_factory=list, max_length=32)
    #: Twenty tags of at most 128 characters each.
    tags: list[Annotated[str, StringConstraints(max_length=128)]] = Field(
        default_factory=list, max_length=20
    )
    visibility: Literal["private", "public"] = "private"


class CustomBenchmarkRead(BaseModel):
    """A custom benchmark as its owner reads it, with its member count."""

    benchmark_id: UUID
    owner_id: str
    #: The owner's display name, shown on Community cards.
    owner_name: str | None = None
    can_edit: bool = False
    can_share: bool = False
    #: Whether the caller may launch runs: Edit access, or a published benchmark.
    can_launch: bool = False
    #: Whether the caller is an admin who may publish or unpublish it.
    can_publish: bool = False
    #: Published, and the caller is not an admin: its fields and members cannot change.
    locked: bool = False
    #: A repository keeps it, so whoever reads it can open Prompts; a share may be View.
    has_prompts: bool = False
    name: str
    description: str
    visibility: str
    domain_keys: list[str]
    capability_keys: list[str]
    environment_keys: list[str]
    taxonomy_version: str
    tags: list[str]
    task_count: int
    archived_at: datetime | None
    #: When an admin published it; null while private.
    published_at: datetime | None = None
    #: When an admin listed it on the public site, and when its documents last
    #: refreshed; the detail read fills these for an admin, and null otherwise.
    listed_at: datetime | None = None
    listing_refreshed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CustomBenchmarkOrder(BaseModel):
    """The full member list in its new order; omitted members are removed."""

    model_config = ConfigDict(extra="forbid")

    task_ids: list[UUID]
    # Review finding (STA-338, bound these arrays and the 409 detail) shown
    # invalid: STA-338 removes this undated cap under Code rule 12. No dated
    # incident is recorded. A pre-parse budget or a shorter 409 is a new cap.
    #: The members the client read; a member added since then refuses the save.
    expected_task_ids: list[UUID]


class CustomBenchmarkTaskRead(BaseModel):
    """One member at its ordinal, with the caller's graded run count and whether
    the caller may run it (`runnable_to`); a fork also needs write access."""

    ordinal: int
    run_count: int
    graded_trial_count: int = Field(default=0, ge=0)
    can_run: bool = False
    task: TaskRead


# Matches the benchmark page size requested by the principal (2026-08-26).
TASK_ID_PAGE_SIZE = 500


class CustomBenchmarkTaskCountsRequest(BaseModel):
    """The visible-page member ids a custom benchmark Tasks view requests."""

    model_config = ConfigDict(extra="forbid")

    task_ids: list[UUID] = Field(min_length=1, max_length=TASK_ID_PAGE_SIZE)
    include_unrunnable: bool = False


class CustomBenchmarkTaskCountRead(BaseModel):
    """One custom member's viewer-scoped counts, runnable grant, and page facts."""

    task_id: UUID
    run_count: int
    graded_trial_count: int = Field(default=0, ge=0)
    can_run: bool = False
    run_readiness: RunReadinessRead
    source_benchmark: str | None = None
    fork_origin: ForkOriginRead | None = None


class CustomBenchmarkTaskCountsResponse(BaseModel):
    """Visible-page member viewer facts plus optional benchmark-wide unrunnable ids."""

    items: list[CustomBenchmarkTaskCountRead]
    unrunnable_task_ids: list[UUID] | None = None


class TaxonomyTermRead(BaseModel):
    """One registry term a benchmark field may name."""

    key: str
    label: str
    definition: str


class TaxonomyAxisRead(BaseModel):
    """One taxonomy axis: its terms, selection cap and whether a primary is required."""

    axis: str
    max_selections: int
    requires_primary: bool
    terms: list[TaxonomyTermRead]


class TaxonomyRegistryRead(BaseModel):
    """The versioned taxonomy registry a custom benchmark is checked against."""

    version: str
    axes: list[TaxonomyAxisRead]


class ForkRequest(BaseModel):
    """Fork visible tasks under the caller's org, optionally into one benchmark."""

    model_config = ConfigDict(extra="forbid")

    task_ids: list[UUID] = Field(min_length=1, max_length=FORK_BATCH_LIMIT)
    benchmark_id: UUID | None = None
    new_benchmark: CustomBenchmarkWrite | None = None

    @model_validator(mode="after")
    def _one_target(self) -> ForkRequest:
        """Refuses a repeated task id, or both an existing and a new benchmark."""
        if len(set(self.task_ids)) != len(self.task_ids):
            raise ValueError("a task may appear only once")
        if self.benchmark_id is not None and self.new_benchmark is not None:
            raise ValueError("name an existing benchmark or a new one, not both")
        return self


class ForkResult(BaseModel):
    """The forks made, and the benchmark they joined when one was named."""

    forks: list[TaskRead]
    benchmark: CustomBenchmarkRead | None


class ForkUpdateFileRead(BaseModel):
    """One file the update changes: the origin's change, the owner's own edit kept, or
    a conflict, where both changed it and the origin's copy wins unless kept."""

    path: str
    source: Literal["origin", "fork", "conflict"]


class ForkUpdatePlanRead(BaseModel):
    """What updating a fork from its origin version to the newer accepted one does."""

    from_version: int
    to_version: int
    files: list[ForkUpdateFileRead]


class BehindForkRead(BaseModel):
    """A benchmark member the reader owns that an Update would move from its origin
    version to the origin's newest accepted one."""

    task_id: UUID
    org: str
    name: str
    from_version: int
    to_version: int


class BehindForkPage(BaseModel):
    """Behind members from one candidate page, its next ordinal and revision."""

    items: list[BehindForkRead]
    next_cursor: int | None
    revision: datetime


class BehindForkSummary(BaseModel):
    """Whether the reader owns an updateable member of a benchmark."""

    has_updates: bool


class ForkUpdateRequest(BaseModel):
    """The origin version the owner was shown, and conflicts whose fork copy stays."""

    model_config = ConfigDict(extra="forbid")

    to_version: int = Field(ge=1)
    keep_fork: list[str] = Field(default_factory=list)


class ForkRunReturnRead(ORMModel):
    """A fork whose runs count on the Library task it was forked from."""

    fork_task_id: UUID
    parent_task_id: UUID
    returned_at: datetime


class DatasetPipelineDefinitionRead(ORMModel):
    """A logical portfolio row; worker checkout paths are intentionally absent."""

    definition_id: UUID
    catalog_dataset_id: str
    manifest_path: str
    task_index_path: str
    source_id: str
    source_revision: str
    family: str
    readiness: str
    task_count: int
    adapter_name: str
    adapter_version: str
    mapping_digest: str
    admission_path: str | None
    admission_digest: str | None
    admission_decision: Literal["pass", "blocked"] | None
    catalog_digest: str
    blocked_reasons: list[str]
    active: bool
    observed_at: datetime


class UploadProgressRead(ORMModel):
    """Durable counters and one matching failure from the object inventory."""

    declared: int
    confirmed: int
    pending: int
    retrying: int
    failed: int
    verified_bytes: int
    last_progress: datetime | None
    next_retry: datetime | None
    error_class: str | None
    failed_digest: str | None


class DatasetPipelineRunRead(ORMModel):
    resume_of: UUID | None = None
    retry_at: datetime | None = None
    retry_attempt: int = 0
    upload_progress: UploadProgressRead | None = None
    run_id: UUID
    definition_id: UUID
    workflow_id: str | None
    status: str
    stage: str
    requested_by: str
    force_add: bool
    conversion_identity: str
    manifest_digest: str | None
    taxonomy_report_digest: str | None
    publication_dataset_id: UUID | None
    task_total: int | None
    failure_total: int | None
    classification_total: int | None
    classification_unresolved_total: int | None
    logical_bytes: int | None
    unique_bytes: int | None
    dedup_ratio: float | None
    walk_seconds: float | None
    upload_seconds: float | None
    replay_verified: bool | None
    error_code: str | None
    error_detail: str | None = None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class DatasetPipelineRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force_add: bool = False


class DatasetCatalogSyncRead(BaseModel):
    active: int
    blocked: int
    catalog_digest: str


# --------------------------------------------------------------------------
# trials (category A)
# --------------------------------------------------------------------------


class TrialRewardRead(ORMModel):
    dimension: str
    value: float | None
    status: RewardStatus
    error: str | None
    attempts: int | None
    kind: str | None

    @field_validator("attempts", mode="before")
    @classmethod
    def _attempts_are_integers(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("reward attempts must be an integer, not bool")
        return value

    @model_validator(mode="after")
    def _outcome_is_consistent(self) -> TrialRewardRead:
        validate_reward_outcome(
            status=self.status,
            value=self.value,
            error=self.error,
            attempts=self.attempts,
            kind=self.kind,
        )
        return self


class TrialRewardsRead(BaseModel):
    """A trial's rewards with the grading method its task declares, when requested."""

    rewards: list[TrialRewardRead]
    #: Null when the viewer cannot read the task or it declares no simple method.
    declared_grading_type: str | None = None


class TrialCriterionResultRead(ORMModel):
    """RewardKit's scrubbed evidence for one criterion, transcribed verbatim."""

    dimension: str
    criterion_id: str
    criterion_name: str | None
    score: float | None
    weight: float | None
    passed: bool | None
    raw: str | None
    reasoning: str | None
    description: str | None
    status: RewardStatus
    error: str | None
    attempts: int | None
    kind: str | None
    judge_agent: str | None
    judge_model: str | None


class TrialAnalyzeRequest(BaseModel):
    """Omitted targets reuse the caller's last analysis or source trial settings."""

    model_config = ConfigDict(extra="forbid")

    agent: str | None = Field(default=None, min_length=1, max_length=200)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    credential_id: UUID | None = None


class TrialAnalysisRead(BaseModel):
    """One retained analysis attempt, with timestamps and report availability."""

    job_id: UUID
    source_trial_id: UUID
    status: str
    agent: str
    model: str
    created_at: datetime
    result_recorded_at: datetime | None = None
    report_available: bool = False
    report: dict[str, Any] | None = None
    error: str | None = None


#: Distinct repair paths (ticket 170); the literal lives with the service.
TrialAnalysisBlockedCode = BlockedCode


class TrialAnalysisReadiness(BaseModel):
    """Whether the caller can launch analysis right now, and with what.

    Server-owned (170); guidance for the setup control, not authorization.
    """

    model_config = ConfigDict(extra="forbid")

    artifact_available: bool
    agent: str
    model: str
    credential_required: bool
    runnable: bool
    blocked_code: TrialAnalysisBlockedCode | None = None
    blocked_reason: str | None = None
    credential_options: list[UserCredentialRead] = Field(default_factory=list)
    preselected_credential_id: UUID | None = None
    platform_gateway_available: bool = False
    platform_gateway_reason: str | None = None


class AttemptFailureRead(BaseModel):
    """Structured failure of an attempt: phase, stable code, bounded detail (166)."""

    phase: Literal["agent", "verifier"]
    code: str
    message: str | None = None
    retryable: bool


class HumanPreferenceRead(BaseModel):
    """What a run's launch declared its machine result to be, and how saved human
    review decisions treated its output."""

    #: `execution_integrity`: the grader only checks the run worked, and people
    #: rank the outputs; `task_score`: the grader's reward is the score.
    machine_result_role: MachineResultRole
    #: Whether people review the launch's outputs; a task can opt out of review and
    #: keep its `execution_integrity` role, so its runs never await a decision.
    review_enabled: bool = False
    #: Current decisions that chose this output, as the favorite or in a tie.
    preferred_count: int = 0
    #: Current decisions on rounds showing this output; a skip judges nothing.
    decided_count: int = 0
    #: Whether this output holds the most chosen votes so far across every round of
    #: its task's review; tied leaders all lead, and no output leads before a vote.
    leading: bool = False


class HumanReviewRunRead(BaseModel):
    """A run a review decision names, by the harness and model that produced it."""

    trial_id: UUID
    agent: str
    agent_version: str | None = None
    model: str | None = None


class HumanReviewLeaderRead(HumanReviewRunRead):
    """A run holding the most chosen votes in its task's review so far."""

    preferred_count: int
    decided_count: int


class TrialHumanReviewDecisionRead(BaseModel):
    """One reviewer's current decision on one round that showed this trial's output."""

    reviewer_id: str
    round_number: int
    #: The blind label this output carried in that reviewer's presentation.
    label: str
    outcome: HumanReviewOutcome
    #: Whether the decision chose this output, as the favorite or in a tie.
    chosen: bool
    saved_at: datetime
    #: The runs the decision chose, this one or others, among those the reader can open.
    chosen_runs: list[HumanReviewRunRead] = Field(default_factory=list)


class TrialHumanReviewRead(BaseModel):
    """Saved human review decisions on a trial's output, readable by anyone who can
    open the trial."""

    trial_id: UUID
    #: The run the task's review opens from (`/runs/{job_id}/human-review`); for a
    #: regrade, the run it grades.
    job_id: UUID | None = None
    #: Null when the viewer cannot read `GET /jobs/{job_id}`.
    readable_job_id: UUID | None = None
    #: The counts `TrialRead.human_preference` carries; null when no run group
    #: launched the trial's run.
    human_preference: HumanPreferenceRead | None = None
    decisions: list[TrialHumanReviewDecisionRead] = Field(default_factory=list)
    #: The winner so far of this output's task review, among runs the reader can
    #: open; several on a tie, none before any decision chooses an output.
    leaders: list[HumanReviewLeaderRead] = Field(default_factory=list)


class TrialRead(ORMModel):
    """Promoted columns only.

    Field names are Harbor's, verbatim. `n_input_tokens` in particular carries
    Harbor's semantics -- total input *including* cache -- and renaming it to
    something clearer would make every number a user compares against a Harbor
    report silently disagree.
    """

    trial_id: UUID
    job_id: UUID | None
    trial_name: str
    trial_uri: str | None
    task_id: UUID | None
    task_name: str
    #: Harbor's deprecated `Task.checksum` (bare hex), kept verbatim.
    task_checksum: str | None
    #: Harbor's durable content digest, from the trial lock. The join key.
    task_digest: str | None
    dataset_source: str | None
    agent_name: str
    agent_version: str | None
    model_name: str | None
    model_provider: str | None
    #: The CLI's own resolved model, e.g. `claude-sonnet-5` for a requested
    #: `anthropic/sonnet` alias; `None` when the trajectory did not carry one.
    resolved_model_name: str | None = None
    #: Public-safe effort from this trial's retained configuration, not its job.
    reasoning_effort: str | None = None
    #: What to show for it: the level this trial's own log states when it was not asked.
    effective_reasoning_effort: str | None = None
    #: The CLI's own version report; null where the trajectory only echoes a pin.
    reported_agent_version: str | None = None
    #: A pinned release checked against that report; null when unpinned.
    agent_version_check: VersionCheck | None = None
    credential_source: CredentialSource
    #: The trial's own job env selectors (430); `None` when the job carried no
    #: `REWARDKIT_JUDGE` -- an ungraded or programmatically-verified trial.
    judge: JudgeSelectorsRead | None = None
    #: Why no leaderboard can record this trial; `None` when it has a record.
    leaderboard_unrecorded: UnrecordedReasonRead | None = None
    verifier_environment_mode: str | None
    exception_type: str | None
    started_at: datetime | None
    finished_at: datetime | None
    n_input_tokens: int | None
    n_cache_tokens: int | None
    n_output_tokens: int | None
    retained_metrics: RetainedMetricsRead | None = None
    cost_usd: float | None
    cost_measurement_source: CostMeasurementSource | None
    submitted_by: str | None
    artifacts_digest: str | None
    grading_retryable: bool = False
    grading_retry_reason: str | None = None
    grading_retry_job_id: UUID | None = None
    grading_retry_job_status: str | None = None
    #: The trial the latest regrade produced, once that regrade succeeded.
    grading_retry_trial_id: UUID | None = None
    can_analyze: bool = False
    #: List rows only, null says nothing: job status for who may read the job, whether a
    #: `can_analyze` row's analysis runs, and whether its job's history read is served.
    job_status: RunStatus | None = None
    analysis_running: bool | None = None
    analysis_history_readable: bool | None = None
    #: #2281: whether the viewer can open the agent-tree folder this regraded trial
    #: came from, where a failed image build leaves its log (`?phase=agent`).
    agent_phase_folder: bool = False
    #: The trial's summary score, embedded in the list projection (ticket
    #: 139-A item 2). `TrialRead` is built from a `Trial` row and the scores
    #: are rows in `trial_rewards`, so a client listing trials previously had
    #: no reward at all -- which is why the task page's reward column was empty
    #: and its status heuristic read finished rows as "running".
    #:
    #: `reward_dimension` names where the number came from: the task's score
    #: dimension from its reward map row, then `reward`, then the
    #: highest-scoring dimension (`reward_rules.display_reward`). A
    #: bare float under a column headed "reward" that actually came from
    #: `accuracy` is a number that lies quietly.
    #:
    #: Both null when nothing scored. An errored reward row carries a null
    #: value and must not be read as a zero.
    reward: float | None = None
    reward_dimension: str | None = None
    #: Whether the task's pass measure marks this trial solved (the pass@k fact).
    solved: bool | None = None
    #: The task version it ran on (a returned fork's is its parent's); set by the list.
    task_version: int | None = None
    #: The launch's declared result role and saved preference counts; null when no
    #: run group launched this trial's run.
    human_preference: HumanPreferenceRead | None = None
    #: `failed` when the platform classified the attempt as failed before
    #: scoring; its reward rows are errored and `reward` stays null (166).
    attempt_outcome: Literal["failed"] | None = None
    attempt_failure: AttemptFailureRead | None = None
    #: A scored attempt's reason: `no_answer` when the agent gave no final output (166),
    #: `refusal` when the model refused the task and the attempt scored 0.
    score_reason: Literal["no_answer", "refusal"] | None = None
    #: True when that no-answer is a scored 0 because the agent produced output; which
    #: grade a board counts is `counted_trial`'s, not this flag's.
    no_answer_counts: bool = False
    #: True when this is the *public* view of someone else's trial, readable
    #: because its task is `benchmark`-visible. `trial_uri`, `submitted_by`,
    #: and `harbor_payload` are withheld on a redacted trial; see
    #: `services.trial_projection`. Defaults to False so every pre-existing
    #: construction keeps meaning "nothing was withheld" -- only the redacting
    #: projection sets it, so a new call site cannot claim redaction it did not
    #: perform.
    redacted: bool = False


class TrialLatestVersionRerunRead(BaseModel):
    """The run group and newer task version a no-output trial's page may rerun alone."""

    group_id: UUID
    task_id: UUID
    version: int


class TrialTeamMemberRead(ORMModel):
    """One team seat's lifecycle, assignment evidence, usage, and trace ref."""

    seat_name: str
    role: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    planned_cli: str | None = None
    planned_model: str | None = None
    planned_reasoning: str | None = None
    observed_cli: str | None = None
    observed_model: str | None = None
    observed_version: str | None = None
    observed_reasoning: str | None = None
    drifted: bool = False
    lifecycle_status: Literal[
        "completed", "unassigned", "startup_failed", "errored", "timed_out", "unknown"
    ]
    assigned: bool | None = None
    assignment_count: int | None = None
    startup_error: str | None = None
    trajectory_path: str | None = None
    n_steps: int | None = None
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    unpriced_requests: int | None = None
    trace_digest: str | None = None

    @field_validator("labels", mode="before")
    @classmethod
    def _default_labels(cls, value: object) -> dict[str, str]:
        """Coerce unset ORM defaults to an empty label map."""
        return normalize_member_labels(value)


class TrialDetail(TrialRead):
    """A trial with its rewards and, for the submitter, the Harbor document.

    `harbor_payload` is the whole validated `TrialResult`, so a client needing
    a field we did not promote reads it here rather than waiting for a column.
    It is **empty on a redacted trial**: the document embeds `trial_uri`,
    `config.trials_dir`, and the full agent configuration, and `trial_uri` is
    an absolute `file:///` path into the operator's home directory. Widening
    who may read a benchmark's *results* is not a decision to publish the
    machine those results were produced on.
    """

    rewards: list[TrialRewardRead] = Field(default_factory=list)
    #: Thinking tokens from the current metric projection; None when unreported.
    n_reasoning_tokens: int | None = None
    #: 445: always True, since a regrade rebuilds the route for a switched judge;
    #: kept so a web build one release behind still reads the field.
    grading_judge_switchable: bool = True
    #: The source job's `REWARDKIT_JUDGE`; None when it ran without a judge,
    #: so a judge-graded task regraded as-is finishes unscored again.
    grading_source_judge: str | None = None
    #: The task versions a grading retry may target, newest first (submitter only).
    grading_task_versions: list[GradingTaskVersionRead] = Field(default_factory=list)
    #: The one newer task a no-agent-output trial's page may rerun, when offered.
    latest_version_rerun: TrialLatestVersionRerunRead | None = None
    criterion_results: list[TrialCriterionResultRead] = Field(default_factory=list)
    #: Grader rubric task digest when recorded at grading ingest.
    grader_task_digest: str | None = None
    #: Explicit rubric revision identifier captured at grading ingest.
    rubric_revision: str | None = None
    #: Verifier completeness at ingest (complete, incomplete, withheld, errored).
    grade_status: Literal["complete", "incomplete", "withheld", "errored"] | None = None
    #: Per-seat lifecycle, assignment evidence, usage, and trace refs for team trials.
    team_members: list[TrialTeamMemberRead] = Field(default_factory=list)
    harbor_payload: dict = Field(default_factory=dict)
    #: Standalone trial detail only. Null means the viewer cannot open the task.
    navigation_task_id: UUID | None | MISSING = MISSING  # type: ignore[valid-type]
    #: Standalone trial detail only. Null means the viewer cannot read job detail.
    readable_job_id: UUID | None | MISSING = MISSING  # type: ignore[valid-type]
    #: The import's own record, for its submitter; null for everyone else and for
    #: a trial the platform ran.
    imported: TrialImportedRead | None = None
    #: Observability snapshot only: whose failure it was, by `class_of_failure`.
    #: Null means no failed attempt is recorded: the trial is scored, unscored or void.
    failure_class: (  # type: ignore[valid-type]
        Literal["agent", "grader", "system"] | None | MISSING
    ) = MISSING


# --------------------------------------------------------------------------
# review (category B)
# --------------------------------------------------------------------------


class AuthoringRevisionRead(BaseModel):
    """The immutable revision pinned by a draft review submission."""

    revision_id: UUID
    sequence: int
    manifest_digest: str
    harbor_digest: str


class SubmissionRead(ORMModel):
    submission_id: UUID
    task_id: UUID | None
    draft_revision_id: UUID | None
    contributor_id: str
    target: SubmissionTarget
    rfq_id: UUID | None
    evidence_history_id: UUID | None
    state: ReviewState
    assigned_reviewer_id: str | None
    is_qualifying: bool
    supersedes_submission_id: UUID | None
    submitted_at: datetime
    decided_at: datetime | None


class ReviewCommentIn(BaseModel):
    """Feedback anchored where the problem is.

    `anchor` is a path inside the bundle (`tests/reward.toml`) or a criterion
    id, so the workbench can render the comment next to the thing it is about.
    """

    anchor: str | None = None
    body: str = Field(min_length=1)


class ReviewCommentRead(ORMModel):
    comment_id: UUID
    position: int
    anchor: str | None
    body: str


class ReviewRead(ORMModel):
    review_id: UUID
    submission_id: UUID
    reviewer_id: str
    decision: ReviewDecision
    summary: str | None
    time_spent_seconds: int | None
    created_at: datetime
    comments: list[ReviewCommentRead] = Field(default_factory=list)


class SubmissionDetail(SubmissionRead):
    task: TaskRead | None = None
    draft_revision: AuthoringRevisionRead | None = None
    credential_provenance: CredentialProvenanceRead = Field(
        default_factory=CredentialProvenanceRead
    )
    reviews: list[ReviewRead] = Field(default_factory=list)


class SubmissionCreate(BaseModel):
    task_id: UUID | None = None
    draft_id: UUID | None = None
    expected_revision_id: UUID | None = None
    target: SubmissionTarget = SubmissionTarget.REVIEW_ONLY
    rfq_id: UUID | None = None

    @model_validator(mode="after")
    def _has_one_subject(self) -> SubmissionCreate:
        draft_selector = (
            self.draft_id is not None or self.expected_revision_id is not None
        )
        if (self.task_id is None) == (self.draft_id is None) or (
            draft_selector
            and (self.draft_id is None or self.expected_revision_id is None)
        ):
            raise ValueError(
                "provide task_id or draft_id with expected_revision_id, but not both"
            )
        return self


class DecisionCreate(BaseModel):
    decision: ReviewDecision
    summary: str | None = None
    comments: list[ReviewCommentIn] = Field(default_factory=list)
    time_spent_seconds: int | None = Field(default=None, ge=0)


# --------------------------------------------------------------------------
# catalog (category B)
# --------------------------------------------------------------------------


class ComponentCreate(BaseModel):
    kind: ComponentKind
    org: str
    name: str
    version: str
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    description: str | None = None
    license: str | None = None
    app_id: UUID | None = None
    is_paid: bool = False
    price_usd_cents: int | None = Field(default=None, ge=0)


class ComponentRead(ORMModel):
    component_id: UUID
    kind: ComponentKind
    org: str
    name: str
    version: str
    digest: str
    publisher_id: str
    app_id: UUID | None
    description: str | None
    license: str | None
    is_paid: bool
    price_usd_cents: int | None
    review_state: SecurityReviewState
    superseded_by_component_id: UUID | None
    created_at: datetime


# --------------------------------------------------------------------------
# self-hosted endpoints (ticket 144, ADR-0006)
# --------------------------------------------------------------------------


#: A saved secret as it was issued: a line break left in a key reaches the auth
#: header, and the request is refused. Length is checked after the cleanup.
CredentialSecret = Annotated[
    str, AfterValidator(without_stray_whitespace), Field(min_length=1)
]


class EndpointCreate(BaseModel):
    """Register a self-hosted model server the platform may route to."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=120)
    access: EndpointAccess
    #: Relay mode: the port the server listens on at the user's machine.
    local_port: int | None = Field(default=None, ge=1, le=65535)
    #: Public mode: the HTTPS origin (optional path) the platform fetches.
    public_url: str | None = Field(default=None, max_length=2048)
    #: Write-only bearer the server itself requires (LM Studio token, vLLM
    #: --api-key, a LiteLLM virtual key). Never returned.
    upstream_api_key: CredentialSecret | None = None

    @model_validator(mode="after")
    def access_names_its_route(self) -> EndpointCreate:
        if self.access is EndpointAccess.RELAY and self.public_url:
            raise ValueError("a relay endpoint takes no public URL")
        if self.access is EndpointAccess.PUBLIC_URL and self.local_port:
            raise ValueError("a public endpoint takes no local port")
        return self


class EndpointUpdate(BaseModel):
    """Edit label, public URL, and/or the upstream token in place.

    A field left out of the body is kept; `upstream_api_key: null` clears it.
    `model_fields_set` is how the router tells "kept" from "cleared" apart.
    """

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=120)
    public_url: str | None = Field(default=None, max_length=2048)
    upstream_api_key: CredentialSecret | None = None

    @model_validator(mode="after")
    def some_field_was_set(self) -> EndpointUpdate:
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        if "public_url" in self.model_fields_set and self.public_url is None:
            raise ValueError("public_url cannot be cleared")
        if "label" in self.model_fields_set and self.label is None:
            raise ValueError("label cannot be cleared")
        return self


def _no_nul(value: str) -> str:
    """Refuse NUL, which Postgres cannot store, before a request is persisted."""
    if "\x00" in value:
        raise ValueError("Studio load settings cannot contain NUL")
    return value


_StudioLoadSetting = Annotated[str, AfterValidator(_no_nul)]


class StudioLoadRequest(BaseModel):
    """``POST .../models/{gateway_alias}/load`` body."""

    model_config = ConfigDict(extra="forbid")

    context_length: int = Field(ge=1024)
    lanes: int = Field(ge=1, le=64)
    gguf_variant: _StudioLoadSetting | None = None
    cache_type_kv: _StudioLoadSetting | None = None
    speculative_type: _StudioLoadSetting | None = None
    gpu_memory_mode: _StudioLoadSetting | None = None
    llama_extra_args: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("llama_extra_args")
    @classmethod
    def _args_are_short(cls, value: list[str]) -> list[str]:
        """Bound each extra argument before forwarding it to Studio."""
        if any(len(item) > 200 for item in value):
            raise ValueError(
                "each llama_extra_args entry must be 200 characters or fewer"
            )
        for item in value:
            _no_nul(item)
        return value

    @model_validator(mode="after")
    def _persisted_size_is_bounded(self) -> Self:
        """Bound the JSON serialization stored and returned for each load request."""
        if len(json.dumps(self.model_dump()).encode("utf-8")) > 32768:
            raise ValueError(
                "Studio load settings must serialize to 32768 bytes or fewer"
            )
        return self

    def settings(self) -> LoadSettingValues:
        """The set optional settings, by `LOAD_SETTINGS` name."""
        values = {
            setting.name: getattr(self, setting.name) for setting in LOAD_SETTINGS
        }
        return {
            name: tuple(value) if isinstance(value, list) else value
            for name, value in values.items()
            if value
        }


class StudioLoadOptionsRead(BaseModel):
    """What the launcher prefills for this model; null off an Unsloth Studio."""

    requested: StudioLoadRequest | None = None
    native_context_length: int | None
    context_length: int | None
    parallel_slots: int | None
    gguf_variant: str | None
    speculative_decoding: bool | None
    server_build: str | None
    #: What the model's last load reported, by `LOAD_SETTINGS` name; a setting
    #: that is absent was not set.
    settings: dict[str, str | list[str]] = Field(default_factory=dict)


class SamplingFieldRead(BaseModel):
    """One sampling field a model's owner may set, as the registry states it."""

    name: str
    label: str
    description: str
    kind: Literal["float", "int", "choice"]
    minimum: float
    maximum: float | None
    exclusive_minimum: bool
    #: A choice field's values for this model; one value means it cannot be changed.
    choices: list[str] = Field(default_factory=list)
    #: Gateway protocols whose requests carry the field to the server.
    protocols: list[str]


class EndpointModelRead(BaseModel):
    """One model of a self-hosted endpoint as the settings read returns it."""

    model_id: str
    display_name: str
    #: The slash-free gateway alias; also the run-surface provider model id.
    gateway_alias: str
    harbor_model_name: str
    supports_tools: bool | None
    supports_vision: bool | None
    supports_reasoning: bool | None
    #: Effort tiers the server stated; null when it never said.
    reasoning_efforts: list[str] | None = None
    default_reasoning_effort: str | None = None
    context_length: int | None
    loaded: bool | None
    model_format: str | None
    #: The build runs are pinned to: probed, else the owner's declaration, which after
    #: a rejected report is the override; clearing it brings the mark back.
    quantization: str | None
    declared_quantization: str | None = None
    quantization_source: Literal["probed", "declared"] | None = None
    #: The server stated a build the platform rejects: declare the build it serves.
    quantization_unrecognized: bool = False
    training_context_length: int | None
    parameter_count: int | None
    size_bytes: int | None
    parallel_slots: int | None
    speculative_decoding: bool | None
    server_build: str | None
    judge_certified: bool
    judge_certified_at: datetime | None
    judge_certification_reason: str | None
    seen_at: datetime
    disappeared_at: datetime | None
    #: Prefill for the Studio launcher; null for every other server kind.
    load_options: StudioLoadOptionsRead | None = None
    #: What a run on this model uses: the owner's values and the reasoning literal;
    #: an absent number is the server's default.
    sampling: dict[str, float | int | str] | None = None
    sampling_fields: list[SamplingFieldRead] = Field(default_factory=list)


class EndpointModelDeclare(BaseModel):
    """Owner-declared GGUF quantization for a model the server did not describe."""

    model_config = ConfigDict(extra="forbid")

    #: Required so an omitted field never clears; null clears explicitly.
    declared_quantization: str | None = Field(max_length=100)


class EndpointModelSamplingSet(BaseModel):
    """The whole of a model's sampling: a field left out or null is cleared."""

    model_config = ConfigDict(extra="forbid")

    sampling: dict[str, StrictFloat | StrictInt | StrictStr | None]

    @field_validator("sampling")
    @classmethod
    def _within_the_registry(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Refuse an unknown field or an out-of-range value, naming the field."""
        validate_sampling(value)
        return value

    def values(self) -> SamplingValues:
        """The set values in their stored form, with cleared fields left out."""
        return validate_sampling(self.sampling)


class EndpointRead(BaseModel):
    endpoint_id: UUID
    label: str
    access: EndpointAccess
    server_kind: ServerKind | None
    public_url: str | None
    relay_port: int | None
    has_upstream_key: bool
    anthropic_dialect: bool
    status: EndpointStatus
    created_at: datetime
    last_seen_at: datetime | None
    last_probe_at: datetime | None
    revoked_at: datetime | None
    #: Why the last probe in this response failed, when it did.
    probe_reason: str | None = None
    models: list[EndpointModelRead] = Field(default_factory=list)


class ConnectorDownload(BaseModel):
    platform: str
    url: str
    sha256: str
    binary: str


class ConnectorRead(BaseModel):
    """Shown once, at creation: the token inside is never readable again."""

    frpc_toml: str
    run_commands: dict[str, str]
    relay_host: str
    relay_port: int
    assigned_port: int
    #: The relay CA the connector pins, saved as `ca_file_name` beside frpc.toml.
    ca_pem: str
    ca_file_name: str
    frp_version: str
    downloads: list[ConnectorDownload]


class EndpointCreated(BaseModel):
    endpoint: EndpointRead
    connector: ConnectorRead | None


# --------------------------------------------------------------------------
# Studio load/unload (studio-load, layer 1 of 3)
# --------------------------------------------------------------------------


class StudioLoadStatus(BaseModel):
    """Load/unload progress, combining the process-local job and the live poll."""

    state: Literal["loading", "loaded", "failed", "idle"]
    phase: str | None = None
    fraction: float | None = None
    bytes_loaded: int | None = None
    bytes_total: int | None = None
    error: str | None = None
    started_at: datetime | None = None


# --------------------------------------------------------------------------
# credential vault (SPEC 5.3c, 8.4j -- ticket 101)
# --------------------------------------------------------------------------


def proxy_origin(value: str) -> str:
    """Accept the base address or its OpenAI-compatible /v1 root."""
    from urllib.parse import urlsplit

    # Reviewed 2026-12-12. Linked peers require a full .ts.net name for peer
    # lookup and TLS verification. A literal CGNAT address cannot identify that peer.
    url = validate_public_base_url(value).removesuffix("/v1")
    if urlsplit(url).port == 0 or any(ch.isspace() for ch in url):
        raise ValueError("Invalid API proxy URL")
    return url


class TailnetWrite(BaseModel):
    """A named reusable, ephemeral Tailscale auth key."""

    # 2026-12-12: a 1 MiB name reached the row and a 1 MiB key made a
    # 1,398,225-byte vault envelope. Bound both before cleaning the pasted key.
    label: str = Field(min_length=1, max_length=120)
    secret: Annotated[
        str,
        Field(max_length=4096),
        AfterValidator(without_stray_whitespace),
        Field(min_length=1),
    ]


class TailnetRead(BaseModel):
    """The only tailnet fields returned to the owner."""

    tailnet_id: UUID
    label: str
    #: When the key was saved, as Tailscale ends one after 90 days at most; None for one
    #: saved before the date was kept.
    saved_at: datetime | None


class UserCredentialCreate(BaseModel):
    """Register one provider credential. The secret is write-only."""

    provider: CredentialProvider
    kind: CredentialKind
    #: The user's own name for it. Their words, because two keys from the same
    #: provider are otherwise indistinguishable in a list.
    #:
    #: Optional. A caller who declines to name one gets the provider's own
    #: display name in this format (`register_credential`), not an empty string
    #: and not a 422 -- and never whatever ad-hoc debug string a client happened to
    #: send, which is how a production row ended up named after a test run.
    #: Sign-ins follow the same rule by the approved plan (2026-11-09): one name space
    #: per person, and both Settings forms check the pattern before they send.
    label: str | None = Field(
        default=None, min_length=1, max_length=120, pattern=SAVED_KEY_NAME_PATTERN
    )
    #: The token, key, or `auth.json` blob. Refused under 8 characters -- see
    #: `ge_cli_core.scrubber` for why that is an artifact-integrity rule rather
    #: than a password-strength one.
    secret: CredentialSecret
    proxy_url: str | None = None
    tailnet_id: UUID | None = None
    #: When the provider says it stops working, if known (a sign-in's own expiry wins).
    #: Stored, surfaced, and enforced at run time; refresh is unspecified and not built.
    expires_at: datetime | None = None
    #: The owner's admin key this API key reads its spend through, if any.
    admin_credential_id: UUID | None = None
    #: An admin key's balance copied from the provider (USD), with the day read.
    stated_balance: Annotated[Decimal, Field(ge=0, lt=MAX_STATED_BALANCE)] | None = None
    stated_balance_on: date | None = None

    @model_validator(mode="after")
    def balance_comes_with_its_day(self) -> UserCredentialCreate:
        """Refuse a balance without the day it was read, or a day without a balance."""
        if (self.stated_balance is None) != (self.stated_balance_on is None):
            raise ValueError("send the balance and the day it was read together")
        return self

    @model_validator(mode="after")
    def api_key_only_providers(self) -> UserCredentialCreate:
        """Bind proxy credentials to supported providers and public destinations."""
        if self.kind is CredentialKind.API_PROXY:
            if self.provider not in PROXY_PROVIDERS or not self.proxy_url:
                raise ValueError("An API proxy needs a supported provider and URL")
            self.proxy_url = proxy_origin(self.proxy_url)
            return self
        if self.proxy_url is not None or self.tailnet_id is not None:
            raise ValueError("Only an API proxy takes a proxy URL")
        if (
            self.provider
            in {CredentialProvider.OPENROUTER, *gateway_only_credential_providers()}
            and self.kind is not CredentialKind.API_KEY
        ):
            raise ValueError(f"{self.provider.value} supports API-key credentials only")
        return self


class CredentialOptionRead(BaseModel):
    """One credential path the deployment offers in Settings."""

    provider: CredentialProvider
    label: str
    kinds: list[CredentialKind]
    delivery: str
    #: Host variables a task may read this credential as (`TASK_SECRETS`).
    task_secret_env: list[str] = Field(default_factory=list)


class UserCredentialRead(ORMModel):
    """A credential, as the API is willing to describe it.

    Metadata only, by construction. `hint` is the few characters safe to show
    (`sk-ant-...4f2a`, or `auth.json` for a blob with no useful prefix) and
    `fingerprint` is a salted digest -- enough to tell two keys apart, not
    enough to use one. There is deliberately no field carrying the secret and
    no endpoint that would populate one.
    """

    credential_id: UUID
    provider: CredentialProvider
    kind: CredentialKind
    proxy_url: str | None = None
    tailnet_id: UUID | None = None
    label: str
    #: Salted digest. Identity, not material.
    fingerprint: str
    #: `sk-ant-...4f2a`. Recognisable, unusable.
    hint: str
    #: Which tier a run under this credential records (D14). Derived from
    #: `kind` so the UI can say "self-testing only" without restating the rule.
    credential_source: CredentialSource
    #: Whether this credential works right now: valid, expiring_soon, expired,
    #: revoked, unsupported, or unknown. **Derived on every read, never
    #: stored** -- a token expires by the clock and an unsupported pair becomes
    #: supported when somebody verifies that provider's terms, so a stored flag
    #: would be stale in both directions. This is the field that makes the
    #: settings page an instrument rather than decoration.
    health: CredentialHealth
    #: False when a run would be refused. `expiring_soon` and `unknown` are
    #: still true: warning about a token that still works must not read as an
    #: outage. The UI renders the reason rather than hiding the row -- "why can
    #: I not run Codex?" has to be answerable.
    usable: bool
    unusable_reason: str | None
    #: The owner's one default for this provider, whatever its kind.
    is_default: bool
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    #: The launcher's pre-filled cap for a subscription judge (442), from the
    #: same (provider, kind) registry row as the roster's credential choices.
    default_max_concurrency: int | None = None
    #: Variables that reach this saved key through the gateway with an SE key, the
    #: key shown as a placeholder; None when the gateway cannot serve this row.
    gateway_env: dict[str, str] | None = None
    #: True when a CLI lists models with this sign-in's provider and kind, so
    #: Settings offers Refresh models on it.
    lists_models: bool = False
    #: The admin key this API key reads its spend through, when one is assigned.
    admin_credential_id: UUID | None = None
    #: An admin key's entered balance (USD) and the day it was read, when set.
    stated_balance: Decimal | None = None
    stated_balance_on: date | None = None


class UsageWindowRead(BaseModel):
    """One plan window. `used_percent` is consumed; `remaining_percent` is left."""

    label: str
    used_percent: float
    remaining_percent: float
    resets_at: datetime | None = None


class UsageBalanceRead(BaseModel):
    """Money still available on the credential, as a decimal string."""

    amount: str
    currency: str
    label: str


class CredentialUsageRead(BaseModel):
    """One credential's allowance. No field is a secret, token, or auth file."""

    credential_id: UUID
    status: UsageStatus
    detail: str
    windows: list[UsageWindowRead] = Field(default_factory=list)
    balance: UsageBalanceRead | None = None
    spent: UsageBalanceRead | None = None
    checked_at: datetime


class UserCredentialUpdate(BaseModel):
    """Rename a stored credential, replace its secret, or both; a field left
    out is kept. Provider and kind are fixed: a different pair is a new credential."""

    model_config = ConfigDict(extra="forbid")

    # Absent means keep; an explicit null is refused, so the contract omits it.
    label: (
        Annotated[
            str, Field(min_length=1, max_length=120, pattern=SAVED_KEY_NAME_PATTERN)
        ]
        | SkipJsonSchema[None]
    ) = None
    secret: CredentialSecret | SkipJsonSchema[None] = None
    proxy_url: str | None = None
    tailnet_id: UUID | None = None
    #: An admin key to read this API key's spend through; null removes it.
    admin_credential_id: UUID | None = None
    #: An admin key's entered balance and its day, sent together; both null clear it.
    stated_balance: Annotated[Decimal, Field(ge=0, lt=MAX_STATED_BALANCE)] | None = None
    stated_balance_on: date | None = None

    @model_validator(mode="after")
    def some_field_was_set(self) -> UserCredentialUpdate:
        """Require a replacement key when changing where it is sent."""
        if {"proxy_url", "tailnet_id"} & self.model_fields_set:
            if not self.proxy_url or not self.secret:
                raise ValueError("Supply the proxy URL and key together")
            self.proxy_url = proxy_origin(self.proxy_url)
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        balance = {"stated_balance", "stated_balance_on"} & self.model_fields_set
        if balance and (
            len(balance) == 1
            or (self.stated_balance is None) != (self.stated_balance_on is None)
        ):
            raise ValueError("send a balance with its day, or both as null to clear")
        if "label" in self.model_fields_set and self.label is None:
            raise ValueError("label cannot be cleared")
        if "secret" in self.model_fields_set and self.secret is None:
            raise ValueError("secret cannot be cleared")
        return self


# --------------------------------------------------------------------------
# native Harbor agent roster
# --------------------------------------------------------------------------


class AgentModelPriceRead(BaseModel):
    input_usd_per_token: Decimal
    output_usd_per_token: Decimal
    request_usd: Decimal | None = None
    image_usd: Decimal | None = None
    web_search_usd: Decimal | None = None
    internal_reasoning_usd: Decimal | None = None
    input_cache_read_usd_per_token: Decimal | None = None
    input_cache_write_usd_per_token: Decimal | None = None
    currency: Literal["USD"] = "USD"
    token_unit: Literal["token"] = "token"
    request_unit: Literal["request"] = "request"
    image_unit: Literal["image"] = "image"
    observed_at: datetime


class AgentCatalogModelRead(BaseModel):
    """One model entry in an agent or credential model catalog."""

    #: Price and context length are null for subscription-CLI catalogs, which
    #: bill by subscription rather than by token (ticket 138.A).
    provider_model_id: str
    harbor_model_name: str
    display_name: str
    context_length: int | None = None
    context_windows: list[int] = Field(default_factory=list)
    input_modalities: list[str] = Field(default_factory=list)
    output_modalities: list[str] = Field(default_factory=list)
    supported_parameters: list[str] = Field(default_factory=list)
    price: AgentModelPriceRead | None = None
    efforts: list[str] = Field(default_factory=list)
    default_effort: str | None = None
    is_free: bool
    available: bool
    availability_reason: CatalogUnavailableReason | None = None
    #: Catalog provider for gateway options, including self_hosted for an endpoint.
    provider: str | None = None


class CatalogRefreshRead(BaseModel):
    """Acknowledges an operator "refresh now" request (191); `cleared` names each
    provider whose list was stored or cleared."""

    cleared: list[str]


class AgentModelCatalogRead(BaseModel):
    """Static legacy choices or a bounded caller-private live snapshot."""

    state: ModelCatalogState
    choices: list[str]
    freshness: CatalogFreshness | None = None
    reason: CatalogUnavailableReason | None = None
    models: list[AgentCatalogModelRead] = Field(default_factory=list)
    #: When set, ``models`` is empty here and the full list is the page's
    #: ``shared_models[models_ref]``: one copy per distinct list, not per agent.
    models_ref: str | None = None
    observed_at: datetime | None = None
    fresh_until: datetime | None = None
    stale_until: datetime | None = None
    provider_total: int = 0
    truncated: bool = False
    #: A sign-in's list the main VM stored; Settings' refresh re-lists it.
    user_listed: bool = False
    #: The CLI release that stored list was taken at, which may predate the pick.
    listed_release: str | None = None
    # Review finding shown invalid: dropping `prefix` breaks no client. Only the web
    # read it, and it changes in the same deploy. An older bundle typed it optional and
    # hides the free-text card when it is absent, so Muse's listed models still render.


class OpenRouterModelSearchRead(BaseModel):
    """A searched page over the full OpenRouter snapshot (ticket 169).
    `total` is post-filter; `provider_total` is the whole catalog."""

    items: list[AgentCatalogModelRead]
    total: int
    limit: int
    offset: int
    provider_total: int
    freshness: CatalogFreshness | None = None
    reason: CatalogUnavailableReason | None = None
    observed_at: datetime | None = None
    fresh_until: datetime | None = None
    stale_until: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total


class CredentialModelsRead(BaseModel):
    """One credential's own priced account catalog (ticket 424), fetched
    once per credential rather than embedded per agent in the roster."""

    items: list[AgentCatalogModelRead]
    total: int
    live_account_catalog: bool = False
    freshness: CatalogFreshness | None = None
    reason: CatalogUnavailableReason | None = None
    observed_at: datetime | None = None
    fresh_until: datetime | None = None
    stale_until: datetime | None = None


class CliListingRead(BaseModel):
    """One CLI version a sign-in's list is being refreshed at."""

    harness: str
    version: str


class CredentialModelsRefreshRead(BaseModel):
    """The listings a refresh queued for one sign-in on the main VM."""

    requested: list[CliListingRead]


class HarnessRoutingRead(BaseModel):
    """Retained pinned-Harbor route facts, never frontend inference."""

    classification: HarnessRoutingClass
    routing_mechanism: HarnessRoutingMechanism
    accepted_providers: list[str]
    model_name_separator: str | None
    credential_channel: KeyResolution
    source_sha256: str | None
    gateway_blocker: str | None
    gateway_smoke_proven: bool
    gateway_smoke_model: str | None
    #: A retained real run through the gateway against a self-hosted alias.
    self_hosted_smoke_proven: bool = False
    self_hosted_smoke_model: str | None = None
    evidence_freshness: Literal["fresh", "stale", "unavailable"]
    evidence_error: str | None


class AgentCredentialChoiceRead(BaseModel):
    """One runnable vault credential that can run this agent natively, with the
    model catalog that credential path derives (SPEC §8.4a: choice, never a guess)."""

    credential_id: UUID
    #: The row's own provider, which may differ from the agent's primary route.
    provider: CredentialProvider
    kind: CredentialKind
    source: CredentialSource
    label: str
    preferred: bool
    model_catalog: AgentModelCatalogRead
    #: The launcher's pre-filled "max concurrent trials" suggestion (429),
    #: from the (provider, kind) registry row; set only when `source` is
    #: `byo_oauth` (a subscription's own rate limiter caps concurrency).
    default_max_concurrency: int | None = None


class LaunchOptionRead(BaseModel):
    """One user-facing agent tunable, as the pinned Harbor agent declares it."""

    name: str
    kind: Literal["str", "int", "bool", "enum"]
    choices: list[str] = Field(default_factory=list)
    default: LaunchOptionValue | None = None
    source: Literal["cli_flag", "env_var", "agent_option"]
    #: Set when the choices come from the picked catalog model.
    catalog_field: str | None = None
    #: A tiered model runs only with a value; the catalog names no default for it.
    required: bool = False
    gateway_providers: list[str] = Field(default_factory=list)


class HarnessVersionsRead(BaseModel):
    """The releases a harness card may pick, newest first; `newest_version` is the
    one a launch with no pick freezes."""

    versions: list[str] = Field(default_factory=list)
    newest_version: str | None = None
    synced_at: datetime | None = None


class AgentRosterRead(BaseModel):
    """One native agent resolved against the caller's credential metadata."""

    name: str
    state: AgentAvailability
    credential_provider: CredentialProvider | None
    credential_kinds: list[CredentialKind]
    satisfying_credential_id: UUID | None
    satisfying_credential_source: CredentialSource | None
    reason: str | None
    model_catalog: AgentModelCatalogRead
    #: Every runnable credential for this agent; `satisfying_credential_id` is the
    #: preferred one or None, and `credential_choice_required` = the caller picks.
    credential_choices: list[AgentCredentialChoiceRead] = Field(default_factory=list)
    credential_choice_required: bool = False
    #: Other providers' CLI proxies a launch takes when one is named. The shared picker
    #: leaves them out; a team seat offers them.
    named_proxies: list[AgentCredentialChoiceRead] = Field(default_factory=list)
    #: The pinned agent's user-facing tunables (launch-options layer 2).
    launch_options: list[LaunchOptionRead] = Field(default_factory=list)
    #: Alias flag for `model_effort`: a `launch_options` row is bound to `efforts`.
    accepts_model_effort: bool = False
    #: The agent's registry row names a compaction setting, so a run on a model
    #: with a context window may ask for it (`compaction` on the launch request).
    compaction: bool = False
    #: The context lengths that setting lands on 90% for; outside them a launch
    #: sends the agent nothing, so the form offers no switch there.
    compaction_least_context: int = 0
    compaction_most_context: int | None = None
    routing: HarnessRoutingRead
    #: Live OpenRouter models available through a proven platform transport.
    gateway_models: AgentModelCatalogRead | None = None
    #: The caller's connected self-hosted models this harness can run through
    #: the platform gateway; None when unproven or none are connected.
    self_hosted_models: AgentModelCatalogRead | None = None
    model_routes: list[AgentModelRouteRead] = Field(default_factory=list)
    #: None while the feature is off or the harness's installer ignores a version.
    harness_versions: HarnessVersionsRead | None = None


class AgentModelRouteRead(BaseModel):
    """One agent model route, on the owner's keys or one of the caller's own."""

    # Kept for clients that still read it: both producers set it beside
    # `credential_id`, and nothing here decides on it.
    funding_route: Literal["platform", "byo_api_key"]
    provider: CredentialProvider | None = None
    credential_id: UUID | None = None
    credential_label: str | None = None
    gateway: Literal["litellm"]
    catalog: AgentModelCatalogRead


class AgentRosterPage(Page[AgentRosterRead]):
    """A roster page whose repeated model lists are sent once (PR 236)."""

    shared_models: dict[str, list[AgentCatalogModelRead]] = Field(default_factory=dict)
    #: Set on a `defer_models` read: every model list is empty until its agent is read.
    models_deferred: bool = False


# --------------------------------------------------------------------------
# health
# --------------------------------------------------------------------------


class HealthRead(BaseModel):
    status: str
    version: str
    #: NULL when the check was not attempted. `/health` stays cheap enough for
    #: a load balancer; `/health/ready` is the one that touches Postgres.
    database: str | None = None
    object_storage: str | None = None


class DeploymentCapabilityRead(BaseModel):
    """One capability of this deployment: on, off, or off by design, and why."""

    name: str
    enables: str
    state: Literal["on", "off", "off_by_design"]
    reason: str | None = None


class CapabilityReportRead(BaseModel):
    """What this deployment cannot do and why; admin-only, never on `/health/ready`."""

    environment: str
    deployment: str
    capabilities: list[DeploymentCapabilityRead]


# --------------------------------------------------------------------------
# runs (ticket 139-A) -- the job-shaped view of what has been executed
# --------------------------------------------------------------------------


class EvaluationJudgeConfigurationRead(BaseModel):
    """Public selectors that determine how the result was judged."""

    model_config = ConfigDict(extra="forbid")

    backend: str
    model: str
    effort: str
    model_quantization: str | None = None
    credential_source: CredentialSource | None = None
    credential_provider: CredentialProvider | None = Field(default=None, exclude=True)
    team_public: bool | None = Field(default=None, exclude=True)


class EvaluationConfigurationRead(BaseModel):
    """One strict compatibility class for evaluated benchmark trials."""

    model_config = ConfigDict(extra="forbid")

    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    model_provider: str
    model_name: str
    model_quantization: str | None = None
    #: A self-hosted model's frozen sampling and context window, by name.
    model_parameters: dict[str, float | int] | None = None
    #: A Studio model's KV cache type and extra arguments, when its load set either.
    model_load_settings: dict[str, str | list[str]] | None = None
    harness: str
    harness_version: str
    reasoning_effort: str
    agent_options: dict[str, Any] = Field(default_factory=dict)
    credential_source: CredentialSource
    environment: dict[str, Any] = Field(default_factory=dict, exclude=True)
    judge: EvaluationJudgeConfigurationRead


class DatasetLeaderboardJudgeConfigurationRead(BaseModel):
    """Public judge identity for one comparable leaderboard configuration."""

    model_config = ConfigDict(extra="forbid")

    backend: str
    model: str
    effort: str
    model_quantization: str | None = None


def _omit_empty(value: Any) -> bool:
    """Whether a JSON dump leaves an empty optional field out."""
    return not value


WorkflowMode = Literal["single", "team", "multi_step", "mixed"]


class LeaderboardWorkflowsRead(BaseModel):
    """The workflow capabilities one leaderboard page exposes to this viewer."""

    model_config = ConfigDict(extra="forbid")

    modes: list[WorkflowMode] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    label_keys: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)


class LeaderboardTeamSeatRead(BaseModel):
    """One public-safe seat of a team lineup."""

    model_config = ConfigDict(extra="forbid")

    name: str
    role: str | None = Field(default=None, exclude_if=lambda value: value is None)
    labels: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    cli: str | None = Field(default=None, exclude_if=lambda value: value is None)
    model: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reasoning: str | None = Field(default=None, exclude_if=lambda value: value is None)
    effective_reasoning: str | None = Field(default=None, exclude_if=_omit_empty)
    harness_version: str | None = Field(default=None, exclude_if=_omit_empty)
    drifted: bool = Field(default=False, exclude_if=_omit_empty)


class LeaderboardTeamRead(BaseModel):
    """A deterministic human label and sanitized roster for one team lineup."""

    model_config = ConfigDict(extra="forbid")

    label: str = ""
    launcher: Literal["team", "package"] | None = Field(
        default=None, exclude_if=_omit_empty
    )
    seats: list[LeaderboardTeamSeatRead] = Field(default_factory=list)


CompetitorKind = Literal["single", "team", "unresolved"]


class LeaderboardCompetitorMeta(BaseModel):
    """Public competitor kind, team roster and step scores a leaderboard row carries."""

    competitor_kind: CompetitorKind | None = Field(default=None, exclude_if=_omit_empty)
    team: LeaderboardTeamRead | None = Field(default=None, exclude_if=_omit_empty)
    step_scores: dict[str, float | None] | None = Field(
        default=None, exclude_if=_omit_empty
    )


class DatasetLeaderboardConfigurationRead(BaseModel):
    """Public compatibility identity with a digest over only these public fields."""

    model_config = ConfigDict(extra="forbid")

    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    model_provider: str
    model_name: str
    model_quantization: str | None = None
    #: A self-hosted model's frozen sampling and context window, by name.
    model_parameters: dict[str, float | int] | None = None
    #: A Studio model's KV cache type and extra arguments, when its load set either.
    model_load_settings: dict[str, str | list[str]] | None = None
    harness: str
    harness_version: str
    reasoning_effort: str
    #: What a page shows for `reasoning_effort`: the level its run group ran at when the
    #: request left it to the CLI. Empty in a page stored before this field existed.
    effective_reasoning_effort: str = ""
    agent_options: dict[str, Any] = Field(default_factory=dict)
    #: Each judge that graded the round's tasks, most tasks first; not identity.
    judges: list[DatasetLeaderboardRoundJudgeRead]

    @model_validator(mode="after")
    def _label_a_page_stored_before_the_field(self) -> Self:
        """An older stored page shows the shared default, never the raw sentinel."""
        if not self.effective_reasoning_effort:
            self.effective_reasoning_effort = effective_effort(self.reasoning_effort)
        return self


class DatasetLeaderboardRoundJudgeRead(DatasetLeaderboardJudgeConfigurationRead):
    """One judge of a round and how many of its tasks it graded."""

    trial_count: int = Field(ge=1)


class DatasetLeaderboardProgressJudgeConfigurationRead(
    DatasetLeaderboardRoundJudgeRead
):
    """Judge identity a contributor needs to add runs to this round."""

    credential_source: CredentialSource | None = None
    credential_provider: CredentialProvider | None = None


class DatasetLeaderboardProgressConfigurationRead(DatasetLeaderboardConfigurationRead):
    """Full reproducible identity a contributor needs to add runs to this round."""

    #: The digest its trials are stored under, kept on the server when `digest` is
    #: taken over the published fields instead.
    _stored_digest: str | None = PrivateAttr(default=None)

    @property
    def stored_digest(self) -> str:
        """The digest the round's trials carry, whichever one `digest` publishes."""
        return self._stored_digest or self.digest

    # Review finding (route categories shown to visitors) answered by the principal,
    # 2026-09-30: route categories are not secret on an open platform, so every
    # viewer gets them; a credential id or secret is never part of this identity.
    #: Null when the round's trials ran on more than one route.
    credential_source: CredentialSource | None = None
    judges: list[DatasetLeaderboardProgressJudgeConfigurationRead]  # type: ignore[assignment]


class DatasetLeaderboardContributorRead(BaseModel):
    """One person's share of a communal round, named by `contributor_label`."""

    name: str
    task_count: int = Field(ge=1)


class DatasetLeaderboardRow(LeaderboardCompetitorMeta):
    """One complete community-assembled benchmark round."""

    rank: int | None = Field(default=None, exclude_if=_omit_empty)

    configuration: DatasetLeaderboardConfigurationRead
    contributors: list[DatasetLeaderboardContributorRead]
    round_number: int = Field(ge=1)
    score: float
    completed_at: datetime
    task_count: int = Field(ge=1)
    retained_metrics: RetainedMetricsRead | None = None
    cost_usd: float | None = None
    cost_covered_tasks: int = Field(ge=0)
    runtime_seconds: float | None = None
    runtime_covered_tasks: int = Field(ge=0)
    attempt_count: int = Field(ge=1)
    imported_task_count: int = Field(ge=0)
    older_version_task_count: int = Field(
        ge=0,
        description="Tasks this round counts from a version older than the dataset's.",
    )
    round_id: UUID | None = Field(
        default=None,
        description="The round's stored id; null until the round registry records it.",
    )
    latest_analysis_id: UUID | None = Field(
        default=None,
        description="The round's newest published analysis, if it has one.",
    )


class CustomBenchmarkRoundRead(BaseModel):
    """One private round: a run group's attempt at one target configuration."""

    group_id: UUID
    group_submitted_at: datetime
    configuration: DatasetLeaderboardConfigurationRead
    round_number: int = Field(ge=1)
    score: float = Field(description="Mean reward over the tasks scored so far.")
    best_grade: float
    task_count: int = Field(ge=1, description="Tasks the run group selected.")
    covered_tasks: int = Field(ge=0)
    complete: bool = Field(description="False while the round is in progress.")
    completed_at: datetime
    full_marks_tasks: int = Field(
        ge=0, description="Tasks solved: reward 1.0, or the dataset's pass measure."
    )
    retained_metrics: RetainedMetricsRead | None = None
    cost_usd: float | None = None
    cost_covered_tasks: int = Field(ge=0)
    cost_per_full_marks_task: float | None = None
    reward_per_dollar: float | None = None
    input_tokens: int | None = Field(default=None, description="Includes cache.")
    cache_tokens: int | None = None
    output_tokens: int | None = None
    token_covered_tasks: int = Field(ge=0)
    cache_ratio: float | None = None
    runtime_seconds: float | None = None
    runtime_covered_tasks: int = Field(ge=0)
    attempt_count: int = Field(ge=1)
    retry_rate: float
    timeout_trials: int = Field(ge=0)
    timeout_rate: float
    error_trials: int = Field(
        ge=0, description="Per target configuration in the group."
    )
    error_rate: float


class CustomBenchmarkUnattributedFailuresRead(BaseModel):
    """Failed trials of a group that never resolved a configuration."""

    group_id: UUID
    failed_trials: int = Field(ge=1)


class CustomBenchmarkRoundsPage(Page[CustomBenchmarkRoundRead]):
    """A page of a custom benchmark's rounds, with its failures no round claims."""

    benchmark_id: UUID
    unattributed_failures: list[CustomBenchmarkUnattributedFailuresRead] = Field(
        default_factory=list
    )
    scores_updating: bool = Field(
        default=False, description="A round task's scores are still being stored."
    )
    scores_stale: bool = Field(
        default=False, description="A round task's last score update failed."
    )


HarnessModels = dict[str, dict[str, list[tuple[str, str]]]]


class LeaderboardComparisonGroup(BaseModel):
    """A saved, bounded comparison over task families and allowed run settings."""

    group_id: UUID
    name: str = Field(min_length=1, max_length=200)
    legacy: bool = False
    unavailable: bool = False
    task_ids: list[UUID] = Field(default_factory=list)
    run_group_ids: list[UUID] | None = None
    task_version_from: int = Field(default=1, ge=1)
    task_version_to: int = Field(default=1, ge=1)
    harness_versions: dict[str, list[str]] = Field(default_factory=dict)
    # Harness, then version, then [model_provider, model_name] pairs; a version with no
    # list counts every model. An empty map stays out of dumps, so stored digests match.
    harness_models: HarnessModels = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    task_versions: Literal["combine", "separate"] = "combine"
    harnesses: Literal["combine", "separate"] = "combine"
    harness_version_mode: Literal["combine", "separate"] = "combine"

    @field_validator("harnesses", "harness_version_mode")
    @classmethod
    def combine_harness_choices(cls, value: str) -> Literal["combine"]:
        """Accept old split settings while pooling all allowed harness choices."""
        return "combine"


class LeaderboardGroupsWrite(BaseModel):
    """Replace saved groups using the settings token read by this editor."""

    version: str
    groups: list[LeaderboardComparisonGroup] = Field(min_length=1)


class AnalyzeBoardQuery(BaseModel):
    """The stored board an Analyze read names: a leaderboard group's partition (its
    default when none is named), or a saved model setup's board over its groups."""

    group_id: UUID | None = None
    partition_id: str | None = None
    settings_id: UUID | None = None

    @model_validator(mode="after")
    def _one_source(self) -> AnalyzeBoardQuery:
        """Name exactly one board: a group, or a model setup."""
        # Review finding (PR 1383, `partition_id` beside `settings_id`) would add a
        # refusal nobody asked for: no client sends both, and a setup's board has no
        # partitions, so the extra value changes nothing about the board read.
        if (self.group_id is None) == (self.settings_id is None):
            raise ValueError("name exactly one of group_id and settings_id")
        return self


class AnalyzeBoardStatusQuery(AnalyzeBoardQuery):
    """A status read can opt in to setup refusals or pending authorized answers."""

    include_refusal: bool = False
    include_pending: bool = False


class CustomAnalyzeBoardStatusQuery(AnalyzeBoardStatusQuery):
    """Backwards-compatible alias for custom benchmark Analyze status queries."""


class AnalyzeBoardRead(BaseModel):
    """A group's or model setup's stored Analyze board and a group's judge pairing; its
    documents are keyed by the metric registry, so they stay open mappings."""

    #: The ids the board's and the judge pairing's parts carry, which Zero serves.
    board_id: UUID
    judge_board_id: UUID | None
    computed_at: datetime
    scores_updating: bool
    scores_stale: bool
    board: dict[str, Any]
    judge: dict[str, Any] | None


class AnalyzeBoardStatus(BaseModel):
    """A stored board's ids, score flags and per-viewer stats (regrades, judging and
    invented-claim assessments) without its document."""

    board_id: UUID
    judge_board_id: UUID | None
    computed_at: datetime
    scores_updating: bool
    scores_stale: bool
    regrades: dict[str, int]
    #: Every grade of the board's runs this viewer may read, by judge (analyze_judging).
    judging: dict[str, Any] | None = None
    #: Model-judged invented-claim counts over reports this viewer may read.
    invented_claims: dict[str, Any] | None = None
    #: The board is held for a run still going: its statistics are built at the run's
    #: end, and the leaderboard page moves meanwhile.
    run_in_progress: bool = False
    #: Whether Zero serves this board and its pairing to this viewer.
    replicated: bool
    #: A group saved or published whose first board is not built yet.
    building: bool = False
    #: Digest of the stored parts Zero delivers (`v1:` first-view, `w1:` whole);
    #: absent while building.
    parts_digest: str | None = None


class AnalyzeSetupRefusalRead(BaseModel):
    """A visible setup's covered trials or runs cannot all be read."""

    kind: Literal["refused"]
    detail: str


class AnalyzeBoardPendingRead(BaseModel):
    """A public selection's shared answer is owed: an ask or a waiting outcome."""

    kind: Literal["pending"]


class AnalyzeNewTrials(BaseModel):
    """A board's trials no report this viewer reads has read, and which a launch of
    theirs may name; a public board's other runs stay unnamed."""

    trial_ids: list[UUID]
    launch_job_ids: list[UUID]
    launch_trial_ids: list[UUID]


class LeaderboardGroupPartition(BaseModel):
    """An independent comparison partition and its eligible task coverage."""

    partition_id: str
    label: str
    run_group_ids: list[UUID]
    covered_tasks: int
    task_count: int
    eligible_trials: int


class LeaderboardGroupTaskChoice(BaseModel):
    """One visible task family and its available numeric versions."""

    task_id: UUID
    task_name: str
    org: str
    versions: list[int]


class LeaderboardGroupRunChoice(BaseModel):
    """One visible benchmark run retained for API compatibility."""

    group_id: UUID
    created_at: datetime
    eligible_trials: int


class LeaderboardGroupsSummary(BaseModel):
    """Visible saved comparison metadata without editor choices."""

    archived: bool
    groups: list[LeaderboardComparisonGroup]
    opens_group_id: UUID | None = Field(
        default=None,
        description="The first group with a ranked row this viewer may read, which "
        "Analyze opens when none is chosen; null when none has one or none was sought.",
    )
    workflows: LeaderboardWorkflowsRead | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class LeaderboardGroupsRead(LeaderboardGroupsSummary):
    """Saved groups and bounded visible configuration choices."""

    version: str
    tasks: list[LeaderboardGroupTaskChoice]
    run_groups: list[LeaderboardGroupRunChoice]
    task_versions: list[int]
    harness_versions: dict[str, list[str]]
    harness_models: HarnessModels = Field(default_factory=dict)


class DatasetLeaderboardGroup(LeaderboardComparisonGroup):
    """A dataset group as its viewer reads it: whose it is, whether this viewer may edit
    it, and the token an update sends back."""

    kind: Literal["public", "custom"]
    version: str
    editable: bool


class DatasetLeaderboardGroupsRead(LeaderboardGroupsRead):
    """A dataset's public groups, then the viewer's custom ones, with the editor's
    choices; a dataset has no runs to pick and is never archived."""

    groups: list[DatasetLeaderboardGroup]  # type: ignore[assignment]


class DatasetLeaderboardGroupWrite(BaseModel):
    """One group to create, update or preview: `kind` is read on create and preview
    only, and an update sends the `version` its editor read."""

    kind: Literal["public", "custom"] = "custom"
    version: str | None = None
    group: LeaderboardComparisonGroup


class BenchmarkLeaderboardSettingsWrite(BaseModel):
    """A concurrency token, task source, subset and version matching mode."""

    version: str
    # Review finding (STA-349, bound task_ids or pre-parse body) shown invalid:
    # STA-349 removes this undated cap under Code rule 12. No dated incident is
    # recorded; a pre-parse budget or list bound is a new cap.
    task_ids: list[UUID] | None
    source_group_id: UUID | None = None
    source_version: str | None = None
    ignore_task_versions: bool = False


class BenchmarkLeaderboardTask(BaseModel):
    """One selectable task version from current membership or a run group."""

    task_id: UUID
    task_digest: str
    task_name: str


class BenchmarkLeaderboardTaskSource(BaseModel):
    """A visible run group and the exact task versions it launched."""

    group_id: UUID
    created_at: datetime
    task_count: int = 0
    version: str | None = None
    tasks: list[BenchmarkLeaderboardTask]


class BenchmarkLeaderboardSettings(BaseModel):
    """Saved selection and bounded task sources with a concurrency token."""

    version: str
    task_ids: list[UUID] | None
    tasks: list[BenchmarkLeaderboardTask]
    archived: bool
    source_group_id: UUID | None = None
    ignore_task_versions: bool = False
    run_groups: list[BenchmarkLeaderboardTaskSource] = Field(default_factory=list)
    source_unavailable: bool = False


class BenchmarkLeaderboardEvidence(BaseModel):
    """One original fractional grade and its pooled round membership."""

    task_id: UUID
    task_name: str
    trial_id: UUID
    job_id: UUID
    group_id: UUID
    round_number: int
    task_digest: str
    configuration_id: str | None = None
    task_version: int | None = None
    #: The selected task this attempt counts for, one per family when versions are
    #: combined; `covered_tasks` counts these. None on a page stored before it.
    task_key: str | None = None
    score: float
    included: bool
    completion_seconds: float | None = None


class BenchmarkLeaderboardRevision(BaseModel):
    """An immutable exact task set available for comparison."""

    digest: str
    task_count: int
    current: bool


class LeaderboardRoundUsage(BaseModel):
    """Sample usage divided by complete rounds, so multi-round rows compare evenly; with
    none complete, the sum of each covered task's mean."""

    input_tokens: float | None = None
    output_tokens: float | None = None
    cached_input_tokens: float | None = None
    total_tokens: float | None = None
    cost_usd: float | None = None
    completion_seconds: float | None = None


class BenchmarkLeaderboardUsage(BaseModel):
    """Known agent usage over the scored attempts; their earlier retried attempts are
    left out and counted in `retried_attempts`."""

    scored_attempts: int = Field(default=0, ge=0)
    #: Earlier attempts of the scored runs the totals leave out; also the stamp that
    #: marks a page stored before that (`PAGE_ROW_FIELDS`).
    retried_attempts: int = Field(default=0, ge=0)
    rounds: int = Field(default=0, ge=0)
    per_round: LeaderboardRoundUsage | None = None
    retained_metrics: RetainedMetricsRead | None = None
    input_tokens: int | None = None
    input_covered_attempts: int = 0
    output_tokens: int | None = None
    output_covered_attempts: int = 0
    cached_input_tokens: int | None = None
    cached_input_covered_attempts: int = 0
    total_tokens: int | None = None
    total_tokens_covered_attempts: int = 0
    cost_usd: float | None = None
    cost_covered_attempts: int = 0
    cost_complete_attempts: int = 0
    cost_is_estimated: bool = False
    average_agent_seconds: float | None = None
    agent_duration_covered_attempts: int = 0
    total_completion_seconds: float | None = None
    average_completion_seconds: float | None = None
    completion_duration_covered_attempts: int = 0


class BenchmarkLeaderboardRow(LeaderboardCompetitorMeta):
    """One distinct configuration's balanced complete rounds and supporting grades."""

    configuration_id: str
    configuration: DatasetLeaderboardConfigurationRead
    rank: int | None = None
    mean_score: float | None
    completed_rounds: int
    task_count: int
    covered_tasks: int
    next_round_covered_tasks: int
    pass_at_k: dict[str, float]
    # Review (derive `unfinished` from the counts, PR 1404): stands. It is set once from
    # `rounds` beside `completed_rounds`, and a stored page without it predates this
    # build's pass@k and so-far figures, so `mark_pages_missing_row_fields` rebuilds it.
    unfinished: bool = Field(
        default=False,
        description=(
            "No complete round yet: its mean and usage, and pass@1 where the page "
            "carries one, are so far."
        ),
    )
    evidence: list[BenchmarkLeaderboardEvidence]
    original_configurations: list[dict[str, Any]] = Field(default_factory=list)
    usage: BenchmarkLeaderboardUsage = Field(default_factory=BenchmarkLeaderboardUsage)
    #: Build-only display effort across included digests; never serialized or stored.
    _included_effort_label: str | None = PrivateAttr(default=None)

    def with_included_effort(self, label: str | None) -> Self:
        """Record the build-only display effort across included digests."""
        self._included_effort_label = label
        return self

    @property
    def included_effort_label(self) -> str | None:
        """Build-only display effort across included digests, or None if unset."""
        return self._included_effort_label

    @computed_field  # type: ignore[prop-decorator]
    @property
    def evidence_digest(self) -> str:
        """Give live and stored rows the same evidence content token."""
        from ge_api.services.analyze_parts import Part

        return Part("", [item.model_dump(mode="json") for item in self.evidence]).digest


class BenchmarkLeaderboardPage(Page[BenchmarkLeaderboardRow]):
    """Ranked configurations with revision selection and unranked coverage."""

    benchmark_id: UUID
    group_id: UUID | None = None
    partition_id: str | None = None
    partitions: list[LeaderboardGroupPartition] = Field(default_factory=list)
    exclusions: dict[str, int] = Field(default_factory=dict)
    revision: str
    revisions: list[BenchmarkLeaderboardRevision]
    incomplete: list[BenchmarkLeaderboardRow]
    unresolved_group_ids: list[UUID]
    ignore_task_versions: bool = False
    source_unavailable: bool = False
    scores_updating: bool = Field(
        default=False, description="A member task's scores are still being stored."
    )
    scores_stale: bool = Field(
        default=False, description="A member task's last score update failed."
    )
    computed_at: datetime | None = Field(
        default=None,
        description="When the stored page was calculated; absent for a live read.",
    )
    board_computed_at: datetime | None = Field(
        default=None,
        description=(
            "When the stored Analyze board beside these rows was calculated, a live "
            "read's included; absent when none is stored or the read does not say."
        ),
    )
    building: bool = Field(
        default=False,
        description=(
            "No stored page yet and its build is asked for; the page arrives over "
            "Zero or on the `leaderboard:` live subject."
        ),
    )
    workflows: LeaderboardWorkflowsRead | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Never in a response, as it names members a reader may not see;
    # `_keep_page` stores it with the page.
    task_keys: list[str] = Field(
        default_factory=list,
        exclude=True,
        description="The task keys the rows were scored over, for round completion.",
    )
    #: Every row a build scored, for round completion; empty on a page read from store
    #: until round completion fills them from `items` and `incomplete` (Review 1444).
    _scored_rows: list[BenchmarkLeaderboardRow] = PrivateAttr(default_factory=list)
    #: The runs a build's saved group and partition admit, counted or not; None where
    #: nothing leaves a run out, and on a page read from store.
    _admitted_runs: frozenset[str] | None = PrivateAttr(default=None)

    def with_scored(
        self,
        rows: list[BenchmarkLeaderboardRow],
        task_keys: list[str],
        admitted_runs: Iterable[str] | None = None,
    ) -> Self:
        """Keep the rows a build scored, the task keys it scored them over and the runs
        it could count."""
        self._scored_rows, self.task_keys = rows, task_keys
        if admitted_runs is not None:
            self._admitted_runs = frozenset(admitted_runs)
        return self

    @property
    def admitted_runs(self) -> frozenset[str] | None:
        """The runs the build could count, or None for every run in scope."""
        return self._admitted_runs

    @property
    def scored_rows(self) -> list[BenchmarkLeaderboardRow]:
        """Every scored row, ranked or not, before paging."""
        return self._scored_rows


class CompletedRoundMemberRead(BaseModel):
    """One trial counted in a completed round, with the job and run group it ran in."""

    trial_id: UUID
    task_id: UUID
    task_version: int | None = Field(
        default=None, description="The task version this trial ran."
    )
    job_id: UUID
    run_group_id: UUID | None = None


class CompletedRoundRead(BaseModel):
    """A completed round by its stored id: its position, revision and member trials."""

    round_id: UUID
    dataset_id: UUID
    config_digest: str
    round_pool: str
    round_number: int = Field(ge=1)
    revision: int = Field(ge=1)
    membership_digest: str
    completed_at: datetime
    incomplete_since: datetime | None = None
    registered_at: datetime
    members: list[CompletedRoundMemberRead]


class DatasetLeaderboardMissingTaskRead(BaseModel):
    """One task absent from the closest comparable round."""

    task_id: UUID
    name: str
    task_version: int = Field(
        ge=1, description="The dataset's version of the task a run must cover."
    )


class DatasetLeaderboardProgressRead(LeaderboardCompetitorMeta):
    """The comparable incomplete round nearest to full dataset coverage."""

    configuration: DatasetLeaderboardProgressConfigurationRead
    contributors: list[DatasetLeaderboardContributorRead]
    round_number: int = Field(ge=1)
    round_key: DatasetRoundKey | None = None
    covered_task_count: int = Field(ge=1)
    older_version_task_count: int = Field(
        ge=0,
        description="Covered tasks counted from a version older than the dataset's.",
    )
    task_count: int = Field(ge=1)
    latest_completed_at: datetime
    score_so_far: float | None = Field(
        default=None, description="Mean reward over the tasks covered so far."
    )
    missing_task_total: int = Field(ge=1)
    missing_task_limit: int = Field(ge=1)
    missing_task_offset: int = Field(ge=0)
    missing_tasks: list[DatasetLeaderboardMissingTaskRead]


class RoundRegradeRead(BaseModel):
    """A missing task whose agent finished in the round's configuration: post the
    chosen judge to `POST /trials/{trial_id}/retry-grading` to grade it again."""

    task_id: UUID
    trial_id: UUID


class RoundAgentCredentialRead(BaseModel):
    """One of the caller's credentials a completion's agent may run on."""

    credential_id: UUID
    label: str
    provider: CredentialProvider
    kind: CredentialKind


class RoundCompletionRefusalRead(BaseModel):
    """An expected completion refusal, with the same detail as the default 409."""

    kind: Literal["refused"]
    detail: str | dict[str, str | bool]


class RoundCompletionRead(BaseModel):
    """An incomplete round, the run-group requests that re-run its missing tasks
    (post each unchanged), and the tasks that only need grading again."""

    progress: DatasetLeaderboardProgressRead
    requests: list[RunGroupSubmitRequest] = Field(default_factory=list)
    regrades: list[RoundRegradeRead] = Field(default_factory=list)
    harness_versions: list[str] = Field(
        default_factory=list,
        description="CLI versions that fill this round, newest first.",
    )
    harness_version: str | None = Field(
        default=None, description="The CLI version the requests pin."
    )
    campaign_id: UUID | None = Field(
        default=None,
        description="A live campaign holding some of the round's missing tasks, which"
        " these requests leave out.",
    )
    agent_credentials: list[RoundAgentCredentialRead] = Field(
        default_factory=list,
        description="The caller's credentials the agent may run on"
        " (`agent_credential_id`); the requests name the picked one.",
    )

    @model_validator(mode="after")
    def plans_some_work(self) -> RoundCompletionRead:
        """A completion re-runs or regrades at least one task."""
        if not self.requests and not self.regrades:
            raise ValueError("a round completion plans at least one task")
        return self


class DatasetLeaderboardPage(Page[DatasetLeaderboardRow]):
    """A bounded leaderboard read and its server generation time."""

    generated_at: datetime | None = None
    dataset_id: UUID
    task_count: int = Field(ge=0)
    nearest_incomplete_round: DatasetLeaderboardProgressRead | None = None
    incomplete_round_total: int = Field(default=0, ge=0)
    incomplete_round_offset: int = Field(default=0, ge=0)
    scores_updating: bool = Field(
        default=False, description="A dataset task's scores are still being stored."
    )
    scores_stale: bool = Field(
        default=False, description="A dataset task's last score update failed."
    )
    building: bool = Field(
        default=False, description="The dataset's stored board is still building."
    )
    workflows: LeaderboardWorkflowsRead | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SelfHostedReasoningRead(BaseModel):
    """A self-hosted model's reasoning as its server stated it at submission."""

    supports: bool | None = None
    default_effort: str | None = None


class RunContinuationRead(BaseModel):
    """A continue-until-budget run: harnesses given kwargs, and those without."""

    applied: list[str] = Field(default_factory=list)
    unsupported: list[str] = Field(default_factory=list)


class RunTrialSummaryRead(BaseModel):
    """A visible authoritative trial's own retained evidence for inline run history."""

    started_at: datetime | None = None
    finished_at: datetime | None = None
    agent: str
    agent_version: str | None = None
    model: str | None = None
    reasoning_efforts: list[str] = Field(default_factory=list)
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    retained_metrics: RetainedMetricsRead | None = None
    #: An import's own record, as its run row carries it; null for a hosted trial.
    imported: ImportedRunRead | None = None


class RunTrialSummaryBatchRequest(BaseModel):
    """A bounded set of retained trial IDs whose inline details were expanded."""

    model_config = ConfigDict(extra="forbid")
    trial_ids: list[UUID] = Field(min_length=1, max_length=100)


type ImportedRunLabel = Literal["control", "partial", "regrade", "ungraded"]


class ImportedRunRead(BaseModel):
    """What an imported attempt's own record says, beside its run row's facts."""

    #: The import's one trial, named even when a regrade superseded it.
    trial_id: UUID
    #: The imported trial this one regrades.
    source_trial_id: UUID | None = None
    label: ImportedRunLabel | None = None
    #: The task version that ran; null when no version has the `executed` digest.
    version: int | None = None
    executed: str | None = None
    grader: str | None = None
    earned: float | None = None
    available: float | None = None
    models: list[str] = Field(default_factory=list)
    #: Spend the import recorded, for display only: never part of `cost_usd`.
    usage_usd: float | None = None
    unpriced: int | None = None
    #: The key of the totals this attempt compares under; null when not comparable.
    comparison: str | None = None


class ImportedSeatRead(BaseModel):
    """One seat of an imported team, as the import recorded it."""

    role: str | None = None
    cli: str | None = None
    model: str | None = None
    effort: str | None = None
    reasoning_effort: str | None = None
    version: str | None = None


class TrialImportedRead(ImportedRunRead):
    """An import's run facts plus the revision and roster its trial page shows."""

    #: The commit the evidence was imported from; null when unrecorded.
    revision: str | None = None
    seats: dict[str, ImportedSeatRead] = Field(default_factory=dict)


class RunRead(BaseModel):
    """One Harbor run: a `job_submissions` row read with its outcome.

    Distinct from `JobSubmissionRead`, which is the *submitter's* poll view of
    one job and pays a filesystem scan per row to report live stream refs. This
    is the list view, and everything on it comes out of the database.

    **`agents` and `models` are promoted from `harbor_job_config` at read
    time.** They exist nowhere else -- no column carries either -- and the
    round-2 survey found that to be why a runs table could not be built at all.
    The JSONB holds the agent x model matrix Harbor was handed, so both lists
    are projections of one array, deduplicated with the config's order kept.

    **A row is fully public when it is visible at all** (principal ruling):
    `last_error`, `estimated_usd`, and `cost_usd` are on a stranger's row,
    because "show some type of an error log" is the round-2 item this endpoint
    exists to answer and an error only its author can read does not answer it.
    `external_ref` and `env` are withheld from non-owners -- a pid and the
    reviewed per-job selectors describe the operator's machine, not the run --
    and the `harbor_job_config` bundle paths are projected onto no row at all.

    Which rows you get is `services.runs.job_visible_to`; what a row says is
    `services.runs.run_read`. Two decisions, deliberately separate, the same
    split `services.trial_projection` makes for trials.
    """

    job_id: UUID
    #: Always `harbor_run` on this surface. Present so a client reading a row
    #: out of context can tell it apart from the gate and image jobs that share
    #: the `job_submissions` table and are never listed here.
    kind: str
    status: str
    #: What a running job is doing right now (placing, scheduled, running, grading).
    stage: SandboxStage | None = None
    #: Durable proof Harbor finished, separate from `status`: a run stays
    #: `running` while ingestion is retried.
    terminal_status: str | None = None
    cancel_requested_at: datetime | None = None

    task_id: UUID | None = None
    #: The task's own `org` and `name` columns, not Harbor's `org/name` string.
    #: Null when the task row is gone -- `job_submissions.task_id` is
    #: `ON DELETE SET NULL`, and a run outliving its task is still a run.
    task_org: str | None = None
    task_name: str | None = None
    #: Which version of the task ran, so runs listed across versions say so.
    task_version: int | None = None
    task_title: str | None = None
    task_visibility: TaskVisibility | None = None
    #: The canonical dataset this run's task belongs to, when it belongs to
    #: one. A task in two publications reports the lower id here; `?dataset=`
    #: still matches it under either, because the filter asks membership
    #: rather than reading this field.
    dataset_id: UUID | None = None
    dataset_name: str | None = None

    agents: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    #: Public-safe reasoning tiers from retained trials, then submitted config.
    #: Available even when the full comparable identity is unresolved.
    reasoning_efforts: list[str] = Field(default_factory=list)
    #: A self-hosted run's build and stated reasoning, frozen on its gateway route.
    model_quantization: str | None = None
    model_reasoning: SelfHostedReasoningRead | None = None
    #: The self-hosted model's sampling frozen at submission; null is its default.
    model_sampling: dict[str, float | int | str] | None = None
    #: The Studio model's load settings and lanes frozen at submission, by
    #: `LOAD_SETTINGS` name; a setting that is absent was not set.
    model_load_settings: dict[str, str | list[str]] = Field(default_factory=dict)
    model_parallel_slots: int | None = None
    #: Set when the run asked to continue until budget; None is single-turn.
    continuation: RunContinuationRead | None = None
    #: Set when the run injected uploaded skills; None ran the image's own.
    skill_overlay: RunSkillOverlayRead | None = None

    submitted_by: str | None = None
    submitted_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    #: 455: set when an admin purged this run's files; seen only with `include_purged`.
    purged_at: datetime | None = None
    attempts: int = 0
    #: The worker or server error that ended the run. Public on every visible
    #: row, by ruling.
    last_error: str | None = None
    failure_stage: str | None = None
    failure_reason: str | None = None
    failure_retryable: bool | None = None
    #: Trial whose stored attempt text or exception carries `last_error`;
    #: sole trial when a job has one, None when several attempts disagree.
    failure_trial_id: UUID | None = None
    can_retry_agent: bool = False
    retry_of_job_id: UUID | None = None
    retry_of_trial_id: UUID | None = None
    replaced_by_job_id: UUID | None = None
    replaced_by_job_status: str | None = None

    estimated_usd: float | None = None
    #: Harbor's `JobStats.cost_usd`, verbatim. Null until the job is ingested.
    retained_metrics: RetainedMetricsRead | None = None
    cost_usd: float | None = None
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    n_total_trials: int | None = None
    n_completed_trials: int | None = None
    n_errored_trials: int | None = None
    n_running_trials: int | None = None
    n_pending_trials: int | None = None
    n_cancelled_trials: int | None = None

    #: The best grade any of this run's trials scored, read through the task's reward
    #: map row and stored in `job_outcomes`: a display and sort value, not pass@k (D11).
    best_reward: float | None = None
    #: A visible team trial has complete dimension scores and no overall reward.
    has_dimension_scores: bool = False
    #: Whether any trial `best_reward` is drawn from is solved by its pass measure.
    solved: bool | None = None
    #: The launch's declared result role and saved preference counts across this
    #: run's outputs; null when no run group launched the run.
    human_preference: HumanPreferenceRead | None = None
    #: Set when the run was imported rather than run here; only its owner reads one.
    imported: ImportedRunRead | None = None

    #: Ingested trials, in start order. Ids only -- whether one of them opens
    #: is `trial_visible_to`'s decision at `/trials/{id}`, not this row's.
    trial_ids: list[UUID] = Field(default_factory=list)
    trial_rewards: dict[UUID, float | None] = Field(default_factory=dict)
    trial_summaries: dict[UUID, RunTrialSummaryRead] = Field(default_factory=dict)
    trial_summaries_deferred: bool = False
    #: Distinct compatibility classes across authoritative trials; plural
    #: keeps mixed historical jobs honest instead of guessing one identity.
    evaluation_configurations: list[EvaluationConfigurationRead] = Field(
        default_factory=list
    )
    #: Authoritative trials whose configuration identity could not be proven.
    evaluation_configuration_unresolved_count: int = Field(default=0, ge=0)
    #: Those trials counted by the check that stopped each, most trials first.
    evaluation_configuration_unrecorded: list[UnrecordedReasonCountRead] = Field(
        default_factory=list
    )

    #: Withheld from non-owners: a pid locally, a GKE job name in cloud.
    external_ref: str | None = None
    #: Withheld from non-owners; empty rather than absent so the field's shape
    #: does not change between views.
    env: JobEnvSelectors = Field(default_factory=JobEnvSelectors)
    refused_env_names: list[str] = Field(default_factory=list)
    refused_env_count: int = Field(default=0, ge=0)

    #: True when this is the public view of someone else's run. Defaults to
    #: False so only the redacting projection can claim redaction.
    redacted: bool = False


class ActiveRunPage(BaseModel):
    """One page of `GET /runs/active`; `next_cursor` names the last run fetched, so a
    short page can still have a next one, and null means none does."""

    items: list[RunRead]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
    next_cursor: str | None


class TaskRunBatchRequest(BaseModel):
    """A bounded page per task; the task-by-row product caps total hydration."""

    model_config = ConfigDict(extra="forbid")

    task_ids: list[UUID] = Field(min_length=1, max_length=TASK_ID_PAGE_SIZE)
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=2**63 - 1)

    @field_validator("task_ids")
    @classmethod
    def task_ids_are_unique(cls, value: list[UUID]) -> list[UUID]:
        if len(set(value)) != len(value):
            raise ValueError("task_ids must be unique")
        return value

    @model_validator(mode="after")
    def requested_rows_are_bounded(self) -> TaskRunBatchRequest:
        if len(self.task_ids) * self.limit > 2_500:
            raise ValueError("task_ids multiplied by limit must not exceed 2500")
        return self


class RunConfigurationTotalRead(BaseModel):
    """One task version's configuration totalled over the viewer's eligible trials,
    keyed by the public digest or import `comparison` the page's run rows carry."""

    task_id: UUID
    configuration_digest: str
    trial_count: int
    graded_count: int
    success_count: int
    best_reward: float | None
    best_trial_id: UUID | None
    #: Harbor's estimator and k ladder, as the leaderboards use (`binary_pass_at_k`).
    pass_at_k: dict[str, float]


class TaskRunPage(BaseModel):
    """A bounded look-ahead page, not the exact-count ``Page`` contract."""

    task_id: UUID
    items: list[RunRead]
    has_more: bool
    limit: int = Field(ge=1)
    offset: int = Field(default=0, ge=0)
    #: Totals for the configurations of this page's runs, from stored outcomes.
    configurations: list[RunConfigurationTotalRead] = Field(default_factory=list)
    #: Trials shown individually and the per-trial digests for splitting mixed runs.
    individual_trials: list[UUID] = Field(default_factory=list)
    split_configurations: dict[UUID, str | None] = Field(default_factory=dict)
    #: Trials on this page graded more than once, by trial id.
    grade_counts: dict[UUID, int] = Field(default_factory=dict)
    #: The task family has changes the score projector has not stored yet.
    scores_updating: bool = False
    #: The family's last projection failed, so its totals may be out of date.
    scores_stale: bool = False


class TaskRunBatchRead(BaseModel):
    tasks: list[TaskRunPage]


# --------------------------------------------------------------------------
# run purge (455) -- admin deletion of failed/cancelled runs
# --------------------------------------------------------------------------


class RunPurgePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    statuses: list[Literal["failed", "cancelled"]] = Field(min_length=1)
    lanes: list[str] | None = None
    #: Bounded so `_cutoff` cannot leave the range of a date.
    older_than_days: int = Field(default=0, ge=0, le=36500)


class RunPurgeCountRead(BaseModel):
    lane: str
    status: str
    count: int


class RunPurgePreviewRead(BaseModel):
    preview_token: str
    total: int
    #: Every eligible run by lane and status; `job_ids` is what one purge acts on.
    counts: list[RunPurgeCountRead] = Field(default_factory=list)
    job_ids: list[UUID]
    #: True when `total` exceeds `job_ids`'s length: the rest need another preview.
    job_ids_truncated: bool
    local_bytes_estimate: int
    expires_at: datetime


class RunPurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The exact preview this purge executes. Without a live token naming one,
    #: the route refuses -- nothing is deleted that the admin did not see.
    preview_token: str


class RunPurgeJobOutcomeRead(ORMModel):
    job_id: UUID
    lane: str
    purged: bool
    bucket_objects_deleted: int
    local_bytes_freed: int
    failed_step: Literal["bucket", "local", "database"] | None
    reason: str | None


class RunPurgeRead(ORMModel):
    purge_id: UUID
    requested_by: str | None
    statuses: list[str]
    lanes: list[str] | None
    older_than_days: int
    outcomes: list[RunPurgeJobOutcomeRead]
    bucket_objects_deleted: int
    local_bytes_freed: int
    created_at: datetime


class AnalysisRead(BaseModel):
    """A published analysis of a round, a run group or chosen jobs; a round analysis
    is `stale` once the round has moved past the revision it read."""

    # The round routes return this too (Codex, PR 814, shown invalid): no generated
    # client reads them; the web's types are hand-written in round-analyses-client.ts
    # and the plugin reads JSON, and every round field is still sent on those routes.

    analysis_id: UUID
    target_kind: AnalysisTarget
    round_id: UUID | None = None
    round_revision: int | None = Field(default=None, ge=1)
    current_revision: int | None = Field(default=None, ge=1)
    stale: bool = False
    membership_digest: str | None = Field(
        default=None,
        description="Null unless a round analysis read its current revision.",
    )
    source_analysis_ids: list[UUID] = Field(default_factory=list)
    previous_analysis_id: UUID | None = None
    baseline_analysis_id: UUID | None = None
    group_id: UUID | None = None
    job_ids: list[UUID] = Field(default_factory=list)
    #: The trials a row-scoped jobs analysis read; empty when it read whole jobs.
    trial_ids: list[UUID] = Field(default_factory=list)
    file_count: int | None = Field(default=None, ge=1)
    unpacked_bytes: int | None = Field(default=None, ge=0)
    producer: str
    model: str | None = None
    status: AnalysisStatus = AnalysisStatus.READY
    agent: str | None = None
    error: str | None = None
    #: Whether the caller may cancel this queued run: its launcher or an admin.
    can_cancel: bool = False
    #: Whether the caller may delete this finished analysis: its launcher or an admin.
    can_delete: bool = False
    #: Token counts the plugin run's CLI reported; null for an upload or none reported.
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    author: str = Field(description="`contributor_label` of the publisher, never an id")
    created_at: datetime


class PluginRunRead(BaseModel):
    """One run of an in-app plugin, for the admin's list of its recent runs."""

    analysis_id: UUID
    target_kind: AnalysisTarget
    status: AnalysisStatus
    producer: str
    model: str | None = None
    error: str | None = None
    created_at: datetime


class PluginConversationFile(BaseModel):
    """One trace a conversation kept: its masked native log or the ATIF made from it."""

    index: int
    path: str
    format: str
    #: On a native log: whether its ATIF was `converted`, `failed` or is `unavailable`.
    atif_status: str | None = None
    size_bytes: int


class PluginConversationRead(BaseModel):
    """One conversation of a chat plugin, for the admin's list of its recent ones."""

    session_id: UUID
    owner_id: str
    status: str
    agent: str
    model: str
    error: str | None = None
    created_at: datetime
    files: list[PluginConversationFile]


class PluginRunLaunch(BaseModel):
    """Run an in-app plugin over exactly one target."""

    model_config = ConfigDict(extra="forbid")

    analysis_ids: list[UUID] = Field(default_factory=list, max_length=20)
    baseline_analysis_id: UUID | None = None
    previous_analysis_id: UUID | None = None
    plugin: str = Field(default=ANALYZE_PLUGIN, min_length=1, max_length=63)
    round_id: UUID | None = None
    group_id: UUID | None = None
    job_ids: list[UUID] = Field(default_factory=list)
    #: Narrows `job_ids` to these trials, so one model of a multi-model run is read.
    trial_ids: list[UUID] = Field(default_factory=list)


class PluginLaunchOptionsRead(BaseModel):
    """Whether the caller may launch a plugin, and on which target kinds."""

    plugin: str
    version: str
    targets: list[AnalysisTarget]
    refusal: str | None = Field(
        default=None,
        description="off, admins_only, not_set_up or not_picked; null to launch.",
    )


class PluginPickWrite(BaseModel):
    """How one pick of a plugin's runs is made: its CLI, model and credential."""

    model_config = ConfigDict(extra="forbid")

    #: The CLI and model id its runs use; `picked_model` reopens the picker on it.
    agent: str | None = Field(default=None, min_length=1, max_length=200)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    picked_model: str | None = Field(default=None, min_length=1, max_length=200)
    #: One of the admin's own sign-ins or API keys; gateway routes are not offered.
    credential_id: UUID | None = None
    agent_options: dict[str, LaunchOptionValue] = Field(
        default_factory=dict, max_length=16
    )


class HarborChecksPickRead(PluginPickWrite):
    """A person's own pick for Harbor checks' analyze and check steps: with none, a
    press is refused; nothing runs on a platform default."""

    model_config = ConfigDict(extra="ignore")

    #: The CLIs Harbor's checker can drive (pinned rows with run instructions).
    clis: list[str]
    #: Set when the saved pick is a gateway route, so the picker reopens on it.
    gateway: Literal["litellm"] | None = None
    #: Who may press: on Everyone each person's own pick runs, otherwise an admin's.
    launch: PluginLaunch = PluginLaunch.EVERYONE


class PluginOwnPickWrite(PluginPickWrite):
    """A person's own pick for one plugin open to everyone."""

    #: A plugin that declares roles is picked by role name, in `roles` and not above.
    roles: dict[str, PluginPickWrite] = Field(default_factory=dict)
    #: Per service slot: omitted keeps the choice, null clears it, UUID selects it.
    #: When supplied, only model roles and access explicitly sent are saved.
    service_credential_picks: dict[str, UUID | None] = Field(default_factory=dict)


class PluginSettingsWrite(PluginOwnPickWrite):
    """An admin's settings for one plugin: who may launch it, and how it runs."""

    launch: PluginLaunch = PluginLaunch.EVERYONE


class PluginRoleRead(PluginPickWrite):
    """One declared role of a plugin with its saved pick."""

    model_config = ConfigDict(extra="ignore")

    role: str
    #: The CLIs this role may run on; the plugin's CLIs when its manifest lists none.
    clis: list[str]
    #: Set when the saved pick is a gateway route, so the picker reopens on it.
    gateway: Literal["litellm"] | None = None


class PluginSourceFieldRead(BaseModel):
    """One field of a plugin's source as the Settings form shows it."""

    name: str
    label: str
    kind: Literal["text", "list", "flag"] = "text"
    required: bool = False
    help: str = ""


class PluginSourcesRead(BaseModel):
    """A triggered plugin's editable sources: the section title, which field names a
    source, and the fields; the list itself is read from its own route."""

    title: str
    key: str
    fields: list[PluginSourceFieldRead]


class PluginSignInRead(BaseModel):
    """One sign-in an admin makes or replaces from the card: path name and button."""

    name: str
    title: str


class PluginServiceCredentialRead(BaseModel):
    """One manifest slot and the vault metadata it accepts."""

    name: str
    title: str
    provider: CredentialProvider
    kinds: list[CredentialKind]


class PluginSettingsRead(PluginPickWrite):
    """One shipped plugin with its admin settings."""

    model_config = ConfigDict(extra="ignore")

    launch: PluginLaunch = PluginLaunch.EVERYONE
    #: The plugin's declared roles with their picks; empty for a plugin with one pick.
    roles: list[PluginRoleRead] = Field(default_factory=list)
    service_credentials: list[PluginServiceCredentialRead] = Field(default_factory=list)
    #: A saved slot can have a null reference when its credential was deleted.
    service_credential_picks: dict[str, UUID | None] = Field(default_factory=dict)

    plugin: str
    conversational: bool = False
    #: The plugin runs outside the app (a workflow asks for this card's pick).
    external: bool = False
    #: The pick shown is the reader's own whatever `launch` is; no admin shares one.
    own_picks: bool = False
    #: The `launch` values this card offers; one that hands an admin's pick to a runner
    #: is never Everyone.
    launch_levels: list[PluginLaunch] = Field(
        default_factory=lambda: list(PluginLaunch)
    )
    title: str
    version: str
    description: str
    targets: list[AnalysisTarget]
    #: The CLIs that can run a plugin (pinned rows with run instructions).
    clis: list[str]
    updated_at: datetime | None = None
    #: Set when the saved pick is a gateway route, so the picker reopens on it.
    gateway: Literal["litellm"] | None = None
    #: The plugin's `[sources]` table, when it declares one.
    sources: PluginSourcesRead | None = None
    sign_ins: list[PluginSignInRead] = []


class PluginOrderRequest(BaseModel):
    """What an external plugin's runner says of the run it asks for; logged only."""

    repository: str | None = None
    pull_request: str | None = None


class PluginOrderRead(BaseModel):
    """An external plugin's pick as its runner needs it: the CLI, model and effort,
    and how that CLI is given the picked credential."""

    harness: str
    model: str
    effort: str | None = None
    credential: Literal["sign_in", "api_key"]
    #: Variables the CLI runs with: a sign-in's token, or the gateway's address.
    env: dict[str, str]
    #: Files the CLI reads, by path in its HOME: a sign-in's file, or gateway settings.
    files: dict[str, str]
    #: The variable the runner fills with its own SE key; absent for a sign-in.
    key_env: str | None = None


class AnalysisDetailRead(AnalysisRead):
    """One analysis with its target context; its files page at /files."""

    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    config_digest: str | None = None
    round_number: int | None = Field(default=None, ge=1)
    task_id: UUID | None = None
    task_name: str | None = None
    target_agent: str | None = None
    target_model: str | None = None
    entry_file: str


class AnalysisFileRead(ORMModel):
    """One file of an analysis's report, as its row records it."""

    path: str
    digest: str
    size_bytes: int


class IssueVerdictRead(BaseModel):
    """One analyst verdict in an issue's trail."""

    analysis_id: UUID
    group_id: UUID | None
    verdict: str
    evidence: str
    configuration: str | None
    at: datetime | None


class ComparisonVerdictRead(BaseModel):
    """One sibling's measured verdict on one measure, against the comparison's first
    group; a too-few-tasks row carries no numbers."""

    comparison_id: UUID
    group_id: UUID
    baseline_group_id: UUID
    measure: str
    label: str
    verdict: MeasuredVerdict
    tasks: int
    delta: float | None
    ci_low: float | None
    ci_high: float | None
    mde: float | None
    wins: int | None
    losses: int | None
    p_holm: float | None
    computed_at: datetime


class ImprovementIssueRead(BaseModel):
    """A durable issue with the verdicts its reader may read, oldest first."""

    issue_id: UUID
    state: IssueState
    tasks: list[str]
    where: str | None
    change: str | None
    expect: str | None
    configuration: str | None
    origin_analysis_id: UUID
    group_id: UUID | None
    first_seen_at: datetime
    last_seen_at: datetime
    dismissed_reason: str | None
    dismissed_at: datetime | None
    may_dismiss: bool
    verdicts: list[IssueVerdictRead]
    measured: list[ComparisonVerdictRead] = Field(default_factory=list)


class IssueDismissal(BaseModel):
    """Why an issue is being set aside; later analyses are shown this reason."""

    # Review note (Codex, PR 1360): no maximum, since no cap goes in without a measured
    # reason, and only the launcher of the raising analysis or an admin reaches this.
    reason: str = Field(min_length=1)


class AnalysisFilesPage(BaseModel):
    """A page of an analysis's files by path; `next` is the `after` for the next."""

    files: list[AnalysisFileRead]
    next: str | None = None


class DeletionConfirm(BaseModel):
    """The preview token one delete confirmation consumes."""

    preview_token: str = Field(min_length=1, max_length=100)


class OwnedRunDeletionPreviewRead(BaseModel):
    """Confirmation for the terminal runs selected by their owner."""

    preview_token: str
    job_ids: list[UUID]
    expires_at: datetime


class OwnedRunDeletionRead(BaseModel):
    """Durable audit identity and per-run outcome of the selected deletion."""

    purge_id: UUID
    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]


class ObservedJobRead(BaseModel):
    """Indexed job fields needed for metrics and frozen configuration identity."""

    status: str
    environment: str
    trial_ids: list[UUID]
    draft_revision_id: UUID | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # The recorded failure's kind, and whether a system kind explains it or the agent,
    # from the job's reason alone; a trial's own `failure_class` reads its evidence too.
    failure_kind: str | None = None
    failure_class: Literal["system", "agent"] | None = None
    retry_of_trial_id: UUID | None = None
    source_agent_job_id: UUID | None = None
    # A regrade's root trial: the original review this job re-judged.
    graded_trial_of: UUID | None = None
    # `additional`: another judge's grade of that trial, never the counted one.
    grading_purpose: Literal["replace", "additional"] = "replace"
    model_quantization: str | None = None
    judge_model_quantization: str | None = None
    model_sampling: dict[str, float | int | str] | None = None
    judge_model_sampling: dict[str, float | int | str] | None = None
    model_parallel_slots: int | None = None
    model_load_settings: dict[str, str | list[str]] = Field(default_factory=dict)


class ObservedTaskRead(BaseModel):
    """Visible task identity for executions that have no trial label."""

    org: str
    name: str
    digest: str | None = None


class TraceTurnRead(BaseModel):
    """Recorded numeric usage for one agent turn; missing measurements stay null."""

    turn: int = Field(ge=1)
    input_tokens: float | None = Field(ge=0, allow_inf_nan=False)
    output_tokens: float | None = Field(ge=0, allow_inf_nan=False)
    cached_tokens: float | None = Field(ge=0, allow_inf_nan=False)
    cost_usd: float | None = Field(ge=0, allow_inf_nan=False)
    reasoning_tokens: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write_tokens: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    #: The turn's own model, which can differ from the trajectory's.
    model: str | None = None
    #: The turn's recorded ATIF timestamp, as the trace wrote it.
    at: str | None = None


class TraceMetadataRead(BaseModel):
    """Recorded trajectory format and agent identity without transcript content."""

    schema_version: str
    agent: str
    version: str | None
    model: str | None


class TraceMeasurementRead(BaseModel):
    """A trace measurement with its source and observed versus eligible coverage."""

    value: float | None = Field(ge=0, allow_inf_nan=False)
    source: str
    covered: int = Field(ge=0)
    eligible: int = Field(ge=0)


class TraceStepMetricsRead(BaseModel):
    """Observed turn and tool-call counts for a retained task step."""

    turns: int = Field(ge=0)
    tool_calls: int = Field(ge=0)


class TraceProjectionRead(BaseModel):
    """Compact trace fields shared by cold reads and cached snapshot entries."""

    trace_status: Literal["available", "unavailable"]
    trace_steps: list[TraceTurnRead] = Field(default_factory=list)
    trace_metadata: TraceMetadataRead | None = None
    metrics: dict[str, TraceMeasurementRead] = Field(default_factory=dict)
    tools: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    inner_tools: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    commands: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    #: Shell calls that only read or search, as "read" and "search" counts.
    shell_classes: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    step_metrics: dict[str, TraceStepMetricsRead] = Field(default_factory=dict)
    #: Calls by the skill or MCP server they invoked, named by dispatcher argument,
    #: MCP tool name or a skill's SKILL.md opened by the shell or a file-read tool.
    skills: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    #: File-read tools and every folder were checked for skills (STA-1515); False when
    #: the trace's files were gone before that could be done.
    skill_reads: bool = False
    mcp_servers: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    #: Agent turns by recorded stop reason and by the model that ran them.
    stop_reasons: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    models: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)


class ObservabilityTrialSetWrite(BaseModel):
    """An explicit set of trials to observe, such as one leaderboard row's evidence."""

    trial_ids: list[UUID] = Field(min_length=1)


class AnalysisJobsRead(BaseModel):
    """The jobs whose analyses a row lists, the target `GET /analyses?job_id=` names."""

    model_config = ConfigDict(extra="forbid")

    # Review (PR 4058), shown invalid: a cap on how many jobs one read names.
    # No measured incident needs one (CLAUDE.md Code rule 12, 2026-12-16). The jobs
    # lookups compile to a fixed parameter count for 1 job and for 362.
    job_ids: list[UUID] = Field(min_length=1)
    limit: int | None = Field(default=None, ge=1)
    cursor: str | None = None
    comparisons: bool = False


class ObservabilitySnapshotRead(BaseModel):
    """Authorized indexed records and current numeric trace projections."""

    group: RunGroupRead | None
    lineage: list[RunGroupAttemptExecutionRead]
    jobs: dict[str, ObservedJobRead]
    trials: dict[str, TrialDetail]
    tasks: dict[str, ObservedTaskRead]
    projections: dict[str, TraceProjectionRead]
    # A trial set's ids in the order the boards number a task's repeats, where a regrade
    # and a retry keep their run's place; a run group and a round send none.
    sample_order: list[UUID] | None = None


class TraceMetricsRead(BaseModel):
    """State and source revision of a compact trace projection."""

    state: Literal["available", "unavailable", "pending"]
    revision: str
    projection: TraceProjectionRead | None = None
    reason: Literal["projection_limit"] | None = None


class ActivityInFlightRead(BaseModel):
    """Running work of one job kind (`jobs`) or plugin (`plugins`) in one status."""

    source: Literal["jobs", "plugins"]
    name: str
    status: str
    count: int


class ActivityPluginRead(BaseModel):
    """One plugin's launches in the window and how many accounts launched it."""

    plugin: str
    launches: int
    users: int


class ActivityPluginUserRead(BaseModel):
    """One account's launches of one plugin; names come from `/identity/names`.
    `user_id` is None for an account deleted since."""

    plugin: str
    user_id: str | None
    launches: int


class ActivityRead(BaseModel):
    """The owner's activity view: work in flight now, plugin launches since `since`."""

    since: datetime
    in_flight: list[ActivityInFlightRead]
    plugin_use: list[ActivityPluginRead]
    plugin_use_by_user: list[ActivityPluginUserRead]
    oldest_launch_at: datetime | None = None
