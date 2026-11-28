"""Shared evidence authorization stays bounded and fresh for batched reads."""

import uuid

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group
from test_group_void_rerun import _shared_job, _slots

from ge_api.db.tables import JobSubmission, RunGroupJob, Trial
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.run_groups import RunGroupNotFound, read_run_groups
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def test_shared_batch_authorization_is_bounded_and_fresh(session, users):
    """Multiple shared groups use one grant lookup before the values and one after,
    and observe subsequent revocation."""
    benchmark, tasks = await _benchmark(session, 1)
    groups = [await _group(session, benchmark, tasks) for _ in range(3)]
    ids = [group.group_id for group in groups]
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=False,
    )
    session.add(grant)
    await session.flush()
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    statements = []

    def count(_conn, _cursor, statement, *_args):
        """Record actual grant SQL issued by evidence reads."""
        if "custom_benchmark_shares" in statement:
            statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        one = await read_run_groups(session, ids[:1], principal)
        assert [group.group_id for group in one] == ids[:1]
        assert len(statements) == 2
        statements.clear()
        requested = [ids[2], ids[0], ids[1], ids[2]]
        batch = await read_run_groups(session, requested, principal)
        assert [group.group_id for group in batch] == requested
        assert len(statements) == 2
        statements.clear()
        await read_run_groups(
            session, ids, Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        )
        await read_run_groups(session, [], principal)
        assert not statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    await session.delete(grant)
    await session.flush()
    with pytest.raises(RunGroupNotFound):
        await read_run_groups(session, ids, principal)


async def test_shared_batch_with_trials_bounds_grant_lookups_and_still_withholds(
    session, users
):
    """A batch read looks up grants once before the values and once after, and a trial
    the reader cannot open still withholds its own group's trial-derived values."""
    benchmark, tasks = await _benchmark(session, 1)
    groups = [await _group(session, benchmark, tasks) for _ in range(2)]
    trials = [
        (await _shared_job(session, group, tasks[0], rewards=(1.0,), voids=0))[1][0]
        for group in groups
    ]
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    ids = [group.group_id for group in groups]
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    statements = []

    def count(_conn, _cursor, statement, *_args):
        """Record actual grant SQL issued by evidence reads."""
        if "custom_benchmark_shares" in statement:
            statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        reads = await read_run_groups(session, ids, principal)
        assert [read.trial_data_visible for read in reads] == [True, True]
        assert len(statements) == 2
        statements.clear()
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trials[0].trial_id)
            .values(owner_only=True)
        )
        reads = await read_run_groups(session, ids, principal)
        assert [read.trial_data_visible for read in reads] == [False, True]
        assert reads[0].retained_metrics is None
        assert len(statements) == 2
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)


async def test_a_share_revoked_while_values_are_calculated_refuses_the_read(
    session, users, monkeypatch
):
    """A share deleted after the first grant lookup and before the second refuses the
    single and the batched read, so no value calculated under it reaches the reader."""
    from ge_api.services import run_groups

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    await _shared_job(session, group, tasks[0], rewards=(1.0,), voids=0)
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    calculate = run_groups._calculated_reads

    async def calculate_then_revoke(session, groups, *, principal):
        """Calculate the values, then delete the reader's share before the recheck."""
        reads = await calculate(session, groups, principal=principal)
        await session.execute(
            sa.delete(CustomBenchmarkShare).where(
                CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkShare.user_id == STRANGER,
            )
        )
        await session.flush()
        return reads

    for read in (
        lambda: run_groups.read_run_group(session, group.group_id, principal),
        lambda: read_run_groups(session, [group.group_id], principal),
    ):
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=False,
            )
        )
        await session.flush()
        assert await read()
        monkeypatch.setattr(run_groups, "_calculated_reads", calculate_then_revoke)
        with pytest.raises(RunGroupNotFound):
            await read()
        monkeypatch.setattr(run_groups, "_calculated_reads", calculate)


async def test_owner_batch_with_trialless_job_still_checks_job_visibility(
    session, users
):
    """An owner group holding a trial-less job still runs `_hidden_jobs`."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job = JobSubmission(
        job_id=uuid.uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=tasks[0].task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=group.group_id, task_id=tasks[0].task_id, job_id=job.job_id
        )
    )
    await _slots(session, group, tasks[0], job, 1)
    await session.flush()
    statements = []

    def count(_conn, _cursor, statement, *_args):
        """Record actual grant SQL issued when checking a trial-less owner group."""
        if "custom_benchmark_shares" in statement:
            statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        reads = await read_run_groups(
            session, [group.group_id], Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        )
        assert [read.trial_data_visible for read in reads] == [True]
        assert len(statements) == 2
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)


async def test_owner_batch_with_foreign_private_trialless_job_is_withheld(
    session, users
):
    """An owner group holding a foreign owner_only trial-less job is withheld."""
    from test_custom_benchmark_rounds_api import STRANGER

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    foreign_job = JobSubmission(
        job_id=uuid.uuid4(),
        kind="harbor_run",
        submitted_by=STRANGER,
        task_id=tasks[0].task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={"owner_only": True},
    )
    session.add(foreign_job)
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=group.group_id, task_id=tasks[0].task_id, job_id=foreign_job.job_id
        )
    )
    await _slots(session, group, tasks[0], foreign_job, 1)
    await session.flush()

    reads = await read_run_groups(
        session, [group.group_id], Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    )
    assert [(read.trial_data_visible, read.retained_metrics) for read in reads] == [
        (False, None)
    ]
