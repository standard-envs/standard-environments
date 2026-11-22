"""Retained source-agent outcomes across CAS-only grading replacements."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from pydantic import BaseModel
from run_groups_api_support import (
    USER,
    _bare_sandboxes,
    _benchmark,
    _request,
    _stub_lane_reasons,
)
from test_run_groups_api_regrade import (
    _fail,
    _keep_trial,
    _regrade,
    _state,
)

from ge_api.db.tables import JobSubmission, RunnerHandle
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import SuiteSession, as_user, write_bundle
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord, TerminalFailure
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.pin import running_harbor_commit
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def source_bundle(session, users, bundle_storage, tmp_path) -> str:
    """A real stored task bundle for the retained source."""
    result = await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        write_bundle(tmp_path / "bundle"),
    )
    assert result.task.archive_digest is not None
    return result.task.archive_digest


# Review finding shown invalid (no positive control): the refused-slot test asserts
# this matches the one batched lookup, so a change to that SQL fails there.
def _trial_lookup(statement: str) -> bool:
    """Whether a statement asks which sources kept a trial, per source or batched."""
    sql = " ".join(statement.split())
    return sql.startswith(
        ("SELECT DISTINCT trials.job_id FROM trials", "SELECT trials.job_id FROM")
    ) or (
        sql.startswith("SELECT EXISTS (SELECT * FROM trials WHERE trials.job_id = $")
        and "ANY" not in sql
    )


async def _retain_attested_agent_phase(
    session, source, task, phase_dir: Path, bundle_storage
) -> tuple[UUID, GcpBatchHandle]:
    """Store a uniquely bound attested agent phase and point *source* at it."""
    recovery = Path("services/worker/tests/data/harbor_criterion_judged_v1/recovery")
    job_dir = phase_dir / "jobs" / str(source.job_id)
    shutil.copytree(recovery, job_dir)
    trial_dir = next(path.parent for path in job_dir.glob("*/result.json"))
    trial_id = uuid4()
    result = json.loads((trial_dir / "result.json").read_text())
    result["id"] = str(trial_id)
    result["config"]["job_id"] = str(source.job_id)
    result["config"]["verifier"]["disable"] = True
    result["verifier_result"] = None
    result["verifier"] = None
    (trial_dir / "result.json").write_text(json.dumps(result))
    shutil.rmtree(trial_dir / "verifier")
    job_result_path = job_dir / "result.json"
    job_result = json.loads(job_result_path.read_text())
    job_result["id"] = str(source.job_id)
    for evaluation in job_result["stats"]["evals"].values():
        evaluation["metrics"] = []
        evaluation["reward_stats"] = {}
    job_result_path.write_text(json.dumps(job_result))
    lock = json.loads((trial_dir / "lock.json").read_text())
    lock["task"]["digest"] = task.digest
    lock["verifier"]["disable"] = True
    (trial_dir / "lock.json").write_text(json.dumps(lock))
    config_path = trial_dir / "config.json"
    config = json.loads(config_path.read_text())
    config["job_id"] = str(source.job_id)
    config["verifier"] = {"disable": True}
    config_path.write_text(json.dumps(config))
    job_lock_path = job_dir / "lock.json"
    job_lock = json.loads(job_lock_path.read_text())
    for locked_trial in job_lock["trials"]:
        locked_trial["task"]["digest"] = task.digest
        locked_trial["verifier"]["disable"] = True
    job_lock_path.write_text(json.dumps(job_lock))
    state = phase_dir / "evidence" / (".harbor-state-" + "a" * 32)
    state.mkdir(parents=True)
    (state / "hmac.key").write_bytes(b"k")
    (state / "child-exit.json").write_text("{}")
    digest = (await bundle_storage.put_dir_layered(phase_dir)).digest
    handle = GcpBatchHandle(
        job_id=source.job_id,
        project="p",
        region="r",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(
            state="SUCCEEDED", harbor_status="succeeded", output_digest=digest
        ),
        grader=PhaseRecord(state="FAILED"),
    )
    session.add(
        RunnerHandle(
            job_id=source.job_id, provider="gcpbatch", handle=handle.model_dump_json()
        )
    )
    source.retained_output_ref = f"cas:{digest}:{source.job_id}"
    return trial_id, handle


@pytest.fixture
async def batch_source_case(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
):
    """An agent-only Batch phase with no source Trial."""
    dataset_id, tasks = await _benchmark(session, count=1)
    tasks[0].archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="proven-source")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source.environment == "gcpbatch"
    phase_dir = tmp_path / "agent-phase"
    trial_id, handle = await _retain_attested_agent_phase(
        session, source, tasks[0], phase_dir, bundle_storage
    )
    _fail(source, stage="grader", reason="capacity_unavailable")
    await session.flush()

    return group_id, source, tasks[0], trial_id, phase_dir, handle


async def test_attested_cas_source_without_trial_survives_grader_failure(
    client, session, tmp_path, bundle_storage, batch_source_case
) -> None:
    """A verified source remains regradable after a CAS-only grader fails."""
    group_id, source, task, trial_id, _, _ = batch_source_case
    first = await _regrade(client, group_id, "proven-source-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1, first.text
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    assert replacement.source_agent_provenance == {
        "outcome": "succeeded",
        "trial_id": str(trial_id),
    }
    _fail(replacement, stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, replacement, task, tmp_path, bundle_storage)
    trial.harbor_payload = {
        "agent_result": {"n_input_tokens": 10},
        "_ge_attempt_failure": {"phase": "agent", "code": "agent_environment_error"},
    }
    await session.flush()

    assert (await _state(client, group_id))["regradable_count"] == 1
    direct = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert direct.status_code == 202, direct.text
    next_job = await session.get(JobSubmission, UUID(direct.json()["job_id"]))
    assert next_job.source_agent_provenance == replacement.source_agent_provenance
    _fail(next_job, stage="grader", reason="grader_transport")
    await session.flush()
    again = await _regrade(client, group_id, "proven-source-again")
    assert again.status_code == 202 and again.json()["created_count"] == 1, again.text
    successor = await session.get(
        JobSubmission, UUID(again.json()["replacement_job_ids"][0])
    )
    assert successor.source_agent_provenance == replacement.source_agent_provenance


@pytest.mark.parametrize(
    "reason,expected_reads", [("platform_failure", 1), ("rate_limit", 0)]
)
async def test_regrade_prefetch_reads_only_the_selected_reason(
    client, batch_source_case, monkeypatch, reason, expected_reads
) -> None:
    """An explicit reason reads only matching retained Batch sources."""
    from ge_api.services import run_group_retries

    group_id, source, *_ = batch_source_case
    original = run_group_retries.retained_agent_provenance
    reads = []

    async def record_read(job_id, *args):
        """Observe real provenance reads without changing their behavior."""
        reads.append(job_id)
        return await original(job_id, *args)

    monkeypatch.setattr(run_group_retries, "retained_agent_provenance", record_read)
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": f"reason-{reason}",
            "max_replacements": 1,
            "action": "regrade",
            "reason_codes": [reason],
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == expected_reads
    assert reads == [source.job_id] * expected_reads


# Review finding shown invalid (split these cases out): they test which sources the
# provenance prefetch reads, this module's subject, through its `source_bundle`
# fixture and the `_retain_attested_agent_phase` helper `batch_source_case` uses.
async def test_regrade_prefetch_reads_only_sources_the_slot_budget_keeps(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
) -> None:
    """A regrade reads retained Batch trees only for sources the slot budget keeps."""
    from ge_api.services import run_group_retries

    dataset_id, tasks = await _benchmark(session, count=2)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="budget-sources")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    by_task = {task.task_id: task for task in tasks}
    sources = []
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        assert source.environment == "gcpbatch"
        await _retain_attested_agent_phase(
            session,
            source,
            by_task[source.task_id],
            tmp_path / str(source.job_id),
            bundle_storage,
        )
        _fail(source, stage="grader", reason="capacity_unavailable")
        sources.append(source)
    await session.flush()
    first = min(sources, key=lambda source: source.task_id)
    original = run_group_retries.retained_agent_provenance
    reads = []

    async def record_read(job_id, *args):
        """Count provenance reads and return the real outcome."""
        reads.append(job_id)
        return await original(job_id, *args)

    monkeypatch.setattr(run_group_retries, "retained_agent_provenance", record_read)
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "budget-one",
            "max_replacements": 1,
            "action": "regrade",
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["created_count"] == 1
    replacement = await session.get(JobSubmission, UUID(body["replacement_job_ids"][0]))
    assert replacement.source_agent_job_id == first.job_id
    assert reads == [first.job_id]


async def test_a_spent_regrade_slot_does_not_query_the_next_batch_source(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
) -> None:
    """Once the replacement budget is spent, a later Batch source is skipped
    without a trial lookup while the retry lock is held."""
    dataset_id, tasks = await _benchmark(session, count=2)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="budget-no-trial-probe")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    by_task = {task.task_id: task for task in tasks}
    sources = []
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        await _retain_attested_agent_phase(
            session,
            source,
            by_task[source.task_id],
            tmp_path / str(source.job_id),
            bundle_storage,
        )
        _fail(source, stage="grader", reason="capacity_unavailable")
        sources.append(source)
    await session.flush()
    later = max(sources, key=lambda source: source.task_id)
    probes: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany) -> None:
        """Record a trial lookup that binds the source the budget already skipped."""
        if _trial_lookup(statement) and str(later.job_id) in repr(parameters):
            probes.append(statement)

    bind = session.sync_session.bind
    sa.event.listen(bind, "before_cursor_execute", capture)
    try:
        response = await client.post(
            f"/run-groups/{group_id}/retry",
            json={
                "idempotency_key": "budget-no-trial-probe",
                "max_replacements": 1,
                "action": "regrade",
            },
            headers=as_user(USER),
        )
    finally:
        sa.event.remove(bind, "before_cursor_execute", capture)
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1
    assert probes == []


async def test_regrade_prefetch_keeps_the_later_source_the_reason_filter_matches(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
) -> None:
    """A reason filter runs before the slot budget, so an excluded earlier source
    does not consume the only slot."""
    from ge_api.db.tables import RunGroupAttemptExecution
    from ge_api.services import run_group_retries

    dataset_id, tasks = await _benchmark(session, count=2)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="budget-reason-sources")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    by_task = {task.task_id: task for task in tasks}
    sources = []
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        await _retain_attested_agent_phase(
            session,
            source,
            by_task[source.task_id],
            tmp_path / str(source.job_id),
            bundle_storage,
        )
        _fail(source, stage="grader", reason="capacity_unavailable")
        sources.append(source)
    await session.flush()
    first = min(sources, key=lambda source: source.task_id)
    later = max(sources, key=lambda source: source.task_id)
    first.failure_retryable = True
    decided = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == first.job_id
        )
    )
    decided.automatic_retry_decision = "retry_count_exhausted"
    decided.automatic_retry_evaluated_at = datetime.now(UTC)
    await session.flush()
    original = run_group_retries.retained_agent_provenance
    reads = []

    async def record_read(job_id, *args):
        """Count provenance reads and return the real outcome."""
        reads.append(job_id)
        return await original(job_id, *args)

    monkeypatch.setattr(run_group_retries, "retained_agent_provenance", record_read)
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "budget-reason-one",
            "max_replacements": 1,
            "action": "regrade",
            "reason_codes": ["platform_failure"],
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["created_count"] == 1, body
    replacement = await session.get(JobSubmission, UUID(body["replacement_job_ids"][0]))
    assert replacement.source_agent_job_id == later.job_id
    assert reads == [later.job_id]


async def test_a_refused_batch_source_does_not_read_the_next_tree(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
) -> None:
    """A refused Batch source spends no slot and the next Batch tree stays unread."""
    from ge_api.db.tables import RunGroupAttemptCurrentExecution
    from ge_api.services import run_group_retries

    dataset_id, tasks = await _benchmark(session, count=2)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="budget-refused-batch")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    by_task = {task.task_id: task for task in tasks}
    sources = []
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        await _retain_attested_agent_phase(
            session,
            source,
            by_task[source.task_id],
            tmp_path / str(source.job_id),
            bundle_storage,
        )
        _fail(source, stage="grader", reason="capacity_unavailable")
        sources.append(source)
    await session.flush()
    first = min(sources, key=lambda source: source.task_id)
    later = max(sources, key=lambda source: source.task_id)
    original = run_group_retries.retained_agent_provenance
    reads = []

    async def fail_the_first(job_id, *args):
        """The first source's evidence reports an agent failure; others stay real."""
        reads.append(job_id)
        if job_id == first.job_id:
            return {"outcome": "failed", "trial_id": str(uuid4())}
        return await original(job_id, *args)

    monkeypatch.setattr(run_group_retries, "retained_agent_provenance", fail_the_first)
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "budget-refused-batch-1",
            "max_replacements": 1,
            "action": "regrade",
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["created_count"] == 0, body
    assert reads == [first.job_id]
    assert "unavailable" not in response.text
    assert body["skipped_reasons"].get("replacement_limit", 0) >= 1
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution.job_id).where(
            RunGroupAttemptCurrentExecution.job_id == later.job_id
        )
    )
    assert current == later.job_id


