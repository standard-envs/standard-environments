"""Run-group retry decisions made on stored rows: which failures retry, under what
reason and when, and which stored launches a retry may replay."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from functools import partial
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from regrade_decisions_support import (
    GRADING_CONFIG,
    NOW,
    OWNER,
    failed_batch_run,
    principal,
)

from ge_api.db.tables import (
    RunGroup,
    RunGroupAttemptExecution,
    Task,
)
from ge_api.schemas import RunGroupLaunchRequest
from ge_api.services import run_group_retries as retries
from ge_api.services.run_group_retries import (
    RunGroupForbidden,
    RunGroupRefused,
    RunGroupRetryExhausted,
    RunGroupRetryPending,
    _agent_indices,
    _automatic_retry_jitter,
    _automatic_retry_state,
    _batch_grader_source,
    _is_grader_regrade,
    _operator_retry_classification,
    _operator_retry_reason,
    _refusal_code,
    _retained_retry_classification,
    _RetainedTrial,
    _retry_request_digest,
    stored_launch_runs,
)
from ge_api.services.run_groups import launch_record
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    RetryScheduleReason,
    SystemError,
    SystemErrorKind,
    classify_retry_outcome,
)

_RATE_LIMITED = {
    "failure_reason": "rate_limit",
    "failure_stage": "agent",
    "failure_retryable": True,
}
_GRADER_FAILED = {"retained_output_ref": "cas:out:job", "failure_stage": "grader"}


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
                "harbor_job_config": GRADING_CONFIG,
                "failure_stage": "agent",
                "source_agent_job_id": uuid4(),
            },
            True,
        ),
        ({"harbor_job_config": GRADING_CONFIG, "failure_stage": "agent"}, False),
    ],
)
def test_a_grader_failure_regrades_only_output_that_backs_one_slot(
    fields: dict[str, Any], regrades: bool
) -> None:
    """A multi-slot job records no slot-to-trial link, so only one agent's one attempt
    regrades; a grading replacement is one slot, and in-place output never is."""
    assert (
        _is_grader_regrade(failed_batch_run(**{**_GRADER_FAILED, **fields})) is regrades
    )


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
    source = failed_batch_run(**{**_GRADER_FAILED, **fields})

    assert _batch_grader_source(source) is reads_tree


@pytest.mark.parametrize(
    "fields",
    [
        {**_RATE_LIMITED, "failure_retryable": False},
        {**_RATE_LIMITED, "failure_reason": "made_up"},
    ],
    ids=["not-retryable", "unregistered"],
)
def test_a_retained_failure_retries_only_as_a_classified_registry_row(
    fields: dict[str, Any],
) -> None:
    """A non-retryable or unregistered retained failure is refused outright, never
    left pending as if its classification were still to come."""
    with pytest.raises(RunGroupRefused, match="no retained retryable") as refused:
        _retained_retry_classification(failed_batch_run(**fields))

    assert not isinstance(refused.value, RunGroupRetryPending)


def test_an_unclassified_retained_failure_waits_and_a_registry_row_retries() -> None:
    """A failure with no stored stage, reason or retryability is pending, and a
    retryable registry row retries under its own kind."""
    with pytest.raises(RunGroupRetryPending):
        _retained_retry_classification(failed_batch_run())

    classification = _retained_retry_classification(failed_batch_run(**_RATE_LIMITED))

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
    assert _operator_retry_classification(failed_batch_run(**fields)).reason is reason


_AWAITING = {"group_cancelled": False, "held": False, "is_current": True}


@pytest.mark.parametrize(
    ("decision", "fields", "flags", "state"),
    [
        (None, _RATE_LIMITED, {}, "pending"),
        ("scheduled", _RATE_LIMITED, {"held": True}, "evaluated"),
        (None, _RATE_LIMITED, {"held": True}, "not_applicable"),
        (None, _RATE_LIMITED, {"group_cancelled": True}, "not_applicable"),
        (None, _RATE_LIMITED, {"is_current": False}, "not_applicable"),
        (None, {**_RATE_LIMITED, "cancel_requested_at": NOW}, {}, "not_applicable"),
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
        _automatic_retry_state(
            execution, failed_batch_run(**fields), **{**_AWAITING, **flags}
        )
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
        ("refused", {**_RATE_LIMITED, "cancel_requested_at": NOW}, {}, None),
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
    group = RunGroup(cancel_requested_at=NOW if flags.get("group_cancelled") else None)
    execution = RunGroupAttemptExecution(automatic_retry_decision=decision)

    answer = _operator_retry_reason(
        execution,
        failed_batch_run(**fields),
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


def test_a_stored_launch_replays_without_the_fields_the_form_retired() -> None:
    """A launch kept before the form dropped a field still replays."""
    retired = _launch(max_spend_per_run_usd=5, continue_until_budget=True)
    group = RunGroup(submitted_by=OWNER, launch_request=retired)

    [run] = stored_launch_runs(group, [group], principal(OWNER))

    assert run.agents == ["nop"]


@pytest.mark.parametrize(
    ("launch", "refusal"),
    [
        (None, "before runs kept their launch"),
        ({"runs": {}}, "no longer fits the launch form"),
        (_launch(sandbox="docker"), "no longer fits the launch form"),
        ({"run": ["nop"]}, "no longer fits the launch form"),
    ],
    ids=["missing", "no-run", "retired-shape", "run-not-an-object"],
)
def test_a_missing_or_unreadable_stored_launch_is_refused_not_raised(
    launch: dict[str, Any] | None, refusal: str
) -> None:
    """A missing launch, or one the form no longer reads, is refused with its own
    reason, never raised as an error the caller cannot answer."""
    stale = RunGroup(submitted_by=OWNER, launch_request=launch)

    with pytest.raises(RunGroupRefused, match=refusal):
        stored_launch_runs(stale, [stale], principal(OWNER))


@pytest.mark.parametrize("package", [False, True], ids=["ordinary", "package"])
async def test_latest_version_is_offered_only_for_an_ordinary_launch(
    monkeypatch: pytest.MonkeyPatch, package: bool
) -> None:
    """A newer runnable task cannot inherit another version's package invocation."""
    old_id, new_id = uuid4(), uuid4()
    run = RunGroupLaunchRequest.model_validate(
        {
            "sandbox": {"provider": "gcpbatch"},
            **({"start_sh": {str(old_id): {}}} if package else {"agents": ["nop"]}),
        }
    )
    group = RunGroup(
        group_id=uuid4(),
        custom_benchmark_id=uuid4(),
        submitted_by=OWNER,
        launch_request=launch_record("all", run),
    )
    newer = Task(task_id=new_id, org="demo", name="fixture", version=2)
    monkeypatch.setattr(retries, "load_launchable", AsyncMock())
    monkeypatch.setattr(
        retries,
        "_runnable_newest_members",
        AsyncMock(return_value=([newer], {("demo", "fixture"): newer})),
    )
    session = AsyncMock()
    session.scalars.return_value = []

    offered = await retries.newer_version_task_ids(
        session, group, principal(OWNER), ran=[("demo", "fixture", 1)]
    )

    assert offered == ([] if package else [new_id])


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
            OWNER,
            None,
        ),
    ],
)
def test_only_the_submitter_replays_a_launch_bound_to_their_keys_or_drafts(
    run: dict[str, Any], sibling: dict[str, Any], user: str, forbidden: str | None
) -> None:
    """Credentials named in the launch or given to the run, and task drafts, are the
    submitter's alone; the submitter replays them freely."""
    group = RunGroup(submitted_by=OWNER, launch_request=_launch(**run), **sibling)

    if forbidden is None:
        assert len(stored_launch_runs(group, [group], principal(user))) == 1
    else:
        with pytest.raises(RunGroupForbidden, match=forbidden):
            stored_launch_runs(group, [group], principal(user))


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


