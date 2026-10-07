"""Trial index -- SPEC 7.1 category A.

Harbor authors these records; we only receive them. So the validated
`TrialResult` JSON is kept whole in `harbor_payload` and only the fields we
filter, sort, or join on are promoted to columns.

The reasoning is worth stating because the instinct runs the other way:
shredding a `TrialResult` into forty columns means renegotiating our schema
against every Harbor release, and it silently discards fields we did not think
to model. Keeping the payload means a Harbor upgrade adds fields for free and we
regenerate promoted columns when we want to query something new (SPEC 7.1, D11).

This is the *opposite* of the rule for our own entities. Category B gets real
columns and real foreign keys; jsonb there is how rl-studio ended up with a
1,570-line world god-object. The heuristic: jsonb for records that arrive
validated from outside and never change, columns for anything we write.

`TrialReward` exists because `VerifierResult.rewards` is a map and a map inside
jsonb is not queryable across trials. Flattening it to rows is what makes "show
me every trial that scored below 0.5 on accuracy" a query instead of a scan.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from ge_core.models.common import Digest
from ge_core.models.market import CredentialSource


PREFERRED_REWARD_DIMENSION = "reward"


class CostMeasurementSource(StrEnum):
    """Which retained artifact supplied a trial's measured cost."""

    HARBOR_CONTEXT = "harbor_context"
    ATIF_FINAL_METRICS = "atif_final_metrics"
    MODEL_GATEWAY_SNAPSHOT = "model_gateway_snapshot"


class TrialRecord(BaseModel):
    """One rollout, as we index it.

    `trial_id` is Harbor's own `TrialResult.id`, reused rather than reassigned:
    a trial that means two different things in two systems is a debugging
    problem we can avoid by not creating it.
    """

    trial_id: UUID  # == TrialResult.id
    job_id: UUID | None = None
    trial_name: str
    trial_uri: str | None = None

    # --- promoted from TrialResult, for joins and filters ---
    task_id: UUID | None = None  # -> TaskRecord.task_id, resolved from task_checksum
    task_name: str  # Harbor's org/name
    task_checksum: Digest | None = None  # the bundle version actually run
    agent_name: str
    agent_version: str | None = None
    model_name: str | None = None
    model_provider: str | None = None
    verifier_environment_mode: str | None = None  # "shared" | "separate" (D9)
    exception_type: str | None = None  # null means the trial completed
    started_at: datetime | None = None
    finished_at: datetime | None = None

    # --- promoted from AgentContext totals; names are Harbor's (SPEC 5.5) ---
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    cost_measurement_source: CostMeasurementSource | None = None

    # --- ours ---
    submitted_by: str | None = None  # -> User.user_id
    artifacts_digest: Digest | None = None  # trial output dir in object storage
    credential_source: CredentialSource = CredentialSource.UNKNOWN

    #: The whole validated `TrialResult`, stored verbatim. Read fields from here
    #: rather than adding a column, unless you are about to query on them.
    harbor_payload: dict[str, Any] = Field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.exception_type is None and self.finished_at is not None


class RewardStatus(StrEnum):
    """Whether a reward dimension is a measurement or a grading failure."""

    SCORED = "scored"
    ERRORED = "errored"


def validate_reward_outcome(
    *,
    status: RewardStatus,
    value: float | None,
    error: str | None,
    attempts: int | None,
    kind: str | None,
) -> None:
    """Keep Python-valid reward outcomes identical to the database CHECK."""
    if attempts is not None and attempts < 0:
        raise ValueError("reward attempts must be non-negative")
    if status is RewardStatus.SCORED:
        if value is None or error is not None or kind is not None:
            raise ValueError("a scored reward requires value and forbids error/kind")
    elif (
        value is not None
        or not error
        or not error.strip()
        or not kind
        or not kind.strip()
    ):
        raise ValueError("an errored reward requires error/kind and forbids value")


class TrialReward(BaseModel):
    """One entry of `VerifierResult.rewards`, flattened into a row.

    `dimension` is rewardkit's reward name -- the subdirectory under `tests/`,
    or `"reward"` for a single-dimension task. It is not a criterion id:
    per-criterion detail lives in `reward-details.json` and joins to GT grades
    through `GtGrade.criterion_id` (SPEC 3.3).
    """

    trial_id: UUID  # -> TrialRecord.trial_id
    dimension: str
    value: float | None = None
    status: RewardStatus = RewardStatus.SCORED
    error: str | None = None
    attempts: int | None = None
    kind: str | None = None

    @field_validator("attempts", mode="before")
    @classmethod
    def _attempts_are_integers(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("reward attempts must be an integer, not bool")
        return value

    @model_validator(mode="after")
    def _outcome_is_consistent(self) -> TrialReward:
        validate_reward_outcome(
            status=self.status,
            value=self.value,
            error=self.error,
            attempts=self.attempts,
            kind=self.kind,
        )
        return self
