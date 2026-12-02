"""Run-group retry decisions made on stored rows: which failures retry and under what
reason, what a replacement copies, spends and keys, and why a Regrade withholds."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
    Trial,
)
from ge_api.services import regrade
from ge_api.services.jobs import (
    GRADING_LINEAGE_CYCLIC,
    GRADING_OUTPUTS_UNAVAILABLE,
    LOCAL_SHIP_PHASE,
    RETAINED_AGENT_RESULT_MISSING,
)
from ge_api.services.regrade import RegradeRoot
from ge_api.services.run_group_retries import (
    _REGRADE_ALREADY_ACTIVE,
    _UNREPLACEABLE_EXECUTION,
    RunGroupForbidden,
    RunGroupRefused,
    RunGroupRetryExhausted,
    RunGroupRetryPending,
    _agent_failed,
    _agent_indices,
    _automatic_retry_jitter,
    _automatic_retry_state,
    _batch_grader_source,
    _clone_gateway_route,
    _clone_model_route,
    _estimated_slot_spend,
    _is_grader_regrade,
    _judge_above_share,
    _keep_compaction_of,
    _operator_retry_classification,
    _operator_retry_reason,
    _paid_judge_spend,
    _refusal_code,
    _RegradeCandidate,
    _RegradeEvidence,
    _replaceable_execution,
    _retained_retry_classification,
    _retry_request_digest,
    _slot_spend_or_zero,
    _source_only_refusal,
    _SourceEvidence,
    _SourceProvenanceState,
    stored_launch_runs,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.harbor.attempt_outcome import AttemptFailure
from ge_core.harbor.regrade_policy import (
    HARBOR_COMMIT_KEY,
    SOURCE_AGENT_OUTCOME_UNAVAILABLE,
)
from ge_core.models.credential import CredentialProvider
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    REGRADE_ERROR,
    RetryScheduleReason,
    SystemError,
    SystemErrorKind,
    classify_retry_outcome,
)

FAILED_REFUSAL = "source agent failed; rerun the agent"
UNAVAILABLE = "retained source agent outcome is unavailable"
_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_OWNER = "owner"
_RATE_LIMITED = {
    "failure_reason": "rate_limit",
    "failure_stage": "agent",
    "failure_retryable": True,
}
_GRADER_FAILED = {"retained_output_ref": "cas:out:job", "failure_stage": "grader"}
_GRADING_CONFIG = {"source_jobs": [{"action": "regrade", "type": "cas"}]}
_SUCCEEDED = {"outcome": "succeeded", "trial_id": str(UUID(int=7))}
_AGENT_FAILURE = AttemptFailure("agent", "agent_environment_error", None, False)


def _ran(**extra: Any) -> dict[str, Any]:
    """A trial payload whose agent finished, reached a model and recorded its result."""
    return {
        "agent_result": {
            "n_input_tokens": 120,
            "n_cache_tokens": 0,
            "n_output_tokens": 40,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "exception_info": None,
        **extra,
    }


_FAILED = _ran(
    _ge_attempt_failure={"phase": "agent", "code": "agent_environment_error"}
)
_TIMED_OUT = _ran(exception_info={"exception_type": "AgentTimeoutError"})


def _source(**fields: Any) -> JobSubmission:
    """A failed Batch Harbor run of one agent and one attempt, changed by *fields*."""
    values: dict[str, Any] = {
        "job_id": uuid4(),
        "kind": HARBOR_RUN_KIND,
        "environment": "gcpbatch",
        "status": RunStatus.FAILED,
        "harbor_job_config": {"agents": [{"name": "codex"}], "n_attempts": 1},
        "sandbox_graded_in_place": False,
        **fields,
    }
    return JobSubmission(**values)


@pytest.mark.parametrize(
    ("fields", "regrades"),
    [
        ({}, True),
        (
            {
                "harbor_job_config": {
                    "agents": [{"name": "a"}, {"name": "b"}],
                    "n_attempts": 1,
                }
            },
            False,
        ),
        ({"harbor_job_config": {"agents": [{"name": "a"}], "n_attempts": 2}}, False),
        ({"harbor_job_config": {"agents": [{"name": "a"}], "n_attempts": True}}, False),
        ({"failure_stage": "agent"}, False),
        ({"retained_output_ref": None}, False),
        ({"sandbox_graded_in_place": True}, False),
        (
            {
                "harbor_job_config": _GRADING_CONFIG,
                "failure_stage": "agent",
                "source_agent_job_id": uuid4(),
            },
            True,
        ),
        ({"harbor_job_config": _GRADING_CONFIG, "failure_stage": "agent"}, False),
    ],
)
def test_a_grader_failure_regrades_only_output_that_backs_one_slot(
    fields: dict[str, Any], regrades: bool
) -> None:
    """A multi-slot job records no slot-to-trial link, so only one agent's one attempt
    regrades; a grading replacement is one slot, and in-place output never is."""
    assert _is_grader_regrade(_source(**{**_GRADER_FAILED, **fields})) is regrades


@pytest.mark.parametrize(
    ("fields", "reads_tree"),
    [
        ({}, True),
        ({"environment": "docker"}, False),
        ({"source_agent_job_id": uuid4()}, False),
        ({"retry_of_trial_id": uuid4()}, False),
    ],
)
def test_only_an_original_batch_grader_failure_reads_its_tree_before_the_lock(
    fields: dict[str, Any], reads_tree: bool
) -> None:
    """A replacement copies its source's record and Docker has no Batch tree, so only
    an original Batch run's grader failure is read before the retry lock."""
    source = _source(**{**_GRADER_FAILED, **fields})

    assert _batch_grader_source(source) is reads_tree