_DIGEST = partial(
    _retry_request_digest,
    slot_id=UUID(int=1),
    classification=classify_retry_outcome(SystemError(SystemErrorKind.RATE_LIMIT)),
    max_retries=2,
)


def test_a_retry_request_digest_is_one_per_ceiling_however_it_is_written() -> None:
    """Equal ceilings written differently are one request, and an operator's (no
    ceiling) is another."""
    assert _DIGEST(spend_ceiling_usd=Decimal("1.0")) == _DIGEST(
        spend_ceiling_usd=Decimal("1.00")
    )
    assert _DIGEST(spend_ceiling_usd=None) != _DIGEST(spend_ceiling_usd=Decimal(1))


@pytest.mark.parametrize("ceiling", ["-1", "NaN", "Infinity"])
def test_a_retry_request_digest_refuses_a_negative_or_non_finite_ceiling(
    ceiling: str,
) -> None:
    """A negative or non-finite spend ceiling is refused before it is digested."""
    with pytest.raises(RunGroupRefused, match="finite and non-negative"):
        _DIGEST(spend_ceiling_usd=Decimal(ceiling))


@pytest.mark.parametrize(
    ("change", "blocked"),
    [
        ({}, False),
        ({"executions": 2}, True),
        ({"trial_count": 2}, True),
        ({"exception_type": "TaskImageBuildError"}, True),
        ({"exception_type": None}, True),
        ({"grade_status": "complete"}, True),
        ({"grade_status": "errored"}, False),
        ({"grade_status": None}, True),
        ({"setup_started": False}, True),
        ({"setup_started": None}, True),
        ({"has_work": True}, True),
        ({"has_work": None}, True),
    ],
)
def test_retry_requires_one_empty_image_setup_record(change, blocked):
    """A stored startup exception alone can recover without replacing work."""
    source = failed_batch_run(
        failure_reason="task_image_build_setup_failed",
        failure_stage="agent",
        failure_retryable=True,
    )
    evidence = _RetainedTrial(
        source.job_id, 1, 1, "TaskImageBuildSetupError", "withheld", True, False
    )
    assert evidence._replace(**change).blocks_retry(source) is blocked


