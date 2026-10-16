"""External cross-version regrades do not enter a benchmark group's pinned slots."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from test_benchmark_sharing_forks import _shared_parent
from test_forks_api import FORKER, STRANGER
from test_run_groups_api_regrade import _fail, _keep_trial

from ge_api.db.tables import (
    Job,
    JobSubmission,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Task,
    TaskShare,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.run_group_retries import read_run_group_attempt_execution_history
from ge_api.testing import as_user, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("edit", [False, True])
async def test_external_successor_regrade_cannot_enter_pinned_group_projection(
    client, session, users, bundle_storage, tmp_path, edit
):
    """Cross-version regrades stay external; registered retries stay on the slot."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    owner = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    recipient = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    parent = await _shared_parent(session, bundle_storage, tmp_path, edit=edit)
    task_id, name = parent.task_id, f"{parent.org}/{parent.name}"
    benchmark_id = await session.scalar(sa.select(CustomBenchmarkShare.benchmark_id))
    launched = await client.post(
        "/run-groups",
        headers=as_user(FORKER),
        json={
            "custom_benchmark_id": str(benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": "pinned-group",
            "run": {
                "agents": ["nop"],
                "n_attempts": 1,
                "sandbox": {"provider": "docker"},
            },
        },
    )
    assert launched.status_code == 202, launched.text
    group_id = UUID(launched.json()["group_id"])
    source_id = UUID(launched.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    _fail(source, stage="grader", reason="runner_transport")
    trial = await _keep_trial(
        session, source, parent, tmp_path / "source", bundle_storage
    )
    await session.flush()
    trial_id = trial.trial_id
    bundle = write_bundle(tmp_path / "successor", name=name)
    (bundle / "instruction.md").write_text("Private successor verifier context.\n")
    successor = (
        await ingest_bundle(session, bundle_storage, owner, bundle, layered=True)
    ).task
    successor.visibility = TaskVisibility.PRIVATE
    successor_id = successor.task_id
    assert successor_id != task_id
    await session.flush()
    baseline = await client.get(f"/run-groups/{group_id}", headers=as_user(STRANGER))
    assert baseline.status_code == 200, baseline.text
    regraded = await client.post(
        f"/trials/{trial_id}/retry-grading",
        headers=as_user(FORKER),
        json={"task_id": str(successor_id)},
    )
    assert regraded.status_code == 202, regraded.text
    external_id = UUID(regraded.json()["job_id"])
    external = await session.get(JobSubmission, external_id)
    assert external.task_id == successor_id
    external.status = external.terminal_status = RunStatus.FAILED
    external.last_error = "private successor failure sentinel"
    session.add(
        Job(job_id=external_id, cost_usd=999.0, n_total_trials=1, harbor_payload={})
    )
    await session.flush()
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.job_id == external_id)
        )
        == 0
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(RunGroupAttemptSlot.group_id == group_id)
    )
    slot_id = slot.slot_id
    with pytest.raises(IntegrityError) as rejected:
        async with session.begin_nested():
            session.add(
                RunGroupAttemptExecution(
                    slot_id=slot_id,
                    group_id=group_id,
                    task_id=task_id,
                    attempt_number=1,
                    job_id=external_id,
                    predecessor_attempt_number=0,
                    predecessor_job_id=source_id,
                )
            )
            await session.flush()
    assert "job_id, task_id" in str(rejected.value)
    assert (
        await client.get(f"/jobs/{external_id}", headers=as_user(STRANGER))
    ).status_code == 404
    current = await client.get(f"/run-groups/{group_id}", headers=as_user(STRANGER))
    assert current.json() == baseline.json()
    lineage = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(STRANGER)
    )
    assert lineage.status_code == 200, lineage.text
    assert lineage.json()["total"] == 1
    assert lineage.json()["next_cursor"] is None
    assert [row["job_id"] for row in lineage.json()["items"]] == [str(source_id)]
    assert [
        row.job_id
        for row in await read_run_group_attempt_execution_history(
            session, slot_id, recipient
        )
    ] == [source_id]
    successor = await session.get(Task, successor_id)
    successor.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=successor_id, user_id=STRANGER, granted_by=FORKER, can_edit=False
        )
    )
    await session.flush()
    assert (
        await client.get(f"/jobs/{external_id}", headers=as_user(STRANGER))
    ).status_code == 200
    assert (
        await client.get(f"/run-groups/{group_id}", headers=as_user(STRANGER))
    ).json() == baseline.json()
    pinned = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(FORKER),
        json={
            "idempotency_key": "pinned-regrade",
            "max_replacements": 1,
            "action": "regrade",
        },
    )
    assert pinned.status_code == 202, pinned.text
    executions = list(
        await session.scalars(
            sa.select(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.group_id == group_id)
            .order_by(RunGroupAttemptExecution.attempt_number)
        )
    )
    assert len(executions) == 2
    replacement = await session.get(JobSubmission, executions[-1].job_id)
    assert replacement.task_id == task_id
    assert replacement.job_id != external_id
    history = await read_run_group_attempt_execution_history(
        session, slot_id, recipient
    )
    assert [row.job_id for row in history] == [source_id, replacement.job_id]