def test_a_retained_failure_retries_only_as_a_classified_registry_row() -> None:
    """An unclassified failure is pending, never refused; a non-retryable or
    unregistered one is refused, and a registry row retries under its kind."""
    with pytest.raises(RunGroupRetryPending):
        _retained_retry_classification(_source())
    for fields in (
        {**_RATE_LIMITED, "failure_retryable": False},
        {**_RATE_LIMITED, "failure_reason": "made_up"},
    ):
        with pytest.raises(RunGroupRefused, match="no retained retryable") as refused:
            _retained_retry_classification(_source(**fields))
        assert not isinstance(refused.value, RunGroupRetryPending)

    classification = _retained_retry_classification(_source(**_RATE_LIMITED))

    assert classification.reason is SystemErrorKind.RATE_LIMIT


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"status": RunStatus.SUCCEEDED}, SystemErrorKind.VOID_TRIAL),
        (
            {"status": RunStatus.CANCELLED, **_RATE_LIMITED},
            SystemErrorKind.CANCELLED_TRIAL,
        ),
        (_RATE_LIMITED, SystemErrorKind.RATE_LIMIT),
        (
            {**_RATE_LIMITED, "failure_retryable": False},
            SystemErrorKind.PLATFORM_FAILURE,
        ),
        (
            {**_RATE_LIMITED, "failure_reason": "made_up"},
            SystemErrorKind.PLATFORM_FAILURE,
        ),
        ({}, SystemErrorKind.PLATFORM_FAILURE),
    ],
)
def test_an_operator_retry_reruns_any_failure_under_its_registry_reason_or_platform(
    fields: dict[str, Any], reason: SystemErrorKind
) -> None:
    """Void and cancelled reruns keep their own reasons; a failure is its registry
    row's only when stored retryable, else a platform failure the operator may rerun."""
    assert _operator_retry_classification(_source(**fields)).reason is reason


_AWAITING = {"group_cancelled": False, "held": False, "is_current": True}


@pytest.mark.parametrize(
    ("decision", "fields", "flags", "state"),
    [
        (None, _RATE_LIMITED, {}, "pending"),
        ("scheduled", _RATE_LIMITED, {"held": True}, "evaluated"),
        (None, _RATE_LIMITED, {"held": True}, "not_applicable"),
        (None, _RATE_LIMITED, {"group_cancelled": True}, "not_applicable"),
        (None, _RATE_LIMITED, {"is_current": False}, "not_applicable"),
        (None, {**_RATE_LIMITED, "cancel_requested_at": _NOW}, {}, "not_applicable"),
        (None, {**_RATE_LIMITED, "failure_retryable": False}, {}, "not_applicable"),
        (None, {**_RATE_LIMITED, "failure_reason": "made_up"}, {}, "not_applicable"),
    ],
)
def test_only_an_undecided_current_registry_failure_awaits_the_scheduler(
    decision: str | None, fields: dict[str, Any], flags: dict[str, bool], state: str
) -> None:
    """A stored decision is final; otherwise only the current, unheld, uncancelled
    execution of a retryable registry failure waits for the automatic scheduler."""
    execution = RunGroupAttemptExecution(automatic_retry_decision=decision)

    assert (
        _automatic_retry_state(execution, _source(**fields), **{**_AWAITING, **flags})
        == state
    )


@pytest.mark.parametrize(
    ("decision", "fields", "flags", "reason"),
    [
        (
            None,
            {"status": RunStatus.CANCELLED},
            {"cancel_stopped": True},
            SystemErrorKind.CANCELLED_TRIAL,
        ),
        (
            None,
            {"status": RunStatus.CANCELLED},
            {"cancel_stopped": True, "held": True},
            None,
        ),
        (None, _RATE_LIMITED, {}, None),
        ("refused", _RATE_LIMITED, {}, SystemErrorKind.RATE_LIMIT),
        (
            None,
            {**_RATE_LIMITED, "failure_reason": "made_up"},
            {},
            SystemErrorKind.PLATFORM_FAILURE,
        ),
        ("refused", _RATE_LIMITED, {"is_current": False}, None),
        ("refused", _RATE_LIMITED, {"group_cancelled": True}, None),
        ("refused", {**_RATE_LIMITED, "cancel_requested_at": _NOW}, {}, None),
    ],
)
def test_an_operator_retry_leaves_an_undecided_registry_failure_to_the_scheduler(
    decision: str | None,
    fields: dict[str, Any],
    flags: dict[str, bool],
    reason: SystemErrorKind | None,
) -> None:
    """A cancel-stopped slot reruns under its own reason; otherwise only a current
    failure reruns, and a registry reason only once the scheduler has decided it."""
    group = RunGroup(cancel_requested_at=_NOW if flags.get("group_cancelled") else None)
    execution = RunGroupAttemptExecution(automatic_retry_decision=decision)

    answer = _operator_retry_reason(
        execution,
        _source(**fields),
        group=group,
        cancel_stopped=flags.get("cancel_stopped", False),
        held=flags.get("held", False),
        is_current=flags.get("is_current", True),
    )

    assert answer is reason


