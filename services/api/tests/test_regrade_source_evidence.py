"""Reading a Batch source's retained agent evidence for its regrades: one tree read,
storage outages against missing or malformed files, and failures stored later."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_regrade_source_provenance import (  # noqa: F401 (fixture)
    batch_source_case,
    source_bundle,
)
from test_run_groups_api_regrade import _fail, _keep_trial, _regrade

from ge_api.db.tables import JobSubmission, RunnerHandle


async def test_automatic_batch_retry_records_the_verified_source_outcome(
    session,
    bundle_storage,
    batch_source_case,  # noqa: F811
    monkeypatch,
) -> None:
    """The worker's automatic retry of a no-Trial Batch source stores its verified
    agent outcome from a single tree read."""
    from ge_api.services import regrade
    from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
    from ge_api.testing import worker_sessions

    _, source, _, trial_id, _, _ = batch_source_case
    # A retryable grader capacity failure, the kind the automatic retry picks up.
    source.failure_retryable = True
    await session.flush()
    real = regrade.load_phase_tree
    reads = []

    async def counted(job_id, *args, **kwargs):
        """Count the real tree reads."""
        reads.append(job_id)
        return await real(job_id, *args, **kwargs)

    monkeypatch.setattr(regrade, "load_phase_tree", counted)
    async with worker_sessions(session)() as worker:
        result = await schedule_automatic_run_group_retries(
            worker,
            now=datetime.now(UTC),
            limit=1,
            source_job_ids=[source.job_id],
            storage=bundle_storage,
        )
        await worker.commit()
    assert result.created == 1
    replacement = await session.scalar(
        sa.select(JobSubmission).where(
            JobSubmission.source_agent_job_id == source.job_id
        )
    )
    assert replacement is not None
    assert replacement.source_agent_provenance == {
        "outcome": "succeeded",
        "trial_id": str(trial_id),
    }
    assert reads == [source.job_id]


async def test_source_state_names_the_fields_the_tree_read_takes(
    session,
    batch_source_case,  # noqa: F811
) -> None:
    """The pre-lock tree read takes the source's ref, task digest and handle by name,
    so adding a compared field cannot hand it another field's value."""
    from ge_api.services.run_group_retries import _source_provenance_state

    _, source, task, _, _, handle = batch_source_case
    state = await _source_provenance_state(session, source)
    assert state.retained_output_ref == source.retained_output_ref
    assert state.task_digest == task.digest
    assert state.handle == ("gcpbatch", handle.model_dump_json())


@pytest.mark.parametrize("name", ["lock.json", "result.json"])
async def test_transient_attestation_read_outage_returns_retryable_error(
    client,
    session,
    monkeypatch,
    batch_source_case,  # noqa: F811
    bundle_storage,
    name,
) -> None:
    """A fetch outage on the retained trial's lock or result reports the retryable 503
    and stores no replacement, instead of recording an unknown outcome."""
    from ge_core.task_tree import ManifestPath

    group_id, source, *_ = batch_source_case
    real = ManifestPath.read_bytes

    def outage(self):
        """Fail the trial file's lazy fetch as a dropped storage connection does."""
        if self.name == name and self.parent.parent.name == str(source.job_id):
            raise ConnectionError("source store connection dropped")
        return real(self)

    def is_transient(_self, exc):
        """Classify the dropped connection as transient, as the GCS adapter does."""
        return isinstance(exc, ConnectionError)

    monkeypatch.setattr(ManifestPath, "read_bytes", outage)
    monkeypatch.setattr(type(bundle_storage), "is_transient", is_transient)
    response = await _regrade(client, group_id, f"{name}-read-outage")
    assert response.status_code == 503, response.text
    assert (
        await session.scalar(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.source_agent_job_id == source.job_id
            )
        )
        is None
    )