async def test_a_refused_batch_trial_leaves_its_slot_to_a_later_batch_trial(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
) -> None:
    """After a refusal, a later Batch source that kept its trial takes the slot and an
    unread one is skipped, from one trial read rather than a lookup per source."""
    dataset_id, tasks = await _benchmark(session, count=3)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="budget-refused-batch-trial")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    by_task = {task.task_id: task for task in tasks}
    sources = []
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        await _retain_attested_agent_phase(
            session,
            source,
            by_task[source.task_id],
            tmp_path / str(source.job_id),
            bundle_storage,
        )
        _fail(source, stage="grader", reason="capacity_unavailable")
        sources.append(source)
    first, unread, kept = sorted(sources, key=lambda source: source.task_id)
    refused = await _keep_trial(
        session, first, by_task[first.task_id], tmp_path, bundle_storage
    )
    refused.exception_type = "RegradeError"
    refused.harbor_payload = {
        HARBOR_COMMIT_KEY: running_harbor_commit(),
        "agent_result": {"completed": True},
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                f"Task '{by_task[first.task_id].name}' cannot regrade source trial "
                f"'{refused.trial_name}': /logs/agent/trajectory.json: collection "
                "failed in the source trial; the record does not contain it"
            ),
        },
    }
    trial = await _keep_trial(
        session, kept, by_task[kept.task_id], tmp_path, bundle_storage
    )
    await session.flush()
    probes: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany) -> None:
        """Record which later sources each trial lookup binds, per source or batched."""
        bound = [
            name
            for name, source in (("unread", unread), ("kept", kept))
            if str(source.job_id) in repr(parameters)
        ]
        if _trial_lookup(statement) and bound:
            probes.append(" and ".join(bound))

    bind = session.sync_session.bind
    sa.event.listen(bind, "before_cursor_execute", capture)
    try:
        response = await client.post(
            f"/run-groups/{group_id}/retry",
            json={
                "idempotency_key": "budget-refused-batch-trial-1",
                "max_replacements": 1,
                "action": "regrade",
            },
            headers=as_user(USER),
        )
    finally:
        sa.event.remove(bind, "before_cursor_execute", capture)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["created_count"] == 1, body
    assert body["skipped_reasons"].get("replacement_limit") == 1, body
    replacement = await session.get(JobSubmission, UUID(body["replacement_job_ids"][0]))
    assert replacement is not None
    assert replacement.retry_of_trial_id == trial.trial_id
    # One lookup for both later sources, where a per-source read binds each alone.
    assert probes == ["unread and kept"]


