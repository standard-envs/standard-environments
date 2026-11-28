"""External cross-version regrades do not enter a benchmark group's pinned slots."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from test_benchmark_sharing_forks import _shared_parent
from test_forks_api import FORKER, STRANGER
from test_run_groups_api_regrade import _fail, _keep_trial, _next_version

from ge_api.db.tables import (
    Job,
    JobSubmission,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunListAsk,
    RunListKey,
    Task,
    TaskShare,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import run_list_rows as stored
from ge_api.services.bundles import ingest_bundle
from ge_api.services.run_group_retries import read_run_group_attempt_execution_history
from ge_api.services.sync_reads import RunListSelection, readable_run_lists
from ge_api.testing import as_user, worker_sessions, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _reads(client, session, job_id: UUID, reader: Principal) -> tuple:
    """A job read's status, and whether the Runs list and sync give *reader* it."""
    await session.commit()
    await stored.drain_run_asks(worker_sessions(session))
    # A waiting ask would have the list read live, past the stored keys under test.
    assert await session.scalar(sa.select(RunListAsk.job_id).limit(1)) is None
    point = await client.get(f"/jobs/{job_id}", headers=as_user(reader.user_id))
    listed = await client.get("/runs", headers=as_user(reader.user_id))
    keys, resources = await readable_run_lists(session, reader, [RunListSelection()])
    held = sa.select(RunListKey.job_id).where(
        RunListKey.job_id == job_id, RunListKey.key.in_(keys)
    )
    synced = await session.scalar(held.limit(1)) is not None or any(
        r.kind == "run_extra" and r.id == job_id for r in resources
    )
    rows = [row["job_id"] for row in listed.json()["items"]]
    return point.status_code, str(job_id) in rows, synced


@pytest.mark.parametrize("edit", [False, True])
async def test_external_successor_regrade_cannot_enter_pinned_group_projection(
    client, session, users, bundle_storage, tmp_path, edit
):
    """Cross-version regrades stay external; registered retries stay on the slot."""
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
    # Migration b4d81f3c6e27 dropped the `(job_id, task_id)` key this once inserted
    # against; the pinned regrade below holds that no private version reaches the slot.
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


async def test_a_slot_regrade_on_a_version_the_reader_cannot_see_stays_private(
    client, session, users, bundle_storage, tmp_path
):
    """Once a slot regrade's newer version leaves the benchmark, a reader of the shared
    run reads, lists and syncs that job only with their own access to the version."""
    owner = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    parent = await _shared_parent(session, bundle_storage, tmp_path, edit=False)
    benchmark_id = await session.scalar(sa.select(CustomBenchmarkShare.benchmark_id))
    launched = await client.post(
        "/run-groups",
        headers=as_user(FORKER),
        json={
            "custom_benchmark_id": str(benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": "left-member-group",
            "run": {
                "agents": ["nop"],
                "n_attempts": 1,
                "sandbox": {"provider": "docker"},
            },
        },
    )
    assert launched.status_code == 202, launched.text
    group_id = UUID(launched.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(launched.json()["children"][0]["job_id"])
    )
    bundle = write_bundle(tmp_path / "left", name=f"{parent.org}/{parent.name}")
    (bundle / "instruction.md").write_text("A version that left the benchmark.\n")
    left = (
        await ingest_bundle(session, bundle_storage, owner, bundle, layered=True)
    ).task
    left.visibility = TaskVisibility.PRIVATE
    # As the press seats a regrade of the slot's run on a member that later moved on.
    regrade = JobSubmission(
        kind=source.kind,
        submitted_by=FORKER,
        task_id=left.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        source_agent_job_id=source.job_id,
    )
    session.add(regrade)
    await session.flush()
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(RunGroupAttemptSlot.group_id == group_id)
    )
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=1,
            group_id=group_id,
            task_id=slot.task_id,
            job_id=regrade.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=source.job_id,
        )
    )
    await stored.record_built_shape(session)
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    hidden = await _reads(client, session, regrade.job_id, reader)
    own_version = await _reads(client, session, source.job_id, reader)
    session.add(
        TaskShare(
            task_id=left.task_id, user_id=STRANGER, granted_by=FORKER, can_edit=False
        )
    )
    left.visibility = TaskVisibility.SHARED
    shared = await _reads(client, session, regrade.job_id, reader)

    assert (hidden, own_version, shared) == (
        (404, False, False),
        (200, True, True),
        (200, True, True),
    )


@pytest.mark.parametrize("grant", ["edit", "view", "withdrawn", "stranger"])
async def test_only_an_editor_regrades_onto_the_member_that_replaced_a_version(
    client, session, users, bundle_storage, tmp_path, grant
):
    """An Edit member's slot follows a replaced private version; a downgraded or
    withdrawn grant, and a non-member, get no regrade."""
    parent = await _shared_parent(session, bundle_storage, tmp_path, edit=True)
    benchmark_id = await session.scalar(sa.select(CustomBenchmarkShare.benchmark_id))
    launched = await client.post(
        "/run-groups",
        headers=as_user(STRANGER),
        json={
            "custom_benchmark_id": str(benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": f"replaced-member-{grant}",
            "run": {
                "agents": ["nop"],
                "n_attempts": 1,
                "sandbox": {"provider": "docker"},
            },
        },
    )
    assert launched.status_code == 202, launched.text
    group_id = launched.json()["group_id"]
    job = await session.get(
        JobSubmission, UUID(launched.json()["children"][0]["job_id"])
    )
    _fail(job, stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, job, parent, tmp_path, bundle_storage)
    trial.submitted_by = STRANGER
    newer = await _next_version(session, parent, f"replaced-{grant}")
    member = sa.and_(
        CustomBenchmarkShare.benchmark_id == benchmark_id,
        CustomBenchmarkShare.user_id == STRANGER,
    )
    if grant == "view":
        await session.execute(
            sa.update(CustomBenchmarkShare).where(member).values(can_edit=False)
        )
    if grant == "withdrawn":
        await session.execute(sa.delete(CustomBenchmarkShare).where(member))
    await session.commit()
    presser = as_user("dev-lab" if grant == "stranger" else STRANGER)

    state = await client.get(f"/run-groups/{group_id}/retry-state", headers=presser)
    pressed = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=presser,
        json={
            "idempotency_key": f"press-{grant}",
            "max_replacements": 256,
            "action": "regrade",
        },
    )

    made = await session.scalars(
        sa.select(JobSubmission.task_id).where(
            JobSubmission.retry_of_trial_id == trial.trial_id
        )
    )
    answered = (
        state.status_code,
        state.json().get("regradable_count"),
        pressed.status_code,
        pressed.json().get("skipped_details"),
        made.all(),
    )
    refused: tuple[object, ...] = (200, 0, 202, {f"no task {parent.task_id}": 1}, [])
    assert (
        answered
        == {
            "edit": (200, 1, 202, {}, [newer.task_id]),
            "view": refused,
            "withdrawn": refused,
            "stranger": (404, None, 404, None, []),
        }[grant]
    )