_CODEX = {"name": "codex", "kwargs": {"effort": "high"}, "model_name": "openai/gpt-6"}


@pytest.mark.parametrize(
    ("agent", "entries", "indices"),
    [
        ("anything", [_CODEX], [0]),
        ("codex", [_CODEX, _CODEX], []),
        (_CODEX, [{**_CODEX, "model_name": "other"}, _CODEX], [1]),
        (
            {**_CODEX, "model_name": "rewritten"},
            [_CODEX, {**_CODEX, "kwargs": {}}],
            [0],
        ),
        (
            {**_CODEX, "model_name": "rewritten"},
            [_CODEX, {**_CODEX, "model_name": "other"}],
            [],
        ),
    ],
)
def test_a_trials_agent_matches_its_job_entries_or_none_when_ambiguous(
    agent: object, entries: list[dict[str, Any]], indices: list[int]
) -> None:
    """Name, kwargs and model pick the entries; when ingest rewrote the model, the
    name-matched entries count only if they all ran one model."""
    assert _agent_indices(agent, entries) == indices


def _launch(**run: Any) -> dict[str, Any]:
    """A stored launch whose run is a minimal Docker launch with *run* added."""
    return {"run": {"agents": ["nop"], "sandbox": {"provider": "docker"}, **run}}


def _person(user_id: str) -> Principal:
    """A signed-in contributor."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def test_a_stored_launch_replays_without_the_fields_the_form_retired() -> None:
    """A launch kept before the form dropped a field still replays; a missing launch
    or one the form no longer reads is refused with its own reason."""
    retired = _launch(max_spend_per_run_usd=5, continue_until_budget=True)
    group = RunGroup(submitted_by=_OWNER, launch_request=retired)

    [run] = stored_launch_runs(group, [group], _person(_OWNER))

    assert run.agents == ["nop"]
    for launch, refusal in (
        (None, "before runs kept their launch"),
        ({"runs": {}}, "no longer fits the launch form"),
        (_launch(sandbox="docker"), "no longer fits the launch form"),
    ):
        stale = RunGroup(submitted_by=_OWNER, launch_request=launch)
        with pytest.raises(RunGroupRefused, match=refusal):
            stored_launch_runs(stale, [stale], _person(_OWNER))


def test_a_stored_launch_whose_run_is_not_an_object_is_refused_not_raised() -> None:
    """A malformed stored launch is refused as no longer fitting the form, never
    raised as an error the caller cannot answer."""
    stale = RunGroup(submitted_by=_OWNER, launch_request={"run": ["nop"]})

    with pytest.raises(RunGroupRefused, match="no longer fits the launch form"):
        stored_launch_runs(stale, [stale], _person(_OWNER))


@pytest.mark.parametrize(
    ("run", "sibling", "user", "forbidden"),
    [
        ({"credential_id": str(uuid4())}, {}, "other", "stored credentials"),
        ({}, {"agent_credential_id": uuid4()}, "other", "stored credentials"),
        (
            {
                "task_drafts": {
                    str(uuid4()): {
                        "draft_id": str(uuid4()),
                        "expected_revision_id": str(uuid4()),
                    }
                }
            },
            {},
            "other",
            "task drafts",
        ),
        (
            {"credential_id": str(uuid4())},
            {"judge_credential_id": uuid4()},
            _OWNER,
            None,
        ),
    ],
)
def test_only_the_submitter_replays_a_launch_bound_to_their_keys_or_drafts(
    run: dict[str, Any], sibling: dict[str, Any], user: str, forbidden: str | None
) -> None:
    """Credentials named in the launch or given to the run, and task drafts, are the
    submitter's alone; the submitter replays them freely."""
    group = RunGroup(submitted_by=_OWNER, launch_request=_launch(**run), **sibling)

    if forbidden is None:
        assert len(stored_launch_runs(group, [group], _person(user))) == 1
    else:
        with pytest.raises(RunGroupForbidden, match=forbidden):
            stored_launch_runs(group, [group], _person(user))


