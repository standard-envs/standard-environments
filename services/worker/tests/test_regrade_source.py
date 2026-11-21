"""Source-agent evidence for grading replacements."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_job_submission import FakeRunner, _harbor_job_with_trials, make_service
from test_job_submission import ingested_task as ingested_task

from ge_api.db.tables import Trial
from ge_core.ports.runner import RunHandle, RunStatus


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("succeeded", "scored"),
        ("failed", "errored"),
        ("unknown", "errored"),
        ("forged", "errored"),
        ("contradictory", "errored"),
        ("awaiting-grade", "errored"),
    ],
)
async def test_cas_regrade_ingest_uses_recorded_source_outcome(
    session, users, ingested_task, bundle_storage, tmp_path, outcome, expected
) -> None:
    """Only a proven successful source can contribute its replacement grade."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "provenance", storage=bundle_storage
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [])
    if outcome == "awaiting-grade":
        source.environment = "gcpbatch"
    source.status = RunStatus.FAILED
    await session.flush()
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    if outcome == "awaiting-grade":
        job.environment = "gcpbatch"
    job.source_agent_job_id = source.job_id
    job.source_agent_provenance = {
        "outcome": (
            "succeeded"
            if outcome in {"forged", "contradictory"}
            else "unknown"
            if outcome == "awaiting-grade"
            else outcome
        ),
        "trial_id": "forged" if outcome == "forged" else str(uuid4()),
    }
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    await session.flush()
    await ingest_trial_result(
        session,
        {
            "id": str(trial.trial_id),
            "trial_name": trial.trial_name,
            "task_name": trial.task_name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {"n_input_tokens": 10},
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        job_id=job.job_id,
        submitted_by="dev-contributor",
        _evidence=_TrialEvidence(
            authority="invalid" if outcome == "awaiting-grade" else "legacy_unverified",
            reason="batch_regrade_agent_elsewhere"
            if outcome == "awaiting-grade"
            else None,
            agent_record=(
                {"exception_info": {"exception_type": "AgentAuthenticationError"}}
                if outcome == "contradictory"
                else None
            ),
        ),
    )
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None and reward.status == expected
    if expected == "errored":
        assert reward.kind == "agent_failed"


@pytest.mark.parametrize("source_case", ["failed", "missing", "verified"])
async def test_nested_cas_regrade_ingest_checks_the_original_agent(
    session, users, ingested_task, bundle_storage, tmp_path, source_case
) -> None:
    """A nested replacement cannot score without a verified original agent."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "nested-cas", storage=bundle_storage
    )
    source_payload = {"agent_result": {"n_input_tokens": 10}}
    if source_case == "failed":
        source_payload["_ge_attempt_failure"] = {
            "phase": "agent",
            "code": "agent_environment_error",
            "message": "source failed",
            "retryable": False,
        }
    source = await _harbor_job_with_trials(
        session,
        ingested_task,
        service,
        [] if source_case == "missing" else [source_payload],
    )
    source.status = RunStatus.FAILED
    await session.flush()
    first = await _harbor_job_with_trials(
        session, ingested_task, service, [{"agent_result": {"n_input_tokens": 10}}]
    )
    first.source_agent_job_id = source.job_id
    first.status = RunStatus.FAILED
    await session.flush()
    root = await session.scalar(sa.select(Trial).where(Trial.job_id == first.job_id))
    nested = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    nested.source_agent_job_id = source.job_id
    nested.retry_of_trial_id = root.trial_id
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == nested.job_id))
    await session.flush()
    await ingest_trial_result(
        session,
        {
            "id": str(trial.trial_id),
            "trial_name": trial.trial_name,
            "task_name": trial.task_name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {"n_input_tokens": 10},
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        job_id=nested.job_id,
        submitted_by="dev-contributor",
        _evidence=_TrialEvidence(),
    )
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None
    assert reward.status == ("scored" if source_case == "verified" else "errored")
    if source_case != "verified":
        assert reward.kind == "agent_failed"


async def test_regrade_never_counts_a_stored_failed_source_agent(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A verifier cannot turn a recorded source-agent failure into a score."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result
    from ge_api.services.trial_policy import counted_trial

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "failed-source",
        storage=bundle_storage,
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    source.status = RunStatus.FAILED
    root = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    root.harbor_payload = {
        "agent_result": {"completed": True},
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "phase": "agent",
            "code": "agent_environment_error",
            "message": "source failed",
            "retryable": False,
        },
    }
    await session.flush()
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    job.retry_of_trial_id = root.trial_id
    job.source_agent_job_id = source.job_id
    await session.flush()
    await ingest_trial_result(
        session,
        {
            "id": str(trial.trial_id),
            "trial_name": trial.trial_name,
            "task_name": trial.task_name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {
                "n_input_tokens": 100,
                "n_cache_tokens": 0,
                "n_output_tokens": 10,
            },
            "agent_execution": {"finished_at": "2026-11-20T06:00:30Z"},
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        job_id=job.job_id,
        submitted_by="dev-contributor",
        _evidence=_TrialEvidence(agent_record=None),
    )
    await session.refresh(trial)
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None and (reward.status, reward.kind) == (
        "errored",
        "agent_failed",
    )
    assert trial.harbor_payload["_ge_attempt_failure"]["phase"] == "agent"
    assert not await session.scalar(
        sa.select(counted_trial(Trial)).where(Trial.trial_id == trial.trial_id)
    )


@pytest.mark.parametrize(
    ("environment", "source_case", "lineage"),
    [
        ("docker", "stored", "trial"),
        ("gke", "stored", "trial"),
        ("gcpbatch", "stored", "trial"),
        ("gcpbatch", "stored", "source-only"),
        ("gcpbatch", "markerless", "source-only"),
        ("gcpbatch", "unknown", "source-only"),
        ("gcpbatch", "unknown-empty", "source-only"),
        ("gcpbatch", "zero-multi", "source-only"),
        ("gcpbatch", "exception", "trial"),
        ("gcpbatch", "zero-calls", "trial"),
        ("gcpbatch", "step", "trial"),
    ],
)
async def test_regrade_never_counts_a_failed_source_agent(
    session,
    users,
    ingested_task,
    bundle_storage,
    tmp_path,
    environment,
    source_case,
    lineage,
) -> None:
    """A successful verifier cannot turn a failed source agent into a score."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result
    from ge_api.services.trial_policy import counted_trial

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "failed-source",
        storage=bundle_storage,
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    source.status = RunStatus.FAILED
    root = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    if source_case == "stored":
        root.harbor_payload = {
            "agent_result": {"completed": True},
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_environment_error",
                "message": "source failed",
                "retryable": False,
            },
        }
    elif source_case == "markerless":
        root.harbor_payload = {
            "agent_result": {"completed": True},
            "exception_info": {"exception_type": "AgentAuthenticationError"},
        }
    await session.flush()
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    job.environment = environment
    job.retry_of_trial_id = root.trial_id if lineage == "trial" else None
    job.source_agent_job_id = source.job_id
    if source_case.startswith("unknown") or source_case == "zero-multi":
        await session.delete(root)
    await session.flush()
    agent_record = None
    if source_case == "unknown-empty":
        agent_record = {"agent_result": None}
    elif source_case == "exception":
        agent_record = {
            "agent_result": {"completed": True},
            "exception_info": {
                "exception_type": "RuntimeError",
                "exception_message": "source failed",
            },
        }
    elif source_case == "zero-calls":
        agent_record = {
            "agent_result": {
                "n_input_tokens": 0,
                "n_cache_tokens": 0,
                "n_output_tokens": 0,
            },
            "agent_execution": {"finished_at": "2026-11-20T06:00:00Z"},
        }
    elif source_case == "zero-multi":
        agent_record = {
            "step_results": [
                {
                    "step_name": "reviewer",
                    "agent_result": {
                        "n_input_tokens": 0,
                        "n_cache_tokens": 0,
                        "n_output_tokens": 0,
                    },
                    "agent_execution": {"finished_at": "2026-11-20T06:00:00Z"},
                }
            ]
        }
    elif source_case == "step":
        agent_record = {
            "step_results": [
                {
                    "step_name": "shared",
                    "agent_result": {"completed": True},
                    "exception_info": {
                        "exception_type": "RuntimeError",
                        "exception_message": "source failed",
                    },
                }
            ]
        }
    result = {
        "id": str(trial.trial_id),
        "trial_name": trial.trial_name,
        "task_name": trial.task_name,
        "started_at": "2026-11-20T06:00:00Z",
        "finished_at": "2026-11-20T06:01:00Z",
        "agent_result": {
            "n_input_tokens": 100,
            "n_cache_tokens": 0,
            "n_output_tokens": 10,
        },
        "agent_execution": {"finished_at": "2026-11-20T06:00:30Z"},
        "exception_info": None,
        "verifier_result": {"rewards": {"reward": 1.0}},
    }
    await ingest_trial_result(
        session,
        result,
        job_id=job.job_id,
        submitted_by="dev-contributor",
        _evidence=_TrialEvidence(agent_record=agent_record),
    )
    await session.refresh(trial)
    assert trial.harbor_payload["_ge_attempt_failure"]["phase"] == "agent"
    if source_case.startswith("unknown") or source_case == "markerless":
        assert trial.harbor_payload["_ge_attempt_failure"]["message"] == (
            "retained source agent outcome is unavailable; grade withheld"
        )
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None and (reward.status, reward.kind) == (
        "errored",
        "agent_failed",
    )
    if source_case.startswith("unknown") or source_case == "markerless":
        assert reward.error == (
            "retained source agent outcome is unavailable; grade withheld"
        )
    assert not await session.scalar(
        sa.select(counted_trial(Trial)).where(Trial.trial_id == trial.trial_id)
    )
    current = await service._demote_failed_attempts(
        session, job, RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)
    )
    assert current.status is RunStatus.FAILED
    await service._record_terminal_failure(session, job, current, demoted=True)
    assert job.failure_stage == "grader"