async def test_a_source_outside_the_read_set_does_not_become_unavailable(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle
) -> None:
    """A source the budget did not read stays unread if an earlier slot leaves first."""
    from ge_api.db.tables import RunGroupAttemptCurrentExecution
    from ge_api.services import run_group_retries
    from ge_core.ports.runner import RunStatus

    dataset_id, tasks = await _benchmark(session, count=2)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key="budget-race-sources")
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    by_task = {task.task_id: task for task in tasks}
    sources = []
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        await _retain_attested_agent_phase(
            session,
            source,
            by_task[source.task_id],
            tmp_path / str(source.job_id),
            bundle_storage,
        )
        _fail(source, stage="grader", reason="capacity_unavailable")
        sources.append(source)
    await session.flush()
    first = min(sources, key=lambda source: source.task_id)
    later = max(sources, key=lambda source: source.task_id)
    original = run_group_retries._prefetch_source_provenance

    async def drop_the_read_source(db, job_ids, storage, *, reason_codes=None):
        """Finish the read, then settle the read source so the later slot is next."""
        snapshots = await original(db, job_ids, storage, reason_codes=reason_codes)
        read = await db.get(JobSubmission, first.job_id)
        read.status = RunStatus.SUCCEEDED
        read.terminal_status = RunStatus.SUCCEEDED
        await db.flush()
        return snapshots

    monkeypatch.setattr(
        run_group_retries, "_prefetch_source_provenance", drop_the_read_source
    )
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "budget-race",
            "max_replacements": 1,
            "action": "regrade",
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["created_count"] == 0
    assert "unavailable" not in response.text
    assert body["skipped_reasons"].get("replacement_limit", 0) >= 1
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution.job_id).where(
            RunGroupAttemptCurrentExecution.job_id == later.job_id
        )
    )
    assert current == later.job_id