def test_a_lock_read_outage_propagates_instead_of_reading_as_absent(
    tmp_path,
) -> None:
    """Only a missing, malformed or non-object lock reads as no digest; any other read
    error propagates, so ingest retries instead of storing an errored grade."""
    from ge_api.services.results import _read_lock_digest

    class Dropped(type(tmp_path)):
        """A tree path whose reads fail as a dropped storage connection does."""

        def read_text(self, *args, **kwargs):
            """Fail the read."""
            raise ConnectionError("tree store connection dropped")

    lock = tmp_path / "lock.json"
    assert _read_lock_digest(lock) is None
    for malformed in ("{", "[]", "null", '{"task": []}'):
        lock.write_text(malformed)
        assert _read_lock_digest(lock) is None, malformed
    digest = "sha256:" + "a" * 64
    lock.write_text(json.dumps({"task": {"digest": digest}}))
    assert _read_lock_digest(lock) == digest
    with pytest.raises(ConnectionError):
        _read_lock_digest(Dropped(lock))


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("lock.json", None),
        ("lock.json", "{"),
        ("lock.json", "[]"),
        ("result.json", "{"),
        ("result.json", "[]"),
    ],
    ids=[
        "missing-lock",
        "malformed-lock",
        "list-lock",
        "malformed-result",
        "list-result",
    ],
)
async def test_a_missing_or_malformed_retained_file_reads_as_unknown(
    client,
    session,
    bundle_storage,
    batch_source_case,  # noqa: F811
    name,
    text,
) -> None:
    """A retained trial file that is missing, not JSON or not an object records an
    unknown outcome and still regrades, where a storage outage answers 503."""
    from ge_api.services.regrade import source_agent_provenance

    group_id, source, _, _, phase_dir, handle = batch_source_case
    trial_dir = next(
        (phase_dir / "jobs" / str(source.job_id)).glob("*/result.json")
    ).parent
    if text is None:
        (trial_dir / name).unlink()
    else:
        (trial_dir / name).write_text(text)
    digest = (await bundle_storage.put_dir_layered(phase_dir)).digest
    source.retained_output_ref = f"cas:{digest}:{source.job_id}"
    handle.agent.output_digest = digest
    handle_row = await session.get(RunnerHandle, source.job_id)
    handle_row.handle = handle.model_dump_json()
    await session.flush()

    evidence = await source_agent_provenance(session, source, bundle_storage)

    assert evidence == {"outcome": "unknown", "trial_id": None}
    response = await _regrade(client, group_id, f"retained-{name}-{text}")
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text


async def test_backfilled_source_failure_errors_a_replacement_graded_earlier(
    client,
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """When the backfill stores a source failure after a replacement was graded, the
    same write errors that replacement's score."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.attempt_outcome_backfill import fail_stored_attempt
    from ge_api.services.results import _TrialEvidence, ingest_trial_result
    from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, AttemptFailure

    group_id, source, task, source_trial_id, _, _ = batch_source_case
    created = await _regrade(client, group_id, "graded-before-backfill")
    assert created.status_code == 202, created.text
    assert created.json()["created_count"] == 1, created.text
    replacement = await session.get(
        JobSubmission, UUID(created.json()["replacement_job_ids"][0])
    )
    _fail(replacement, stage="grader", reason="grader_transport")
    graded = await _keep_trial(session, replacement, task, tmp_path, bundle_storage)
    await session.flush()
    await ingest_trial_result(
        session,
        {
            "id": str(graded.trial_id),
            "trial_name": graded.trial_name,
            "task_name": graded.task_name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {"n_input_tokens": 10},
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        job_id=replacement.job_id,
        submitted_by=USER,
        _evidence=_TrialEvidence(
            authority="invalid", reason="batch_regrade_agent_elsewhere"
        ),
    )

    async def statuses() -> set[str]:
        """The replacement trial's reward statuses."""
        return set(
            await session.scalars(
                sa.select(TrialReward.status).where(
                    TrialReward.trial_id == graded.trial_id
                )
            )
        )

    assert await statuses() == {"scored"}
    # The source's Batch grader trial, linked to the agent trial the provenance names.
    original = await _keep_trial(session, source, task, tmp_path, bundle_storage)
    original.harbor_payload = {
        **original.harbor_payload,
        "config": {
            "source_trial": {
                "action": "regrade",
                "type": "local",
                "trial_id": str(source_trial_id),
                "path": "agent-source/trial",
            }
        },
    }
    await session.flush()
    await fail_stored_attempt(
        session,
        original,
        AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "failed", False),
    )
    await session.flush()
    assert await statuses() == {"errored"}