@pytest.mark.parametrize(
    "source_kind", ["trial", "agent-record", "multi-step-record", "multi-step-trusted"]
)
async def test_source_only_regrade_counts_a_verified_agent(
    session, users, ingested_task, bundle_storage, tmp_path, source_kind
) -> None:
    """A verified source agent's successful replacement remains scored."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result
    from ge_api.services.trial_policy import counted_trial

    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "verified", storage=bundle_storage
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    source.status = RunStatus.FAILED
    root = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    if source_kind == "trial":
        root.harbor_payload = {"agent_result": {"n_input_tokens": 10}}
    else:
        await session.delete(root)
    await session.flush()
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    job.source_agent_job_id = source.job_id
    await session.flush()
    agent_record = None
    if source_kind == "agent-record":
        agent_record = {"agent_result": {"n_input_tokens": 10}}
    elif source_kind in ("multi-step-record", "multi-step-trusted"):
        agent_record = {
            "step_results": [
                {
                    "step_name": "reviewer",
                    "agent_result": {
                        "n_input_tokens": 0
                        if source_kind == "multi-step-trusted"
                        else 10,
                        "n_cache_tokens": 0,
                        "n_output_tokens": 0,
                    },
                    "agent_execution": {"finished_at": "2026-11-20T06:00:00Z"},
                }
            ]
        }
    await ingest_trial_result(
        session,
        {
            "id": str(trial.trial_id),
            "trial_name": trial.trial_name,
            "task_name": trial.task_name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {"n_input_tokens": 10},
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        job_id=job.job_id,
        submitted_by="dev-contributor",
        _evidence=_TrialEvidence(
            agent_record=agent_record,
            # A Batch tree's agent record comes with that trial's lock.json.
            agent_lock_digest=ingested_task.digest if agent_record else None,
            agent_model_calls=1 if source_kind == "multi-step-trusted" else None,
            agent_model_calls_trusted=source_kind == "multi-step-trusted",
        ),
    )
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None and reward.status == "scored"
    assert await session.scalar(
        sa.select(counted_trial(Trial)).where(Trial.trial_id == trial.trial_id)
    )


@pytest.mark.parametrize("environment", ["docker", "gke", "gcpbatch"])
@pytest.mark.parametrize("lineage", ["both", "trial-only", "source-only"])
async def test_grading_replacement_step_failure_is_ingested_and_demoted_as_grader(
    session, users, ingested_task, bundle_storage, tmp_path, environment, lineage
) -> None:
    """A grading replacement's step exception is a grading failure."""
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "regrade-step",
        storage=bundle_storage,
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    source.status = RunStatus.FAILED
    root = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    root.harbor_payload = {"agent_result": {"n_input_tokens": 10}}
    await session.flush()
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    job.environment = environment
    job.source_agent_job_id = source.job_id if lineage != "trial-only" else None
    job.retry_of_trial_id = root.trial_id if lineage != "source-only" else None
    await session.flush()
    result = {
        "id": str(trial.trial_id),
        "trial_name": trial.trial_name,
        "task_name": trial.task_name,
        "started_at": "2026-11-20T06:00:00Z",
        "finished_at": "2026-11-20T06:01:00Z",
        "agent_result": None,
        "exception_info": None,
        "step_results": [
            {
                "step_name": "shared",
                "exception_info": {
                    "exception_type": "ValueError",
                    "exception_message": "network_mode='allowlist'",
                },
                "verifier_result": None,
            }
        ],
    }
    await ingest_trial_result(
        session,
        result,
        job_id=job.job_id,
        submitted_by="dev-contributor",
        _evidence=_TrialEvidence(
            agent_record={
                "step_results": [
                    {
                        "step_name": "validator",
                        "exception_info": {
                            "exception_type": "VerifierTimeoutError",
                            "exception_message": "old grader timed out",
                        },
                    }
                ]
            },
            # A Batch tree's agent record comes with that trial's lock.json.
            agent_lock_digest=ingested_task.digest,
        ),
    )
    await session.refresh(trial)
    failure = trial.harbor_payload["_ge_attempt_failure"]
    assert (failure["phase"], failure["code"]) == ("verifier", "grader_exception")
    assert "network_mode='allowlist'" in failure["message"]
    current = await service._demote_failed_attempts(
        session, job, RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)
    )
    await service._record_terminal_failure(session, job, current, demoted=True)
    assert (job.failure_stage, job.failure_reason) == ("grader", "grader_exception")