@pytest.mark.parametrize("path", ["operator", "automatic"])
async def test_batch_provenance_reads_storage_before_retry_locks(
    api_app, isolated_engine, bundle_storage, monkeypatch, path
) -> None:
    """A slow Batch tree read holds no transaction and none of the retry's locks."""
    import test_run_groups_api_retry as retry_tests
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.run_group_retries import (
        GradingRegrade,
        retry_run_group_failures,
        schedule_automatic_run_group_retries,
    )

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    make_request = retry_tests._request_with_retry

    def single_attempt(*args, **kwargs):
        """Create a single-slot group that can regrade retained Batch output."""
        request = make_request(*args, **kwargs)
        request["run"]["n_attempts"] = 1
        return request

    monkeypatch.setattr(retry_tests, "_request_with_retry", single_attempt)
    ((group_id, source_id),) = await retry_tests._failed_retry_sources(
        api_app, factory, ["cas-locks"]
    )
    digest = "sha256:" + "a" * 64
    async with factory.begin() as seed:
        from ge_api.db.tables import RunGroupAttemptExecution

        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        source.environment = "gcpbatch"
        source.failure_stage = "grader"
        source.failure_reason = "capacity_unavailable"
        source.failure_retryable = True
        source.retained_output_ref = f"cas:{digest}:{source_id}"
        handle = GcpBatchHandle(
            job_id=source_id,
            project="p",
            region="r",
            bucket="b",
            phase=BatchPhase.GRADER,
            agent=PhaseRecord(
                state="SUCCEEDED", harbor_status="succeeded", output_digest=digest
            ),
            grader=PhaseRecord(state="FAILED"),
        )
        seed.add(
            RunnerHandle(
                job_id=source_id, provider="gcpbatch", handle=handle.model_dump_json()
            )
        )
        if path == "operator":
            await seed.execute(
                sa.update(RunGroupAttemptExecution)
                .where(RunGroupAttemptExecution.job_id == source_id)
                .values(
                    automatic_retry_decision="replacement_refused",
                    automatic_retry_error="capacity unavailable",
                    automatic_retry_evaluated_at=datetime.now(UTC),
                )
            )

    class TreeReadReached(Exception):
        """Stop the request once it reaches the storage boundary."""

    async with factory() as retry:

        async def probe(*args, **kwargs):
            """Check the retry holds no transaction and no locks at the tree read."""
            async with isolated_engine.connect() as observer:
                open_transactions = await observer.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                        "current_database() AND pid <> pg_backend_pid() AND "
                        "state LIKE 'idle in transaction%'"
                    )
                )
            assert open_transactions == 0
            rows = await retry.scalars(
                sa.text(
                    "SELECT coalesce(c.relname, 'advisory') FROM pg_locks l "
                    "LEFT JOIN pg_class c ON c.oid = l.relation "
                    "WHERE l.pid = pg_backend_pid() AND l.granted AND "
                    "(l.locktype = 'advisory' OR (l.mode = 'RowShareLock' AND "
                    "c.relname IN ('run_groups', "
                    "'run_group_attempt_current_executions', "
                    "'job_submissions')))"
                )
            )
            assert set(rows) == set()
            raise TreeReadReached

        monkeypatch.setattr("ge_api.services.regrade.load_phase_tree", probe)
        with pytest.raises(TreeReadReached):
            if path == "operator":
                regrade = GradingRegrade(
                    meter=api_app.state.services.meter,
                    storage=bundle_storage,
                    estimated_tokens_per_trial=1000,
                    blended_usd_per_million_tokens=1.0,
                    may_spend_owner_keys=True,
                    lane_refusal=lambda _: None,
                )
                await retry_run_group_failures(
                    retry,
                    group_id,
                    Principal(user_id=USER, role=Role.CONTRIBUTOR),
                    meter=api_app.state.services.meter,
                    idempotency_key="cas-locks-regrade",
                    reason_codes=None,
                    max_replacements=1,
                    now=datetime.now(UTC),
                    may_spend_owner_keys=True,
                    regrade=regrade,
                )
            else:
                await schedule_automatic_run_group_retries(
                    retry,
                    now=datetime.now(UTC),
                    limit=1,
                    source_job_ids=[source_id],
                    storage=bundle_storage,
                )


def _agent(handle: GcpBatchHandle, **fields) -> GcpBatchHandle:
    """*handle* with its agent phase record changed."""
    return handle.model_copy(update={"agent": handle.agent.model_copy(update=fields)})


# The handle fields `attested_agent_trial` reads; changing one or the provider refuses.
_VERIFIED_REWRITES = {
    "job_id": lambda h: h.model_copy(update={"job_id": uuid4()}),
    "regrade_source": lambda h: h.model_copy(update={"regrade_source_job_id": uuid4()}),
    "agent_state": lambda h: _agent(h, state="FAILED"),
    "agent_harbor_status": lambda h: _agent(h, harbor_status="failed"),
    "agent_output_digest": lambda h: _agent(h, output_digest=f"sha256:{'c' * 64}"),
}
# Runner rewrites that leave those fields: `_terminal` with `_release`'s hold release,
# and a placement field.
_UNVERIFIED_REWRITES = {
    "terminal": lambda h: _agent(
        h, reservation=None, reservation_state="released"
    ).model_copy(
        update={
            "advance_pending": None,
            "terminal_status": "failed",
            "terminal_failure": TerminalFailure(
                stage="grader", reason="capacity_unavailable", retryable=True
            ),
        }
    ),
    "region": lambda h: h.model_copy(update={"region": "other"}),
}