def test_a_schedule_refusal_stores_its_registry_reason_and_any_other_one_code() -> None:
    """A refusal's free text can name an image or endpoint, so only an exhausted
    budget stores its own reason and every other refusal stores one fixed code."""
    exhausted = RunGroupRetryExhausted(RetryScheduleReason.SPEND_CEILING_EXCEEDED)

    assert _refusal_code(exhausted) == "spend_ceiling_exceeded"
    assert _refusal_code(RunGroupRefused("image registry.example/x is gone")) == (
        "refused"
    )


def test_the_automatic_retry_jitter_is_fixed_per_attempt_and_within_five_seconds() -> (
    None
):
    """Each attempt waits its own fixed jitter, spread over at most five seconds, so
    a recomputed schedule lands where the first one did."""

    def waits() -> list[timedelta]:
        """Each of 200 slots' jitter for its first two attempts of one job."""
        return [
            _automatic_retry_jitter(UUID(int=slot), attempt, UUID(int=2))
            for slot in range(200)
            for attempt in (1, 2)
        ]

    first = waits()

    assert all(timedelta(0) <= wait <= timedelta(seconds=5) for wait in first)
    assert len(set(first)) > 100
    assert waits() == first


def test_a_retry_request_digest_canonicalizes_its_ceiling_and_refuses_a_bad_one() -> (
    None
):
    """Equal ceilings written differently are one request, an operator's (no ceiling)
    is another, and a negative or non-finite ceiling is refused."""
    digest = partial(
        _retry_request_digest,
        slot_id=UUID(int=1),
        classification=classify_retry_outcome(SystemError(SystemErrorKind.RATE_LIMIT)),
        max_retries=2,
    )

    assert digest(spend_ceiling_usd=Decimal("1.0")) == digest(
        spend_ceiling_usd=Decimal("1.00")
    )
    assert digest(spend_ceiling_usd=None) != digest(spend_ceiling_usd=Decimal(1))
    for bad in ("-1", "NaN", "Infinity"):
        with pytest.raises(RunGroupRefused, match="finite and non-negative"):
            digest(spend_ceiling_usd=Decimal(bad))


@pytest.mark.parametrize(
    ("fields", "spend"),
    [
        (
            {
                "estimated_usd": 6.0,
                "harbor_job_config": {
                    "agents": [{"name": "a"}, {"name": "b"}],
                    "n_attempts": 3,
                },
            },
            Decimal(1),
        ),
        (
            {
                "model_route": JobModelRoute(total_estimated_usd=Decimal(4)),
                "harbor_job_config": {"agents": [{"name": "a"}], "n_attempts": 2},
            },
            Decimal(2),
        ),
        ({"estimated_usd": 2.5, "harbor_job_config": _GRADING_CONFIG}, Decimal("2.5")),
        ({}, Decimal(0)),
    ],
)
def test_a_replacement_estimates_one_slots_share_of_its_sources_budget(
    fields: dict[str, Any], spend: Decimal
) -> None:
    """The source budgeted every agent's every attempt, so one slot gets its share;
    a grading replacement is already one slot, and no estimate is zero."""
    assert _estimated_slot_spend(_source(**fields)) == spend


def test_a_slots_estimate_is_kept_as_the_stored_float_and_zero_without_a_share() -> (
    None
):
    """The sum must equal exactly what replacements store (a float);
    a source with no agents to divide by refuses, and its slot counts zero."""
    third = _source(
        estimated_usd=1.0,
        harbor_job_config={"agents": [{"name": "a"}], "n_attempts": 3},
    )
    no_agents = _source(
        estimated_usd=1.0, harbor_job_config={"agents": [], "n_attempts": 1}
    )

    assert _slot_spend_or_zero(third) == Decimal("0.3333333333333333")
    with pytest.raises(RunGroupRefused, match="no frozen spend denominator"):
        _estimated_slot_spend(no_agents)
    assert _slot_spend_or_zero(no_agents) == Decimal(0)


#: Judge selectors as `job_env` stores them: one the platform pays per token, one on
#: the caller's own endpoint and one on the caller's own key.
_PAID_JUDGE = "openai/cheaperinference/glm-5.3-flash"
_SELF_HOSTED_JUDGE = "openai/sh-a08ef901-judge-model"
_OWN_KEY_JUDGE = "openai/byok/google/gemini-3.1-pro"
_HARNESS = CostMeasurementSource.HARBOR_CONTEXT
_GATEWAY = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT


@pytest.mark.parametrize(
    ("judge", "selector", "judge_key", "cost_source", "spend"),
    [
        (0.2, _PAID_JUDGE, True, None, Decimal("1.0")),
        (0.2, _PAID_JUDGE, False, _HARNESS, Decimal("1.0")),
        (0.2, _PAID_JUDGE, False, _GATEWAY, Decimal("0.2")),
        (0.2, _PAID_JUDGE, False, None, Decimal("0.2")),
        (1.5, _PAID_JUDGE, True, None, Decimal("1.5")),
        (None, _PAID_JUDGE, False, None, Decimal(0)),
        (1.5, _SELF_HOSTED_JUDGE, True, None, Decimal(0)),
        (1.5, _OWN_KEY_JUDGE, True, _HARNESS, Decimal(0)),
    ],
)
def test_a_paid_judge_spends_at_least_its_share_unless_the_gateway_metered_it(
    judge: float | None,
    selector: str,
    judge_key: bool,
    cost_source: CostMeasurementSource | None,
    spend: Decimal,
) -> None:
    """A platform-paid judge on its own key or beside a harness cost spends at least
    its 1.0 share; a gateway-metered cost already holds it, and an unpaid one is 0."""
    assert _paid_judge_spend(judge, 1.0, selector, judge_key, cost_source) == spend


