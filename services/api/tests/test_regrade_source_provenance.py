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

from ge_api.db.tables import JobSubmission, RunnerHandle, Task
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
    # Review finding shown invalid: this module uses the path once, the literal was
    # already duplicated on main, and 64 API test files build parents[3] inline too,
    # so a module constant would be a single-use abstraction.
    recovery = (
        Path(__file__).resolve().parents[3]
        / "services/worker/tests/data/harbor_criterion_judged_v1/recovery"
    )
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






# Review finding shown invalid (split these cases out): they test which sources the
# provenance prefetch reads, this module's subject, through its `source_bundle`
# fixture and the `_retain_attested_agent_phase` helper `batch_source_case` uses.
async def _failed_batch_sources(
    client, session, monkeypatch, tmp_path, bundle_storage, source_bundle, *, count, key
) -> tuple[str, dict[UUID, Task], list[JobSubmission]]:
    """A Batch group of *count* tasks whose sources kept attested agent output and then
    failed grading; returns the group id, its tasks by id and the sources."""
    dataset_id, tasks = await _benchmark(session, count=count)
    for task in tasks:
        task.archive_digest = source_bundle
    request = _request(dataset_id, tasks, key=key)
    request["run"]["n_attempts"] = 1
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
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
    return created.json()["group_id"], by_task, sources












def test_the_regrade_budget_walk_counts_each_sources_slots() -> None:
    """A refused source that fits is kept without spending; a source that no longer
    fits is skipped, refused or not, while a later smaller one is still kept."""
    from ge_api.services.run_group_retries import _regrade_source_ids_within_budget

    a, b, c, d = (uuid4() for _ in range(4))
    slots = {a: 2, b: 3, c: 2, d: 1}
    assert _regrade_source_ids_within_budget(slots, 3, set()) == [a, d]
    assert _regrade_source_ids_within_budget(slots, 3, {a}) == [a, b]
    assert _regrade_source_ids_within_budget(slots, 2, {b}) == [a]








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


