# Stored handle rows the tree read answers differently with no attested field changed.
_ROW_CHANGES = {
    "provider": lambda row: setattr(row, "provider", "docker"),
    "json_provider": lambda row: setattr(
        row, "handle", json.dumps({**json.loads(row.handle), "provider": "docker"})
    ),
    "unreadable": lambda row: setattr(row, "handle", "{"),
    # A malformed value no writer emits; refused like another provider's, not raised.
    "list_provider": lambda row: setattr(
        row, "handle", json.dumps({**json.loads(row.handle), "provider": ["gcpbatch"]})
    ),
}


async def _rewrite_handle(session, job_id: UUID, rewrite) -> None:
    """Store the source's handle as *rewrite* makes it from the stored one."""
    row = await session.get(RunnerHandle, job_id)
    assert row is not None
    row.handle = rewrite(
        GcpBatchHandle.model_validate_json(row.handle)
    ).model_dump_json()


@pytest.mark.parametrize(
    "changed", ["ref", "deleted", *_ROW_CHANGES, *_VERIFIED_REWRITES]
)
async def test_prefetched_batch_provenance_refuses_a_changed_source(
    session, bundle_storage, batch_source_case, changed
) -> None:
    """A cached outcome cannot outlive a changed source ref, a deleted, unreadable or
    other-provider handle, or any handle field the tree read verified."""
    from ge_api.services.run_group_retries import (
        _checked_source_provenance,
        _prefetch_source_provenance,
    )
    from ge_api.services.run_groups import RunGroupRefused

    _, source, _, _, _, _ = batch_source_case
    # A route's session: its close() ends the request's work but keeps this test's rows.
    snapshots = await _prefetch_source_provenance(
        SuiteSession(session), [source.job_id], bundle_storage
    )
    assert snapshots[source.job_id].outcome["outcome"] == "succeeded"
    row = await session.get(RunnerHandle, source.job_id)
    assert row is not None
    if changed == "ref":
        source.retained_output_ref = f"cas:sha256:{'b' * 64}:{source.job_id}"
    elif changed == "deleted":
        await session.delete(row)
    elif changed in _ROW_CHANGES:
        _ROW_CHANGES[changed](row)
    else:
        await _rewrite_handle(session, source.job_id, _VERIFIED_REWRITES[changed])
    await session.flush()
    with pytest.raises(
        RunGroupRefused, match="retained source agent outcome is unavailable"
    ):
        await _checked_source_provenance(session, source, bundle_storage, snapshots)


async def test_a_provider_change_refuses_an_unreadable_handle(
    session, bundle_storage, batch_source_case
) -> None:
    """The provider is compared whatever the handle's text, so an unreadable handle's
    unknown outcome does not outlive a provider change (#2485)."""
    from ge_api.services.run_group_retries import (
        _checked_source_provenance,
        _prefetch_source_provenance,
    )
    from ge_api.services.run_groups import RunGroupRefused

    _, source, _, _, _, _ = batch_source_case
    row = await session.get(RunnerHandle, source.job_id)
    assert row is not None
    row.handle = "{"
    await session.flush()
    snapshots = await _prefetch_source_provenance(
        SuiteSession(session), [source.job_id], bundle_storage
    )
    assert snapshots[source.job_id].outcome["outcome"] == "unknown"
    row = await session.get(RunnerHandle, source.job_id)
    assert row is not None
    row.provider = "docker"
    await session.flush()
    with pytest.raises(
        RunGroupRefused, match="retained source agent outcome is unavailable"
    ):
        await _checked_source_provenance(session, source, bundle_storage, snapshots)


class _RecordedReads:
    """A model whose field reads are recorded by dotted name."""

    def __init__(self, model: BaseModel, reads: set[str], prefix: str = "") -> None:
        self._model, self._reads, self._prefix = model, reads, prefix

    def __getattr__(self, name: str) -> object:
        """Record *name* and return its value, wrapping a nested model."""
        value = getattr(self._model, name)
        if isinstance(value, BaseModel):
            return _RecordedReads(value, self._reads, f"{self._prefix}{name}.")
        self._reads.add(f"{self._prefix}{name}")
        return value


async def test_the_compared_handle_fields_are_the_ones_the_tree_read_reads(
    bundle_storage, batch_source_case, monkeypatch
) -> None:
    """`attested_agent_trial` reads exactly `ATTESTED_HANDLE_FIELDS` from the handle,
    so the locked compare misses no field the tree read starts to use (#2485)."""
    from ge_core.harbor import batch_evidence

    _, source, task, trial_id, _, handle = batch_source_case
    tree = await batch_evidence.load_phase_tree(
        source.job_id,
        [(BatchPhase.AGENT, bundle_storage, handle.agent.output_digest)],
        handle.model_dump_json(),
    )
    reads: set[str] = set()
    read = batch_evidence.read_batch_handle
    monkeypatch.setattr(
        batch_evidence,
        "read_batch_handle",
        lambda job_dir: _RecordedReads(read(job_dir), reads),
    )

    result = await asyncio.to_thread(
        batch_evidence.attested_agent_trial,
        tree.root / str(source.job_id),
        source.job_id,
        task.digest,
    )

    assert result is not None and str(result[0]) == str(trial_id)
    # Review (#2612, a field read only on refusal): one accepting trace suffices; every
    # handle read sits in an `or` chain that must all be false to accept, and a refused
    # prefetch stays refused, since an equal compare reuses the prefetched outcome.
    assert reads == set(batch_evidence.ATTESTED_HANDLE_FIELDS)