@pytest.mark.parametrize("environment", ["docker", "gke", "gcpbatch"])
@pytest.mark.parametrize("lineage", ["both", "trial-only", "source-only"])
async def test_grading_replacement_runner_failure_stays_grader(
    session, users, ingested_task, bundle_storage, tmp_path, environment, lineage
) -> None:
    """A replacement's direct runner failure is grader-stage on every lane."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "regrade-runner",
        storage=bundle_storage,
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    source.status = RunStatus.FAILED
    root = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    await session.flush()
    job = await _harbor_job_with_trials(session, ingested_task, service, [])
    job.environment = environment
    job.retry_of_trial_id = root.trial_id if lineage != "source-only" else None
    job.source_agent_job_id = source.job_id if lineage != "trial-only" else None
    current = RunHandle(
        job_id=job.job_id,
        status=RunStatus.FAILED,
        failure_stage="agent",
        failure_reason="runner_transport",
        failure_retryable=True,
    )
    await service._record_terminal_failure(session, job, current)
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (
        "grader",
        "runner_transport",
        False,
    )


@pytest.mark.parametrize(
    ("source_case", "expected"),
    [
        ("unattested", "scored"),
        ("missing", "errored"),
        ("failed", "errored"),
        ("batch-no-source", "errored"),
    ],
)
async def test_unknown_source_follows_legacy_ingestion(
    session, users, ingested_task, bundle_storage, tmp_path, source_case, expected
) -> None:
    """Absent and unknown provenance classify the same original source alike."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "parity", storage=bundle_storage
    )
    source = await _harbor_job_with_trials(
        session,
        ingested_task,
        service,
        [] if source_case in {"missing", "batch-no-source"} else [{}],
    )
    if source_case == "batch-no-source":
        source.environment = "gcpbatch"
    source_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    if source_trial is not None:
        payload = {
            "id": str(source_trial.trial_id),
            "trial_name": source_trial.trial_name,
            "task_name": source_trial.task_name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {"n_input_tokens": 10},
        }
        if source_case == "failed":
            payload["exception_info"] = {"exception_type": "AgentAuthenticationError"}
        await ingest_trial_result(
            session,
            payload,
            job_id=source.job_id,
            submitted_by="dev-contributor",
            _evidence=_TrialEvidence(
                authority="invalid", reason="verifier_isolation_unproven"
            ),
        )
    source.status = RunStatus.FAILED
    await session.flush()
    observed = []
    for provenance in (
        None,
        {"outcome": "unknown", "trial_id": None},
        {"outcome": "unknown", "trial_id": str(uuid4())},
    ):
        job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
        if source_case == "batch-no-source":
            job.environment = "gcpbatch"
        trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
        job.source_agent_job_id = source.job_id
        job.source_agent_provenance = provenance
        await session.flush()
        await ingest_trial_result(
            session,
            {
                "id": str(trial.trial_id),
                "trial_name": trial.trial_name,
                "task_name": trial.task_name,
                "started_at": "2026-11-20T06:00:00Z",
                "finished_at": "2026-11-20T06:01:00Z",
                "agent_result": {"n_input_tokens": 10},
                "verifier_result": {"rewards": {"reward": 1.0}},
            },
            job_id=job.job_id,
            submitted_by="dev-contributor",
            _evidence=_TrialEvidence(
                authority="invalid",
                reason=(
                    "batch_regrade_agent_elsewhere"
                    if source_case == "batch-no-source"
                    else "verifier_isolation_unproven"
                ),
            ),
        )
        reward = await session.scalar(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
        observed.append((reward.status, reward.kind))
        job.status = RunStatus.FAILED
        await session.flush()
    assert observed[0] == observed[1] == observed[2]
    assert observed[0][0] == expected


@pytest.mark.parametrize("source_trial", [False, True], ids=["no-trial", "trial"])
@pytest.mark.parametrize(
    ("lock_task", "expected"),
    [
        ("source", "scored"),
        ("other", "errored"),
        ("sourceless", "errored"),
        ("missing", "errored"),
        ("malformed", "errored"),
        ("unreadable", "errored"),
        ("verified", "scored"),
        ("verified-lock", "scored"),
        ("verified-failed", "errored"),
    ],
)
async def test_unknown_source_only_regrade_checks_the_retained_task(
    session,
    users,
    ingested_task,
    tmp_path,
    monkeypatch,
    lock_task,
    expected,
    source_trial,
) -> None:
    """An unreadable retained answer or lock, or a lock missing, malformed or naming
    another task, scores only if the request verified it and its source later recorded
    no agent failure."""
    import json
    from pathlib import Path

    from test_ingest import RECOVERY, _shipped_batch_job

    from ge_api.db.tables import Job, JobSubmission, TrialReward
    from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY
    from ge_core.models.market import CredentialSource
    from ge_worker.ingest import ingest_job_result

    source = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.FAILED,
        environment="gcpbatch",
        # A source with no task cannot show which task its answer was to.
        task_id=None if lock_task == "sourceless" else ingested_task.task_id,
        harbor_job_config={"jobs": []},
    )
    session.add(source)
    await session.flush()
    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        task_id=ingested_task.task_id,
        harbor_job_config={"jobs": []},
        source_agent_job_id=source.job_id,
        source_agent_provenance={"outcome": "unknown", "trial_id": None},
    )
    session.add(job)
    await session.flush()
    other = "sha256:" + "f" * 64
    # The grader may run a later task version; only the agent's lock must match.
    graded, _ = _shipped_batch_job(
        tmp_path / "vm",
        job.job_id,
        task_digest=other if lock_task == "source" else ingested_task.digest,
        agent_task_digest=other if lock_task == "other" else ingested_task.digest,
        regrade_source=source.job_id,
        agent_lock={"missing": "", "malformed": "[]"}.get(lock_task),
    )
    lock = json.loads(next(graded.glob("*/lock.json")).read_text())
    retained = lock["source_trial"]["trial_id"]
    stored = uuid4()
    if source_trial or lock_task == "verified-failed":
        # A source trial that recorded its agent's answer, as ingested Batch runs do.
        payload: dict[str, object] = {"agent_result": {"n_input_tokens": 10}}
        if lock_task == "verified-failed":
            payload[ATTEMPT_FAILURE_KEY] = {
                "phase": "agent",
                "code": "agent_no_model_calls",
            }
            if not source_trial:
                # Stored after the request, a Batch grader trial names the retained one.
                payload["config"] = {"source_trial": {"trial_id": retained}}
        session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
        session.add(
            Trial(
                trial_id=stored,
                job_id=source.job_id,
                trial_name="source-trial",
                task_name=ingested_task.name,
                agent_name="nop",
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload=payload,
            )
        )
    if lock_task.startswith("verified"):
        # The request verified the stored trial if any, otherwise the retained one.
        job.source_agent_provenance = {
            "outcome": "succeeded",
            "trial_id": str(stored) if source_trial else retained,
        }
    await session.flush()
    dropped_file = {
        "unreadable": "result.json",
        "verified": "result.json",
        "verified-lock": "lock.json",
    }.get(lock_task)
    if dropped_file is not None:
        real = Path.read_text

        def dropped(self, *args, **kwargs):
            """Fail a source agent file's read as a dropped storage link does."""
            if self.name == dropped_file and str(source.job_id) in self.parts:
                raise ConnectionError("tree store connection dropped")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", dropped)
    document = json.loads((RECOVERY / "result.json").read_text())
    await ingest_job_result(session, job.job_id, document, output_dir=graded)

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    statuses = set(
        await session.scalars(
            sa.select(TrialReward.status).where(TrialReward.trial_id == trial.trial_id)
        )
    )
    assert statuses == {expected}