def test_a_multi_trial_sources_gateway_usage_proves_nothing() -> None:
    """The gateway logs per job key, so only a job that ran exactly one trial can own
    the calls that prove its agent ran."""
    from ge_api.services.regrade import source_agent_requests

    payload = {
        "_ge_gateway_usage": {"requests": 3, "failed_requests": 1, "scope": "job"}
    }

    assert source_agent_requests(payload, 1) == 2
    assert source_agent_requests(payload, 2) is None
    assert source_agent_requests(payload, None) is None


def test_a_single_trial_from_a_multi_trial_job_proves_nothing() -> None:
    """A one-element payload list is not proof of a one-trial job: only the caller's
    trial count admits a zero-counter source."""
    from ge_api.services.regrade import source_agent_trial_failure
    from ge_core.harbor.regrade_policy import SOURCE_AGENT_OUTCOME_UNKNOWN

    payload = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 3, "failed_requests": 1, "scope": "job"},
    }

    failure = source_agent_trial_failure([payload])

    assert failure is not None and failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN
    assert source_agent_trial_failure([payload], gateway_requests=2) is None


async def test_a_one_trial_root_with_answered_calls_resolves_as_a_success(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """An original zero-counter trial whose job ran one trial and whose gateway
    answered calls has no source failure; a second trial makes the calls shared."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.services.regrade import resolve_regrade_roots

    _, source, task, _, _, _ = batch_source_case
    trial = await _keep_trial(session, source, task, tmp_path, bundle_storage)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 2, "failed_requests": 0, "scope": "job"},
    }
    await session.flush()

    roots = await resolve_regrade_roots(session, [trial])

    assert roots[trial.trial_id].source_failure is None


async def test_a_judge_on_the_agents_gateway_withholds_the_source_proof(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """A job whose judge calls the agent's own gateway mixes judge traffic into the
    job-scoped usage, so its trial count proves nothing."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.db.tables.gateway_routes import JobGatewayRoute
    from ge_api.services.regrade import source_job_trial_counts

    _, source, task, _, _, _ = batch_source_case
    await _keep_trial(session, source, task, tmp_path, bundle_storage)
    await session.flush()
    assert source.job_id in await source_job_trial_counts(session, [source.job_id])

    session.add(
        JobGatewayRoute(
            job_id=source.job_id,
            gateway_id="https://gateway.example",
            key_alias=str(source.job_id),
            model="openai/gpt-5",
            secret_ref=f"secret://gateway/{source.job_id}",
            judge_model="openai/sh-0a1b2c3d-ownjudge",
        )
    )
    await session.flush()

    counts = await source_job_trial_counts(session, [source.job_id])

    assert source.job_id not in counts


async def test_a_judge_stored_without_its_wrapper_withholds_the_source_proof(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """`_gateway_judge_intent` strips the `openai/` wrapper before storing the model,
    so the stored alias must be recognized as the shared judge too."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.db.tables.gateway_routes import JobGatewayRoute
    from ge_api.services.regrade import source_job_trial_counts

    _, source, task, _, _, _ = batch_source_case
    await _keep_trial(session, source, task, tmp_path, bundle_storage)
    await session.flush()
    session.add(
        JobGatewayRoute(
            job_id=source.job_id,
            gateway_id="https://gateway.example",
            key_alias=str(source.job_id),
            model="openai/gpt-5",
            secret_ref=f"secret://gateway/{source.job_id}",
            judge_model="sh-0a1b2c3d-ownjudge",
        )
    )
    await session.flush()

    counts = await source_job_trial_counts(session, [source.job_id])

    assert source.job_id not in counts


async def test_a_cheaperinference_judge_withholds_the_source_proof(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """A CheaperInference judge alias is stored without `openai/` too; the shared
    gateway still withholds the job's calls."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.db.tables.gateway_routes import JobGatewayRoute
    from ge_api.services.regrade import source_job_trial_counts

    _, source, task, _, _, _ = batch_source_case
    await _keep_trial(session, source, task, tmp_path, bundle_storage)
    await session.flush()
    session.add(
        JobGatewayRoute(
            job_id=source.job_id,
            gateway_id="https://gateway.example",
            key_alias=str(source.job_id),
            model="openai/gpt-5",
            secret_ref=f"secret://gateway/{source.job_id}",
            judge_model="cheaperinference/harbor-judge",
        )
    )
    await session.flush()

    counts = await source_job_trial_counts(session, [source.job_id])

    assert source.job_id not in counts


async def test_a_planned_two_trial_job_withholds_the_source_provenance(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """A one-row payload list does not make a one-trial job: the planned count is what
    decides, so a surviving trial cannot borrow a sibling's call."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.db.tables.harbor import Job
    from ge_api.services.regrade import source_agent_provenance

    _, source, task, _, _, _ = batch_source_case
    trial = await _keep_trial(session, source, task, tmp_path, bundle_storage)
    trial.harbor_payload = {
        "agent_result": {"completed": True},
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_evidence_authority": "batch_attested",
        "_ge_gateway_usage": {"requests": 3, "failed_requests": 1, "scope": "job"},
        "exception_info": {"exception_type": "VerifierTransportError"},
    }
    await session.flush()
    job = await session.get(Job, source.job_id)
    if job is None:
        job = Job(job_id=source.job_id)
        session.add(job)
    job.n_total_trials = 2
    await session.flush()

    record = await source_agent_provenance(session, source, bundle_storage)

    assert record is None or record.get("outcome") != "succeeded"


async def test_a_shared_judge_withholds_the_source_provenance(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """A judge on the agent's gateway mixes its calls into the job usage, so the
    provenance cannot be recorded as succeeded."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.db.tables.gateway_routes import JobGatewayRoute
    from ge_api.services.regrade import source_agent_provenance

    _, source, task, _, _, _ = batch_source_case
    trial = await _keep_trial(session, source, task, tmp_path, bundle_storage)
    trial.harbor_payload = {
        "agent_result": {"completed": True},
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_evidence_authority": "batch_attested",
        "_ge_gateway_usage": {"requests": 3, "failed_requests": 1, "scope": "job"},
        "exception_info": {"exception_type": "VerifierTransportError"},
    }
    await session.flush()
    session.add(
        JobGatewayRoute(
            job_id=source.job_id,
            gateway_id="https://gateway.example",
            key_alias=str(source.job_id),
            model="openai/gpt-5",
            secret_ref=f"secret://gateway/{source.job_id}",
            judge_model="sh-0a1b2c3d-ownjudge",
        )
    )
    await session.flush()

    record = await source_agent_provenance(session, source, bundle_storage)

    assert record is None or record.get("outcome") != "succeeded"


async def test_a_job_that_planned_two_trials_withholds_its_call(
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,  # noqa: F811
) -> None:
    """A quarantined sibling leaves one trial row, but the job planned two, so its
    gateway calls are shared and prove nothing."""
    from test_run_groups_api_regrade import _keep_trial

    from ge_api.db.tables.harbor import Job
    from ge_api.services.regrade import source_job_trial_counts

    _, source, task, _, _, _ = batch_source_case
    await _keep_trial(session, source, task, tmp_path, bundle_storage)
    await session.flush()
    assert source.job_id in await source_job_trial_counts(session, [source.job_id])

    job = await session.get(Job, source.job_id)
    if job is None:
        job = Job(job_id=source.job_id)
        session.add(job)
    job.n_total_trials = 2
    await session.flush()

    counts = await source_job_trial_counts(session, [source.job_id])

    assert source.job_id not in counts