@pytest.mark.parametrize("rewrite", list(_UNVERIFIED_REWRITES))
async def test_a_handle_rewrite_outside_the_verified_fields_keeps_the_outcome(
    session, bundle_storage, batch_source_case, rewrite
) -> None:
    """The runner rewrites a finished handle (terminal status, released holds) without
    touching what the tree read verified, so the checked outcome stands (#2485)."""
    from ge_api.services.run_group_retries import (
        _checked_source_provenance,
        _prefetch_source_provenance,
    )

    _, source, _, _, _, _ = batch_source_case
    snapshots = await _prefetch_source_provenance(
        SuiteSession(session), [source.job_id], bundle_storage
    )
    await _rewrite_handle(session, source.job_id, _UNVERIFIED_REWRITES[rewrite])
    await session.flush()

    outcome = await _checked_source_provenance(
        session, source, bundle_storage, snapshots
    )

    assert outcome is not None
    assert outcome["outcome"] == "succeeded"


async def test_run_group_source_task_digest_cannot_change(
    session, batch_source_case
) -> None:
    """A run-group task pin prevents changing the source task's digest."""
    from sqlalchemy.exc import IntegrityError

    from ge_api.db.tables import Task

    _, _, task, *_ = batch_source_case
    group_pins = await session.scalars(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'run_group_tasks'::regclass AND contype = 'f'"
        )
    )
    assert any(
        "FOREIGN KEY (task_id, task_digest) REFERENCES tasks(task_id, digest)" in pin
        for pin in group_pins
    )
    with pytest.raises(IntegrityError) as error:
        async with session.begin_nested():
            await session.execute(
                sa.update(Task)
                .where(Task.task_id == task.task_id)
                .values(digest="sha256:" + "b" * 64)
            )
    assert "ForeignKeyViolationError" in str(error.value)


@pytest.mark.parametrize(
    "damage",
    [
        "missing_handle",
        "wrong_owner",
        "wrong_digest",
        "failed_phase",
        "wrong_task",
        "missing_shim",
        "ambiguous",
        "no_output",
        "purged",
        "failed",
        "reward_timeout",
        "reward_refusal",
        "reward_step",
        "reward_mixed",
    ],
)
async def test_batch_source_requires_bound_attested_agent_evidence(
    client, session, bundle_storage, batch_source_case, damage
) -> None:
    """Missing, mismatched, ambiguous, or failed sources never prove success."""
    from ge_api.services.regrade import source_agent_provenance

    group_id, source, _, _, phase_dir, handle = batch_source_case
    handle_row = await session.get(RunnerHandle, source.job_id)
    trial_dir = next(
        (phase_dir / "jobs" / str(source.job_id)).glob("*/result.json")
    ).parent
    if damage == "missing_handle":
        await session.delete(handle_row)
    elif damage == "wrong_owner":
        source.retained_output_ref = (
            source.retained_output_ref.rsplit(":", 1)[0] + ":" + str(uuid4())
        )
    elif damage == "failed_phase":
        handle.agent.state = "FAILED"
        handle_row.handle = handle.model_dump_json()
    elif damage in {"wrong_digest", "purged"}:
        handle.agent.output_digest = "sha256:" + "0" * 64
        if damage == "purged":
            source.retained_output_ref = (
                f"cas:{handle.agent.output_digest}:{source.job_id}"
            )
        handle_row.handle = handle.model_dump_json()
    else:
        if damage == "wrong_task":
            lock_file = trial_dir / "lock.json"
            lock = json.loads(lock_file.read_text())
            lock["task"]["digest"] = "sha256:" + "0" * 64
            lock_file.write_text(json.dumps(lock))
        elif damage == "missing_shim":
            shutil.rmtree(phase_dir / "evidence")
        elif damage == "ambiguous":
            shutil.copytree(trial_dir, trial_dir.parent / "duplicate")
        else:
            result_file = trial_dir / "result.json"
            result = json.loads(result_file.read_text())
            if damage == "no_output":
                result["agent_result"] = None
            elif damage in {"reward_timeout", "reward_refusal"}:
                result["exception_info"] = {
                    "exception_type": (
                        "AgentTimeoutError"
                        if damage == "reward_timeout"
                        else "AgentSafetyRefusalError"
                    )
                }
                if damage == "reward_refusal":
                    result["verifier_result"] = {"rewards": {"reward": 1.0}}
            elif damage in {"reward_step", "reward_mixed"}:
                result["step_results"] = [
                    {
                        "step_name": "agent",
                        "agent_result": {"n_input_tokens": 10},
                        "exception_info": {"exception_type": "AgentSafetyRefusalError"},
                    }
                ]
                if damage == "reward_mixed":
                    result["step_results"].append(
                        {
                            "step_name": "failed",
                            "agent_result": {"n_input_tokens": 10},
                            "exception_info": {"exception_type": "RuntimeError"},
                        }
                    )
            else:
                result["exception_info"] = {
                    "exception_type": "AgentAuthenticationError"
                }
            result_file.write_text(json.dumps(result))
        digest = (await bundle_storage.put_dir_layered(phase_dir)).digest
        source.retained_output_ref = f"cas:{digest}:{source.job_id}"
        handle.agent.output_digest = digest
        handle_row.handle = handle.model_dump_json()
    await session.flush()
    evidence = await source_agent_provenance(session, source, bundle_storage)
    assert evidence["outcome"] == (
        "failed" if damage in {"failed", "reward_mixed"} else "unknown"
    )
    if damage == "reward_mixed":
        from ge_api.services.regrade import agent_phase_failure

        failure = agent_phase_failure(result)
        assert failure is not None and failure.retryable
    if damage in {"failed", "reward_mixed"}:
        response = await _regrade(client, group_id, f"failed-source-{damage}")
        assert response.status_code == 202 and response.json()["created_count"] == 0
    else:
        response = await _regrade(client, group_id, f"unknown-source-{damage}")
        assert response.status_code == 202 and response.json()["created_count"] == 1
        replacement = await session.get(
            JobSubmission, UUID(response.json()["replacement_job_ids"][0])
        )
        _fail(replacement, stage="grader", reason="grader_transport")
        await session.flush()
        assert (await _state(client, group_id))["regradable_count"] == 0