async def test_a_corpus_import_of_an_unknown_source_regrade_reads_its_agent_lock(
    session, users, ingested_task, tmp_path
) -> None:
    """Importing a regrade's Batch tree as a local corpus into its job checks the agent
    lock as worker ingest does, so an answer to the source's task scores."""
    import json
    from uuid import UUID

    from test_ingest import _shipped_batch_job

    from ge_api.db.tables import Job, JobSubmission, TrialReward
    from ge_api.services.ingest import ingest_job
    from ge_core.ports.identity import Principal, Role

    source = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.FAILED,
        environment="gcpbatch",
        task_id=ingested_task.task_id,
        harbor_job_config={"jobs": []},
    )
    session.add(source)
    await session.flush()
    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        task_id=ingested_task.task_id,
        harbor_job_config={"jobs": []},
        source_agent_job_id=source.job_id,
        source_agent_provenance={"outcome": "unknown", "trial_id": None},
    )
    session.add(job)
    await session.flush()
    graded, _ = _shipped_batch_job(
        tmp_path / "vm",
        job.job_id,
        task_digest="sha256:" + "f" * 64,
        agent_task_digest=ingested_task.digest,
        regrade_source=source.job_id,
    )
    harbor_job_id = UUID(json.loads((graded / "result.json").read_text())["id"])
    # The job row an earlier ingest wrote, which the import matches by Harbor's id.
    session.add(
        Job(
            job_id=job.job_id,
            harbor_job_id=harbor_job_id,
            harbor_payload={},
            n_total_trials=1,
        )
    )
    await session.flush()

    principal = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    await ingest_job(session, object(), principal, graded)

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    statuses = set(
        await session.scalars(
            sa.select(TrialReward.status).where(TrialReward.trial_id == trial.trial_id)
        )
    )
    assert statuses == {"scored"}