@pytest.mark.parametrize(
    ("judge", "share", "selector", "judge_key", "above"),
    [
        (3.0, 1.0, _PAID_JUDGE, True, Decimal(2)),
        (3.0, None, _PAID_JUDGE, True, Decimal(1)),
        (0.5, 1.0, _PAID_JUDGE, True, Decimal(0)),
        (3.0, 1.0, _PAID_JUDGE, False, Decimal(0)),
        (None, 1.0, _PAID_JUDGE, True, Decimal(0)),
        (3.0, 1.0, _SELF_HOSTED_JUDGE, True, Decimal(0)),
    ],
)
def test_an_unmeasured_jobs_paid_judge_counts_only_what_it_read_past_its_share(
    judge: float | None,
    share: float | None,
    selector: str,
    judge_key: bool,
    above: Decimal,
) -> None:
    """Over a 2.0 estimate, a paid judge on its own key counts what it read past its
    share, or past the whole estimate when no share was stored, and never below 0."""
    assert _judge_above_share(judge, share, 2.0, selector, judge_key) == above


def test_a_kept_agent_keeps_only_its_own_frozen_compaction() -> None:
    """A retry of one agent narrows the frozen compaction map to that agent, and
    drops the key when it has no entry or the map is not one."""
    config: dict[str, Any] = {"gateway_compaction": {"codex": True, "claude": False}}

    assert _keep_compaction_of(config, {"name": "claude"}) is True
    assert config["gateway_compaction"] == {"claude": False}
    for frozen, agent in (
        ({"codex": True}, {"name": "gemini"}),
        ({"codex": True}, "codex"),
        (True, {"name": "codex"}),
    ):
        dropped: dict[str, Any] = {"gateway_compaction": frozen}
        assert _keep_compaction_of(dropped, agent) is False
        assert "gateway_compaction" not in dropped


def test_a_cloned_model_route_runs_its_slots_target_alone_on_the_slot_estimate() -> (
    None
):
    """The clone keeps only the slot's target, as ordinal 0, prices the slot's
    estimate (zero without one) and takes an override credential when given."""
    targets = [
        JobModelTarget(ordinal=0, harness_name="codex", provider_model_id="model-0"),
        JobModelTarget(ordinal=1, harness_name="codex", provider_model_id="model-1"),
    ]
    route = JobModelRoute(
        route_id=uuid4(),
        credential_id=uuid4(),
        total_estimated_usd=Decimal(9),
        targets=targets,
    )
    override = uuid4()

    clone = _clone_model_route(route, 1, Decimal("1.5"))
    unestimated = _clone_model_route(route, 0, None, override)

    assert clone is not None and unestimated is not None
    assert [(t.ordinal, t.provider_model_id) for t in clone.targets] == [(0, "model-1")]
    assert (clone.total_estimated_usd, clone.credential_id) == (
        Decimal("1.5"),
        route.credential_id,
    )
    assert (unestimated.total_estimated_usd, unestimated.credential_id) == (
        Decimal(0),
        override,
    )
    assert _clone_model_route(None, 0, None) is None
    with pytest.raises(RunGroupRefused, match="no frozen model target"):
        _clone_model_route(route, 2, None)


class _Lifecycle:
    """A gateway deployment that stores each job's key under its job id."""

    def __init__(self, gateway_id: str = "gw-1") -> None:
        """A deployment serving *gateway_id*."""
        self.gateway_id = gateway_id

    def secret_ref(self, job_id: UUID) -> str:
        """Where *job_id*'s key is stored."""
        return f"secret/{job_id}"


@pytest.mark.parametrize(
    ("lifecycle", "fields", "refusal"),
    [
        (None, {}, "gateway route is unavailable"),
        (_Lifecycle("gw-retired"), {}, "gateway route is unavailable"),
        (
            _Lifecycle(),
            {"credential_id": uuid4(), "provider": CredentialProvider.OPENROUTER},
            "OpenRouter BYOK retries require a fresh model admission",
        ),
    ],
)
def test_a_gateway_route_clones_only_onto_its_own_gateway_and_never_for_byok(
    lifecycle: _Lifecycle | None, fields: dict[str, Any], refusal: str
) -> None:
    """A replacement needs the gateway its source ran on, and a caller's own key needs
    a fresh admission, so the clone refuses both instead of running elsewhere."""
    route = JobGatewayRoute(gateway_id="gw-1", model="m", **fields)

    with pytest.raises(RunGroupRefused, match=refusal):
        _clone_gateway_route(route, lifecycle, uuid4())  # type: ignore[arg-type]