@pytest.mark.parametrize("lane", ["docker", "gke"])
async def test_unattested_trial_source_remains_unknown_on_local_lanes(
    client, session, users, monkeypatch, tmp_path, bundle_storage, source_bundle, lane
) -> None:
    """Unattested local sources retain the existing direct-regrade behavior."""
    dataset_id, tasks = await _benchmark(session, count=1)
    tasks[0].archive_digest = source_bundle
    request = _request(dataset_id, tasks, key=f"source-trial-{lane}")
    request["run"]["n_attempts"] = 1
    selected_lane = "docker" if lane == "gke" else lane
    request["run"]["sandbox"] = {"provider": selected_lane}
    _stub_lane_reasons(monkeypatch, selected_lane, [])

    async def lane_sandboxes(_selection, *, tasks, **_kwargs):
        """Resolve the selected lane without publishing images."""
        return [(selected_lane, {}) for _ in tasks]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", lane_sandboxes
    )
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = response.json()["group_id"]
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    if lane == "gke":
        source.environment = "gke"
    assert source.environment == lane
    _fail(source, stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, source, tasks[0], tmp_path, bundle_storage)
    from ge_api.services.regrade import source_agent_provenance

    await session.flush()
    assert (await source_agent_provenance(session, source, bundle_storage))[
        "outcome"
    ] == "unknown"
    if lane == "gke":
        assert await source_agent_provenance(session, source, bundle_storage) == {
            "outcome": "unknown",
            "trial_id": str(trial.trial_id),
        }
        return
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert replacement.source_agent_provenance == {
        "outcome": "unknown",
        "trial_id": str(trial.trial_id),
    }
    _fail(replacement, stage="grader", reason="grader_transport")
    await session.flush()
    assert (await _state(client, group_id))["regradable_count"] == 1


async def test_transient_source_phase_outage_returns_retryable_error(
    client, monkeypatch, batch_source_case, bundle_storage
) -> None:
    """A temporary source-store outage reports the existing retryable 503."""
    from google.api_core.exceptions import ServiceUnavailable

    group_id, _, _, _, _, _ = batch_source_case

    async def unavailable(*_args, **_kwargs):
        """Simulate a storage adapter exhausting its retries."""
        raise ServiceUnavailable("source store unavailable")

    def is_transient(_self, exc):
        """Classify the simulated provider error as transient."""
        return isinstance(exc, ServiceUnavailable)

    monkeypatch.setattr("ge_api.services.regrade.load_phase_tree", unavailable)
    monkeypatch.setattr(type(bundle_storage), "is_transient", is_transient)
    response = await _regrade(client, group_id, "source-store-outage")
    assert response.status_code == 503, response.text


@pytest.mark.parametrize("provenance", ["absent", "unknown"])
@pytest.mark.parametrize(
    ("source_case", "count", "status"),
    [
        ("unattested", 1, 202),
        ("missing", 0, 409),
        ("failed", 0, 409),
    ],
)
async def test_unknown_source_follows_legacy_regrade_eligibility(
    client,
    session,
    tmp_path,
    bundle_storage,
    batch_source_case,
    provenance,
    source_case,
    count,
    status,
) -> None:
    """Unknown and absent records give the same group and direct decisions."""
    group_id, source, task, _, _, _ = batch_source_case
    await session.delete(await session.get(RunnerHandle, source.job_id))
    await session.flush()
    response = await _regrade(client, group_id, "unattested-original")
    assert response.status_code == 202 and response.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    if source_case != "missing":
        original = await _keep_trial(session, source, task, tmp_path, bundle_storage)
        if source_case == "failed":
            original.harbor_payload = {
                "agent_result": {"n_input_tokens": 10},
                "_ge_attempt_failure": {
                    "phase": "agent",
                    "code": "agent_environment_error",
                },
            }
    if provenance == "absent":
        replacement.source_agent_provenance = None
    _fail(replacement, stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, replacement, task, tmp_path, bundle_storage)
    await session.flush()
    assert (await _state(client, group_id))["regradable_count"] == count
    direct = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert direct.status_code == status, direct.text


