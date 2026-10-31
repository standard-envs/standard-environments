"""Point and population reads retain current evidence grants without recursive seeds."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _replaced_slot,
    _trial,
)

from ge_api.db.tables import TaskShare, Trial
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.jobs import ADDITIONAL_GRADING
from ge_api.services import visibility
from ge_api.testing import statement_log
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def session(isolated_engine):
    """Keep committed grant changes inside one disposable physical database."""
    async with async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )() as writer:
        yield writer


async def _shared(session):
    """Create a private pinned task with a current benchmark View grant."""
    benchmark, tasks = await _benchmark(session, 1)
    tasks[0].visibility = TaskVisibility.PRIVATE
    group = await _group(session, benchmark, tasks)
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=False,
    )
    session.add(grant)
    await session.flush()
    return group, tasks[0], grant


@pytest.mark.parametrize("membership", ["legacy", "attempt"])
async def test_direct_trial_grants_avoid_lineage_and_observe_revocation(
    session, users, membership
):
    """Both canonical seed layouts admit exact rows, then reject a revoked grant."""
    group, task, grant = await _shared(session)
    if membership == "legacy":
        _, trial = await _trial(session, group, task)
    else:
        trial = await _replaced_slot(session, group, task)
    original_name = trial.trial_name
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(trial_name=original_name + "-current")
        .execution_options(synchronize_session=False)
    )
    assert trial.trial_name == original_name
    ids = {trial.trial_id}
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    for actor in (
        principal,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        Principal(user_id="dev-admin", role=Role.ADMIN),
    ):
        with statement_log(session) as statements:
            assert (
                await visibility.readable_trial(
                    session, actor, trial.trial_id, populate_existing=True
                )
                is trial
            )
            assert await visibility.trial_is_visible(session, actor, trial.trial_id)
            assert await visibility.visible_trial_ids(session, actor, ids) == ids
        assert len(statements) == 3
        assert not any("WITH RECURSIVE" in sql for sql in statements)
        assert trial.trial_name == original_name + "-current"
    await session.delete(grant)
    await session.flush()
    with statement_log(session) as statements:
        assert (
            await visibility.readable_trial(session, principal, trial.trial_id) is None
        )
        assert not await visibility.trial_is_visible(session, principal, trial.trial_id)
        assert await visibility.visible_trial_ids(session, principal, ids) == set()
    assert sum("WITH RECURSIVE" in sql for sql in statements) == 3


async def test_inherited_trial_grants_fall_back_without_cross_version_leaks(
    session, users
):
    """Retry and regrade descendants need lineage; changed versions need task access."""
    group, task, _ = await _shared(session)
    source, source_trial = await _trial(session, group, task)
    retry_job, retry = await _trial(session, group, task, retry_of=source, member=False)
    regrade_job, regrade = await _trial(session, group, task, member=False)
    regrade_job.retry_of_trial_id = source_trial.trial_id
    regrade_job.source_agent_job_id = source.job_id
    _, successors = await _benchmark(session, 1)
    successor = successors[0]
    successor.visibility = TaskVisibility.PRIVATE
    successor.org, successor.name, successor.version = task.org, task.name, 2
    _, changed = await _trial(
        session, group, successor, retry_of=retry_job, member=False
    )
    await session.flush()
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    for trial in (retry, regrade):
        with statement_log(session) as statements:
            assert (
                await visibility.readable_trial(session, principal, trial.trial_id)
                is trial
            )
            assert await visibility.trial_is_visible(session, principal, trial.trial_id)
        assert sum("WITH RECURSIVE" in sql for sql in statements) == 2
    ids = {source_trial.trial_id, retry.trial_id, regrade.trial_id, changed.trial_id}
    expected = ids - {changed.trial_id}
    assert await visibility.visible_trial_ids(session, principal, ids) == expected
    assert await visibility.readable_trial(session, principal, changed.trial_id) is None
    assert not await visibility.trial_is_visible(session, principal, changed.trial_id)
    successor.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=successor.task_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    assert await visibility.visible_trial_ids(session, principal, ids) == ids
    assert (
        await visibility.readable_trial(session, principal, changed.trial_id) is changed
    )


@pytest.mark.parametrize("privacy", ["trial", "job"])
async def test_trial_query_privacy_and_retained_purge_rules(session, users, privacy):
    """Neither shared nor admin access overrides private evidence; purge stays distinct."""
    group, task, _ = await _shared(session)
    job, trial = await _trial(session, group, task)
    if privacy == "trial":
        trial.owner_only = True
    else:
        job.harbor_job_config = {"skill_overlay": {"owner_only": True}}
    await session.flush()
    for actor in (
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        Principal(user_id="dev-admin", role=Role.ADMIN),
    ):
        assert await visibility.readable_trial(session, actor, trial.trial_id) is None
        assert not await visibility.trial_is_visible(session, actor, trial.trial_id)
        assert (
            await visibility.visible_trial_ids(session, actor, {trial.trial_id})
            == set()
        )
    job.purged_at = datetime.now(UTC)
    await session.flush()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    assert await visibility.readable_trial(session, owner, trial.trial_id) is trial
    assert not await visibility.trial_is_visible(session, owner, trial.trial_id)
    assert await visibility.visible_trial_ids(session, owner, {trial.trial_id}) == set()
    trial.owner_only = False
    job.harbor_job_config = {}
    await session.flush()
    admin = Principal(user_id="dev-admin", role=Role.ADMIN)
    assert await visibility.trial_is_visible(session, admin, trial.trial_id)
    assert await visibility.visible_trial_ids(session, admin, {trial.trial_id}) == {
        trial.trial_id
    }


async def test_public_and_additional_grading_grants_use_sufficient_query(
    session, users
):
    """Public runs and another user's additional grading retain their original grants."""
    group, task, grant = await _shared(session)
    await session.delete(grant)
    _, source = await _trial(session, group, task, submitted_by=STRANGER)
    grader, grading = await _trial(session, group, task, member=False)
    grader.retry_of_trial_id = source.trial_id
    grader.grading_purpose = ADDITIONAL_GRADING
    _, public_tasks = await _benchmark(session, 1)
    public_tasks[0].visibility = TaskVisibility.BENCHMARK
    _, public = await _trial(session, group, public_tasks[0], member=False)
    await session.flush()
    actor = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    for trial in (grading, public):
        with statement_log(session) as statements:
            assert (
                await visibility.readable_trial(session, actor, trial.trial_id) is trial
            )
            assert await visibility.trial_is_visible(session, actor, trial.trial_id)
            assert await visibility.visible_trial_ids(
                session, actor, {trial.trial_id}
            ) == {trial.trial_id}
        assert len(statements) == 3
        assert not any("WITH RECURSIVE" in sql for sql in statements)