def test_a_replacements_gateway_route_has_its_own_key_and_the_kept_compaction() -> None:
    """The clone gets a key named for the replacement job, and the compaction of the
    agent it keeps when the caller narrowed it, else the source's."""
    route = JobGatewayRoute(gateway_id="gw-1", model="m", compaction=True)
    job = uuid4()

    clone = _clone_gateway_route(route, _Lifecycle(), job, compaction=False)  # type: ignore[arg-type]
    kept = _clone_gateway_route(route, _Lifecycle(), job)  # type: ignore[arg-type]

    assert clone is not None and kept is not None
    assert (clone.key_alias, clone.secret_ref) == (f"ge-job-{job}", f"secret/{job}")
    assert (clone.compaction, kept.compaction) == (False, True)
    assert _clone_gateway_route(None, None, job) is None


@pytest.mark.parametrize(
    ("provenance", "failed"),
    [
        (None, False),
        ({"outcome": "unknown", "trial_id": None}, False),
        (_SUCCEEDED, False),
        ({**_SUCCEEDED, "outcome": "failed"}, True),
    ],
)
def test_only_a_failed_provenance_counts_as_an_agent_failure(
    provenance: dict[str, Any] | None, failed: bool
) -> None:
    """A provenance counts as the agent failure a regrade refuses only when it records
    a failed outcome; an unknown or missing one does not."""
    assert _agent_failed(provenance) is failed


_NO_TRIALS = _SourceEvidence([], None)


@pytest.mark.parametrize(
    ("provenance", "recorded", "own", "retained", "refusal"),
    [
        ({**_SUCCEEDED, "outcome": "failed"}, None, [], [], FAILED_REFUSAL),
        (_SUCCEEDED, _AGENT_FAILURE, [], [], FAILED_REFUSAL),
        (_SUCCEEDED, None, [_ran(), _ran()], [], SOURCE_AGENT_OUTCOME_UNAVAILABLE),
        (_SUCCEEDED, None, [_ran()], [_FAILED], None),
        (None, None, [_FAILED], [_ran()], FAILED_REFUSAL),
        (None, None, [_ran()], [_FAILED], FAILED_REFUSAL),
        (None, None, [], [_ran()], None),
    ],
)
def test_a_source_only_regrade_trusts_its_provenance_then_its_trials(
    provenance: dict[str, Any] | None,
    recorded: AttemptFailure | None,
    own: list[Mapping[str, Any]],
    retained: list[Mapping[str, Any]],
    refusal: str | None,
) -> None:
    """A decided provenance (or a failure recorded for it) is final and the regrade's
    own trials must agree; without one, its own trials then its source's decide."""
    answer = _source_only_refusal(
        provenance,
        recorded,
        _SourceEvidence.read(own, None),
        _SourceEvidence.read(retained, None),
    )

    assert answer == refusal