@pytest.mark.parametrize(
    "surface", ["retry", "source_only_retry", "source_only_submit", "ingest"]
)
async def test_cas_regrade_rechecks_source_trial_failed_after_provenance(
    client, session, tmp_path, bundle_storage, batch_source_case, surface
) -> None:
    """A later original-agent failure overrides a CAS replacement's old success."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.replacement_failure import fail_stored_attempt
    from ge_api.services.results import _TrialEvidence, ingest_trial_result
    from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, AttemptFailure

    group_id, source, task, source_trial_id, _, _ = batch_source_case
    first = await _regrade(client, group_id, "cas-source-before-backfill")
    assert first.status_code == 202 and first.json()["created_count"] == 1, first.text
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    assert replacement.retry_of_trial_id is None
    assert replacement.source_agent_job_id == source.job_id
    assert replacement.source_agent_provenance == {
        "outcome": "succeeded",
        "trial_id": str(source_trial_id),
    }
    _fail(replacement, stage="grader", reason="grader_transport")
    retained = (
        None
        if surface in {"source_only_retry", "source_only_submit"}
        else await _keep_trial(session, replacement, task, tmp_path, bundle_storage)
    )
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
    assert original.trial_id != source_trial_id
    await session.flush()
    await fail_stored_attempt(
        session,
        original,
        AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "failed", False),
    )
    await session.flush()

    if surface in {"retry", "source_only_retry", "source_only_submit"}:
        if surface != "source_only_submit":
            assert (await _state(client, group_id))["regradable_count"] == 0
        response = await _regrade(client, group_id, f"after-backfill-{surface}")
        assert response.status_code == 202 and response.json()["created_count"] == 0
        if retained is not None:
            response = await client.post(
                f"/trials/{retained.trial_id}/retry-grading", headers=as_user(USER)
            )
            assert response.status_code == 409, response.text
            assert "source agent failed" in response.text
    else:
        assert retained is not None
        await ingest_trial_result(
            session,
            {
                "id": str(retained.trial_id),
                "trial_name": retained.trial_name,
                "task_name": retained.task_name,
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
        reward = await session.scalar(
            sa.select(TrialReward).where(TrialReward.trial_id == retained.trial_id)
        )
        assert reward is not None and reward.status == "errored"


async def test_regrade_rechecks_an_original_trial_failed_by_backfill(
    client, session, tmp_path, bundle_storage, batch_source_case
) -> None:
    """A later source failure is not hidden by a replacement's earlier record."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.replacement_failure import fail_stored_attempt
    from ge_api.services.results import _TrialEvidence, ingest_trial_result
    from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, AttemptFailure
    from ge_core.harbor.batch_evidence import inspect_batch_runs, tree_digest
    from ge_core.ports.runner import RunStatus

    _, source, task, _, phase_dir, handle = batch_source_case
    source.status = RunStatus.SUCCEEDED
    source.terminal_status = RunStatus.SUCCEEDED
    source.failure_stage = None
    source.failure_reason = None
    source.sandbox_graded_in_place = True
    original = await _keep_trial(session, source, task, tmp_path, bundle_storage)
    await session.flush()

    job_dir = tmp_path / "attested" / str(source.job_id)
    agent_phase = job_dir / "agent"
    shutil.copytree(phase_dir, agent_phase)
    output = agent_phase / "jobs" / str(source.job_id)
    result_path = next(output.glob("*/result.json"))
    raw = json.loads(result_path.read_text())
    raw.update(
        {
            "id": str(original.trial_id),
            "trial_name": original.trial_name,
            "task_name": task.name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": {"n_input_tokens": 10},
            "verifier_result": {"rewards": {"reward": 0.5}},
            "exception_info": None,
        }
    )
    raw["config"]["verifier"]["disable"] = False
    raw["verifier"] = {
        "started_at": "2026-11-20T06:00:30Z",
        "finished_at": "2026-11-20T06:00:50Z",
    }
    result_path.write_text(json.dumps(raw))
    lock_path = result_path.parent / "lock.json"
    lock = json.loads(lock_path.read_text())
    lock["verifier"]["disable"] = False
    lock_path.write_text(json.dumps(lock))
    config_path = result_path.parent / "config.json"
    config = json.loads(config_path.read_text())
    config["verifier"]["disable"] = False
    config_path.write_text(json.dumps(config))
    job_lock_path = output / "lock.json"
    job_lock = json.loads(job_lock_path.read_text())
    for locked_trial in job_lock["trials"]:
        locked_trial["verifier"]["disable"] = False
    job_lock_path.write_text(json.dumps(job_lock))
    job_result_path = output / "result.json"
    job_result = json.loads(job_result_path.read_text())
    for evaluation in job_result["stats"]["evals"].values():
        evaluation["metrics"] = [{"reward": 0.5}]
        evaluation["reward_stats"] = {"reward": {"0.5": [original.trial_name]}}
    job_result_path.write_text(json.dumps(job_result))
    verifier_dir = result_path.parent / "verifier"
    verifier_dir.mkdir()
    (verifier_dir / "reward.json").write_text(json.dumps({"reward": 0.5}))
    handle.phase = BatchPhase.AGENT
    handle.graded_in_place = True
    handle.grader = None
    handle.agent.output_digest = tree_digest(agent_phase)
    (job_dir / "handle.json").write_text(handle.model_dump_json())
    evidence = inspect_batch_runs(
        output, expected_platform_job_id=source.job_id, trial_ids=[original.trial_id]
    )[original.trial_id]
    assert evidence.authority == "batch_attested"
    await ingest_trial_result(
        session,
        raw,
        job_id=source.job_id,
        submitted_by=USER,
        _task_id_override=task.task_id,
        _evidence=_TrialEvidence(authority=evidence.authority),
    )
    await session.refresh(original)
    response = await client.post(
        f"/trials/{original.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert replacement.source_agent_provenance["outcome"] == "succeeded"
    _fail(replacement, stage="grader", reason="grader_transport")
    child = await _keep_trial(session, replacement, task, tmp_path, bundle_storage)
    await session.flush()
    await fail_stored_attempt(
        session,
        original,
        AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "failed", False),
    )
    await session.flush()
    await ingest_trial_result(
        session,
        {
            "id": str(child.trial_id),
            "trial_name": child.trial_name,
            "task_name": child.task_name,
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
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == child.trial_id)
    )
    assert reward is not None and reward.status == "errored"
    detail = await client.get(f"/trials/{child.trial_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    assert (
        detail.json()["grading_retry_reason"] == "source agent failed; rerun the agent"
    )
    retry = await client.post(
        f"/trials/{child.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert retry.status_code == 409, retry.text
