"""Retained source-agent outcomes across CAS-only grading replacements."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from run_groups_api_support import (
    USER,
    _bare_sandboxes,
    _benchmark,
    _request,
    _stub_lane_reasons,
)
from test_run_groups_api_regrade import (
    _fail,
)

from ge_api.db.tables import JobSubmission, RunnerHandle
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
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