async def test_set_fallback_discards_fast_grants_revoked_between_statements(
    session, users, monkeypatch, isolated_engine
):
    """A concurrent revocation cannot survive as the union of two permission snapshots."""
    group, task, grant = await _shared(session)
    source, direct = await _trial(session, group, task)
    _, descendant = await _trial(session, group, task, retry_of=source, member=False)
    requested = {direct.trial_id, descendant.trial_id}
    benchmark_id = grant.benchmark_id
    await session.commit()
    scalars = session.scalars
    observed = []

    async def revoke_after_fast(query, *args, **kwargs):
        """Commit revocation only after the real sufficient query has returned its rows."""
        rows = list(await scalars(query, *args, **kwargs))
        observed.append((str(query), rows))
        if len(observed) == 1:
            async with async_sessionmaker(isolated_engine)() as changer:
                await changer.execute(
                    sa.delete(CustomBenchmarkShare).where(
                        CustomBenchmarkShare.benchmark_id == benchmark_id,
                        CustomBenchmarkShare.user_id == STRANGER,
                    )
                )
                await changer.commit()
        return rows

    monkeypatch.setattr(session, "scalars", revoke_after_fast)
    actor = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await visibility.visible_trial_ids(session, actor, requested) == set()
    assert len(observed) == 2
    assert "WITH RECURSIVE" not in observed[0][0]
    assert observed[0][1] == [direct.trial_id]
    assert "WITH RECURSIVE" in observed[1][0]
    assert observed[1][1] == []