async def test_a_source_only_regrade_reports_its_source_agents_window_and_usage(
    session, users, ingested_task, tmp_path
) -> None:
    """A Batch regrade-only job reads the agent trial its source archived, so the stored
    trial carries that run's window and token usage instead of the grading's."""
    import json
    from datetime import UTC, datetime

    from test_ingest import RECOVERY, _shipped_batch_job

    from ge_api.db.tables import JobSubmission
    from ge_worker.ingest import ingest_job_result

    source = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.FAILED,
        environment="gcpbatch",
        task_id=ingested_task.task_id,
        harbor_job_config={"jobs": []},
    )
    session.add(source)
    await session.flush()
    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        task_id=ingested_task.task_id,
        harbor_job_config={"jobs": []},
        source_agent_job_id=source.job_id,
        source_agent_provenance={"outcome": "unknown", "trial_id": None},
    )
    session.add(job)
    await session.flush()
    agent_run = {
        "started_at": "2026-01-02T03:04:05Z",
        "finished_at": "2026-01-02T03:14:05Z",
        "agent_result": {
            "n_input_tokens": 987654,
            "n_cache_tokens": 0,
            "n_output_tokens": 321,
            "cost_usd": None,
        },
    }
    graded, _ = _shipped_batch_job(
        tmp_path / "vm",
        job.job_id,
        task_digest=ingested_task.digest,
        regrade_source=source.job_id,
        agent_result=agent_run,
    )
    document = json.loads((RECOVERY / "result.json").read_text())
    await ingest_job_result(session, job.job_id, document, output_dir=graded)

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    assert trial.started_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert trial.n_input_tokens == 987654