def test_a_one_trial_sources_gateway_calls_prove_a_zero_token_agent_ran() -> None:
    """A source agent's zero-token record is cleared only by the answered calls of a
    job that ran one trial; an unproven count or two payloads prove nothing."""
    quiet = _ran(
        agent_result={"n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0},
        _ge_gateway_usage={"requests": 3, "failed_requests": 1, "scope": "job"},
    )

    def refusal(retained: _SourceEvidence) -> str | None:
        """The refusal for a source-only regrade with no trials of its own."""
        return _source_only_refusal(None, None, _NO_TRIALS, retained)

    assert refusal(_SourceEvidence.read([quiet], 1)) is None
    assert refusal(_SourceEvidence.read([quiet], None)) == UNAVAILABLE
    assert refusal(_SourceEvidence.read([quiet, quiet], 1)) == UNAVAILABLE


def test_a_runner_rewrite_of_the_handle_compares_equal_unless_the_tree_moved() -> None:
    """The locked recheck compares only what the tree read checked, so a handle that
    moved region still matches while a new agent output digest does not."""
    handle = GcpBatchHandle(
        job_id=UUID(int=3),
        project="project",
        region="us-east1",
        bucket="project-batch",
        agent=PhaseRecord(output_digest="digest-a"),
    )

    def state(changed: GcpBatchHandle) -> _SourceProvenanceState:
        """The stored source identity read with *changed* as its handle."""
        return _SourceProvenanceState(
            "cas:digest-a:job",
            None,
            "gcpbatch",
            None,
            None,
            None,
            ("gcpbatch", changed.model_dump_json()),
        )

    moved = handle.model_copy(update={"region": "us-west1"})
    rerun = handle.model_copy(
        update={"agent": handle.agent.model_copy(update={"output_digest": "digest-b"})}
    )

    assert state(handle).compared() == state(moved).compared()
    assert state(handle).compared() != state(rerun).compared()


@pytest.mark.parametrize(
    ("purged_at", "status", "terminal", "rerun", "replaceable"),
    [
        (None, RunStatus.FAILED, None, False, True),
        (None, RunStatus.SUCCEEDED, RunStatus.FAILED, False, True),
        (None, RunStatus.SUCCEEDED, RunStatus.SUCCEEDED, False, False),
        (None, RunStatus.CANCELLED, None, True, True),
        (_NOW, RunStatus.FAILED, None, True, False),
    ],
)
def test_only_an_unpurged_failed_execution_or_a_rerun_is_replaceable(
    purged_at: datetime | None,
    status: RunStatus,
    terminal: RunStatus | None,
    rerun: bool,
    replaceable: bool,
) -> None:
    """A failure in either the status or the terminal status qualifies, a void or
    cancelled one qualifies only for a rerun, and a purged execution never does."""
    assert (
        _replaceable_execution(purged_at, status, terminal, rerun=rerun) is replaceable
    )


class _Run:
    """A failed Batch run's retained trial, its source job and the version it ran, as
    `_RegradeEvidence.read` finds them; each case changes one part."""

    def __init__(self) -> None:
        """A run a press would regrade: nothing withholds it."""
        self.task = Task(task_id=uuid4(), archive_digest="sha256:" + "f" * 64)
        self.source = _source(retained_output_ref="cas:out:job")
        self.trial = Trial(
            trial_id=uuid4(),
            job_id=self.source.job_id,
            task_id=self.task.task_id,
            harbor_payload=_ran(),
        )
        self.candidate: dict[str, Any] = {}
        self.evidence: dict[str, Any] = {
            "sources": {self.source.job_id: self.source},
            "chosen": {(_OWNER, self.task.task_id): self.task},
        }

    def lineage(self, **root: Any) -> None:
        """Make the trial its own resolved lineage root, with *root*'s fields."""
        self.candidate["root_id"] = self.trial.trial_id
        self.evidence["root_trials"] = {self.trial.trial_id: self.trial}
        self.evidence["resolved"] = {
            self.trial.trial_id: RegradeRoot(self.trial, None, **root)
        }

    def built(self) -> tuple[_RegradeEvidence, _RegradeCandidate]:
        """The evidence and the candidate a press reads for this run."""
        evidence: dict[str, Any] = {
            "resolved": {},
            "root_trials": {},
            "trial_payloads": {},
            "trial_counts": {},
            "proven_failures": {},
            "refusals": {},
            "active": frozenset(),
            **self.evidence,
        }
        candidate: dict[str, Any] = {
            "trial": self.trial,
            "task": None,
            "graded_in_place": False,
            "root_id": None,
            "source_id": None,
            "provenance": None,
            "purged_at": None,
            "status": RunStatus.FAILED,
            "terminal_status": None,
            "owner": _OWNER,
            "slot_id": uuid4(),
            **self.candidate,
        }
        return _RegradeEvidence(**evidence), _RegradeCandidate(**candidate)

    def withheld(self) -> str | None:
        """The refusal a press would skip this run for, or None when it grades it."""
        evidence, candidate = self.built()
        return evidence.withheld(candidate)

    def reads_toml(self) -> bool:
        """Whether the press's task.toml rule can refuse this run."""
        evidence, candidate = self.built()
        return evidence.reads_toml(candidate)


@pytest.mark.parametrize(
    ("change", "withheld"),
    [
        (lambda run: None, None),
        (lambda run: run.candidate.update(purged_at=_NOW), _UNREPLACEABLE_EXECUTION),
        (
            lambda run: run.candidate.update(status=RunStatus.SUCCEEDED),
            _UNREPLACEABLE_EXECUTION,
        ),
        (lambda run: run.lineage(cyclic=True), GRADING_LINEAGE_CYCLIC),
        (lambda run: run.lineage(source_failure=_AGENT_FAILURE), FAILED_REFUSAL),
        (
            lambda run: run.evidence.update(active=frozenset({run.trial.trial_id})),
            _REGRADE_ALREADY_ACTIVE,
        ),
    ],
)
def test_a_lineage_that_cannot_be_graded_is_withheld_before_its_evidence(
    change: Any, withheld: str | None
) -> None:
    """An unreplaceable execution, a cyclic lineage, a failed source agent or a
    regrade already running withholds the run before its outputs are read."""
    run = _Run()
    change(run)

    assert run.withheld() == withheld


@pytest.mark.parametrize(
    "lose",
    [
        lambda run: run.evidence.update(sources={}),
        lambda run: setattr(run.source, "purged_at", _NOW),
    ],
)
def test_a_regrade_whose_source_job_is_gone_or_purged_has_no_outputs(lose: Any) -> None:
    """The retained output lives with the source job, so a missing or purged source
    leaves nothing to grade."""
    run = _Run()
    lose(run)

    assert run.withheld() == GRADING_OUTPUTS_UNAVAILABLE


@pytest.mark.parametrize(
    ("payload", "provenance", "withheld"),
    [
        (_ran(agent_result=None), None, RETAINED_AGENT_RESULT_MISSING),
        (_TIMED_OUT, None, UNAVAILABLE),
        (_TIMED_OUT, _SUCCEEDED, None),
    ],
)
def test_a_regrade_needs_a_recorded_agent_result_and_a_proven_agent(
    payload: dict[str, Any], provenance: dict[str, Any] | None, withheld: str | None
) -> None:
    """A trial with no agent result has nothing to grade; an agent whose outcome is
    unclear is refused unless the source's provenance already proved it ran."""
    run = _Run()
    run.trial.harbor_payload = payload
    run.candidate["provenance"] = provenance

    assert run.withheld() == withheld


def test_a_regrade_needs_a_stored_version_its_owner_may_run() -> None:
    """With no version the owner may run (a taskless trial has none), the press refuses
    as `no task`; a version with no stored bundle is refused without reading it."""
    unrunnable, taskless, bundleless = _Run(), _Run(), _Run()
    unrunnable.evidence["chosen"] = {}
    taskless.trial.task_id = None
    bundleless.task.archive_digest = None

    assert unrunnable.withheld() == f"no task {unrunnable.task.task_id}"
    assert taskless.withheld() == "no task None"
    assert bundleless.withheld() == "task cannot be regraded: task has no stored bundle"


@pytest.mark.parametrize(
    ("change", "reads"),
    [
        (lambda run: None, False),
        (lambda run: run.candidate.update(graded_in_place=True), True),
        (lambda run: setattr(run.source, "sandbox_graded_in_place", True), True),
        (
            lambda run: run.evidence.update(
                chosen={(_OWNER, run.task.task_id): Task(task_id=uuid4())}
            ),
            True,
        ),
        (
            lambda run: run.candidate.update(
                trial=None, source_id=run.source.job_id, task=run.task
            ),
            False,
        ),
    ],
)
def test_task_toml_can_refuse_only_a_record_graded_in_place_or_another_version(
    change: Any, reads: bool
) -> None:
    """The press's task.toml rule applies when the record's run graded in place or the
    press grades another version; a regrade named only by its source never reads it."""
    run = _Run()
    change(run)

    assert run.reads_toml() is reads


@pytest.mark.parametrize(
    ("output_dir", "shipped", "withheld"),
    [
        (None, True, GRADING_OUTPUTS_UNAVAILABLE),
        ("/runs/job", False, GRADING_OUTPUTS_UNAVAILABLE),
        ("/runs/job", True, None),
    ],
)
def test_a_worker_local_run_regrades_only_from_the_tree_it_shipped(
    output_dir: str | None, shipped: bool, withheld: str | None
) -> None:
    """A Docker run's folder is on one host's disk, so only the grader tree it shipped
    to the bucket can be regraded."""
    run = _Run()
    run.source.environment = "docker"
    run.source.output_dir = output_dir
    run.source.provider_phases = [
        JobProviderPhase(
            phase=LOCAL_SHIP_PHASE,
            provider="docker",
            output_digest="sha256:" + "e" * 64,
        )
        for _ in range(shipped)
    ]
    run.trial.trial_name = "task-1__abc"

    assert run.withheld() == withheld


@pytest.mark.parametrize(
    ("recorded_by", "in_place", "refused"),
    [("commit-a", False, True), ("commit-a", True, False), ("commit-b", False, False)],
)
def test_harbors_recorded_refusal_withholds_the_version_its_record_ran(
    monkeypatch: pytest.MonkeyPatch, recorded_by: str, in_place: bool, refused: bool
) -> None:
    """A regrade the running Harbor already refused withholds that version unread; a
    run graded in place answers by its task.toml, and another Harbor decides anew."""
    monkeypatch.setattr(regrade, "running_harbor_commit", lambda: "commit-a")
    run = _Run()
    run.source.sandbox_graded_in_place = in_place
    earlier = Trial(
        trial_id=uuid4(),
        task_id=run.task.task_id,
        harbor_payload={
            "exception_info": {
                "exception_type": REGRADE_ERROR,
                "exception_message": "verifier input missing",
            },
            HARBOR_COMMIT_KEY: recorded_by,
        },
    )
    run.evidence["refusals"] = {run.trial.trial_id: [earlier]}

    answer = run.withheld()

    if refused:
        assert answer is not None and "verifier input missing" in answer
    else:
        assert answer is None


def test_a_source_only_regrade_is_withheld_by_its_source_agents_failure() -> None:
    """A regrade of retained output named only by its source is refused by that
    source's failed provenance, and graded from its retained trial alone."""
    run, source = _Run(), uuid4()
    run.candidate.update(
        source_id=run.source.job_id,
        provenance={"outcome": "failed", "trial_id": str(uuid4())},
    )
    tree_only = _Run()
    tree_only.trial = None  # type: ignore[assignment]
    tree_only.candidate["source_id"] = source
    tree_only.evidence["trial_payloads"] = {source: [_ran()]}

    assert run.withheld() == FAILED_REFUSAL
    assert tree_only.withheld() is None