@pytest.mark.parametrize(
    ("reason", "stage", "exception_type", "has_work"),
    [
        ("verifier_not_scored", "grader", None, True),
        ("agent_environment_error", "agent", "NonZeroAgentExitCodeError", True),
        ("rate_limit", "agent", "ApiRateLimitError", False),
        ("task_image_build_setup_failed", "agent", None, True),
    ],
    ids=["judge-refused", "agent-exit", "rate-limit", "graded-under-setup-reason"],
)
def test_an_errored_trial_that_is_no_empty_setup_error_is_not_retried(
    reason, stage, exception_type, has_work
):
    """An `errored` grade alone never allows the image setup retry."""
    source = failed_batch_run(
        failure_reason=reason, failure_stage=stage, failure_retryable=True
    )
    evidence = _RetainedTrial(
        source.job_id, 1, 1, exception_type, "errored", True, has_work
    )
    assert evidence.blocks_retry(source)


@pytest.mark.parametrize(
    "change",
    [
        {"failure_reason": "task_image_build_failed"},
        {"failure_reason": "rate_limit"},
        {"failure_stage": "grader"},
        {"failure_retryable": False},
        {"retry_of_trial_id": UUID(int=1)},
        {"source_agent_job_id": UUID(int=2)},
        {"harbor_job_config": GRADING_CONFIG},
    ],
)
def test_a_retained_setup_error_never_replays_a_regrade_or_other_failure(change):
    """Only the original agent startup qualifies for the extra exception."""
    source = failed_batch_run(
        **{
            "failure_reason": "task_image_build_setup_failed",
            "failure_stage": "agent",
            "failure_retryable": True,
            **change,
        }
    )
    evidence = _RetainedTrial(
        source.job_id, 1, 1, "TaskImageBuildSetupError", "withheld", True, False
    )
    assert evidence.blocks_retry(source)


def test_a_provider_outage_keeps_its_existing_one_slot_retry():
    """A provider failure can still follow an agent call on one slot."""
    source = failed_batch_run(
        failure_reason="provider_unavailable",
        failure_stage="agent",
        failure_retryable=True,
    )
    evidence = _RetainedTrial(
        source.job_id, 1, 1, "APIConnectionError", "withheld", True, True
    )
    assert not evidence.blocks_retry(source)
    assert evidence._replace(executions=2).blocks_retry(source)
