"""Model invalidation wakes owners without expanding native score projection work."""

import json
from decimal import Decimal
from time import perf_counter
from uuid import uuid4

import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import prepare_personal_model_pages
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_dataset_reads_api import _member, _publication
from test_leaderboard_model_consistency import _save
from test_leaderboard_model_refresh import _settings

from ge_api.db.tables import (
    CanonicalDatasetTask,
    JobSubmission,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupTask,
    ScoreRefreshQueue,
    TrialOutcome,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_rebuild, owned_run_deletion, score_projection
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import SyncResource, readable_resources
from ge_core.ports.identity import Principal, Role


async def _personal(session, family_count):
    """Prepare a contributor's dataset selection with private launched evidence."""
    seed = uuid4().hex
    dataset = await _publication(session, name=seed, seed=seed, task_count=family_count)
    tasks = [
        await _member(session, dataset, ordinal=index, seed=seed)
        for index in range(family_count)
    ]
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset)
        .values(app_identities=[])
    )
    run = RunGroup(
        dataset_id=dataset,
        dataset_manifest_digest=_digest(seed),
        submitted_by=OWNER,
        idempotency_key=seed,
        request_digest=_digest(seed + "request"),
        task_set_digest=_digest(seed + "tasks"),
        n_attempts=1,
        selected_task_count=family_count,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=family_count,
        environment="docker",
        owner_only=True,
    )
    session.add(run)
    await session.flush()
    session.add_all(
        RunGroupTask(
            group_id=run.group_id,
            ordinal=index,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
        for index, task in enumerate(tasks)
    )
    await session.flush()
    jobs = []
    for task in tasks:
        job, trial = await _trial(session, run, task, reward=0.75)
        trial.owner_only = True
        jobs.append(job.job_id)
    owner = groups.ModelGroupOwner(
        dataset, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), kind="custom"
    )
    context = await _save(session, owner, tasks)
    return context, tasks, jobs


async def _outcomes(session, jobs):
    """Read complete stored outcomes, including projection times, for exact parity."""
    return list(
        (
            await session.execute(
                sa.select(*TrialOutcome.__table__.columns)
                .where(TrialOutcome.job_id.in_(jobs))
                .order_by(TrialOutcome.trial_id)
            )
        ).all()
    )


@pytest.mark.parametrize("family_count", [1, 8])
@pytest.mark.parametrize("repeat", range(3))
async def test_owned_run_delete_projects_only_its_native_family(
    isolated_engine, monkeypatch, tmp_path, family_count, repeat
):
    """A real owner deletion stays bounded by its changed family and rebuilds safely."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add_all(
            User(user_id=user, role=role)
            for user, role in (
                (OWNER, Role.CONTRIBUTOR),
                (ADMIN, Role.ADMIN),
                (STRANGER, Role.CONTRIBUTOR),
            )
        )
        await seed.flush()
        context, tasks, jobs = await _personal(seed, family_count)
        control, _, control_jobs = await _personal(seed, 1)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, context.owner.owner_id, [OWNER])
    await prepare_personal_model_pages(factory, control.owner.owner_id, [OWNER])
    async with factory() as before:
        row = await before.get(LeaderboardModelSettings, context.row.id)
        untouched = await before.get(LeaderboardModelSettings, control.row.id)
        assert row is not None
        assert untouched is not None
        assert row.aggregate_page is not None
        assert row.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.75)
        snapshot = (
            untouched.updated_at,
            untouched.aggregate_page,
            untouched.aggregate_fingerprint,
        )
        outcomes = await _outcomes(before, [*jobs[1:], *control_jobs])
        eligible = await owned_run_deletion._eligible(before, OWNER, jobs[:1])
        assert [job.job_id for job in eligible] == jobs[:1]
    calls, commits, commit_wall = [], [], []
    requested: list[analyze_rebuild.Owner] = []
    project_family, project_pending = (
        score_projection.project_family,
        score_projection.project_pending,
    )

    async def project(session, org, name, scope=None, **kwargs):
        """Measure native projection while executing its complete real work."""
        calls.append((org, name, scope))
        return await project_family(session, org, name, scope, **kwargs)

    async def pending(session):
        """Record queue size and the real before-commit projection wall time."""
        await session.flush()
        queued = await session.scalar(
            sa.select(sa.func.count()).select_from(ScoreRefreshQueue)
        )
        started = perf_counter()
        await project_pending(session)
        commits.append((queued, perf_counter() - started))

    async def no_files(*_args):
        """Keep storage deletion hermetic while retaining real database deletion."""
        return 0

    async def no_live_relay(_job: JobSubmission, _phase: str) -> None:
        """Represent missing live relay data when purging is stubbed in this test."""
        return None

    monkeypatch.setattr(score_projection, "project_family", project)
    monkeypatch.setattr(score_projection, "project_pending", pending)
    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", requested.extend)
    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", no_files)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", no_files)
    async with factory() as writer:
        commit = writer.commit

        async def measured_commit():
            """Measure the complete production session commit, including its hooks."""
            started = perf_counter()
            await commit()
            commit_wall.append(perf_counter() - started)

        monkeypatch.setattr(writer, "commit", measured_commit)
        preview = await owned_run_deletion.preview_owned_deletion(
            writer, OWNER, jobs[:1]
        )
        await writer.commit()
        started = perf_counter()
        result = await owned_run_deletion.delete_owned_runs(
            writer,
            OWNER,
            preview["preview_token"],
            live_relay_store=no_live_relay,
            data_root=tmp_path,
        )
        await writer.commit()
        elapsed = perf_counter() - started
    print(
        "MODEL_QUEUE_MEASUREMENT "
        + json.dumps(
            {
                "repeat": repeat,
                "selected_families": family_count,
                "changed_families": 1,
                "projection_calls": len(calls),
                "full_family_calls": sum(scope is None for _, _, scope in calls),
                "queued_before_commit": [count for count, _ in commits],
                "projection_commit_seconds": [seconds for _, seconds in commits],
                "commit_wall_seconds": commit_wall,
                "delete_seconds": elapsed,
                "cache": "prepared model cache; warm PostgreSQL; fresh dataset",
            }
        )
    )
    assert result["deleted_job_ids"] == jobs[:1] and not result["failed_job_ids"]
    assert [(org, name) for org, name, _ in calls] == [(tasks[0].org, tasks[0].name)]
    assert all(scope is not None for _, _, scope in calls)
    assert max(count for count, _ in commits) == 2
    assert set(requested) == {("dataset", context.owner.owner_id)}
    async with factory() as check:
        row = await check.get(LeaderboardModelSettings, context.row.id)
        untouched = await check.get(LeaderboardModelSettings, control.row.id)
        assert row is not None
        assert untouched is not None
        assert row.dirty and row.aggregate_page is None
        assert (
            untouched.updated_at,
            untouched.aggregate_page,
            untouched.aggregate_fingerprint,
        ) == snapshot
        assert await _outcomes(check, [*jobs[1:], *control_jobs]) == outcomes
        reader = await DatabasePrincipalRepository.read_principal(check, STRANGER)
        assert reader is not None
        assert (
            await readable_resources(
                check, reader, [SyncResource(kind="model_group_settings", id=row.id)]
            )
            == []
        )
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as check:
        invalidated_row = await check.get(LeaderboardModelSettings, context.row.id)
        assert invalidated_row is not None
        assert invalidated_row.dirty
    await prepare_personal_model_pages(factory, context.owner.owner_id, [OWNER])
    async with factory() as check:
        row = await check.get(LeaderboardModelSettings, context.row.id)
        assert row is not None
        current = await groups.model_group_context(check, context.owner)
        assert not row.dirty and row.aggregate_page is not None
        assert row.aggregate_fingerprint == await groups._fingerprint(check, current)
        assert row.aggregate_page["items"][0]["completed_rounds"] == 0
        fresh = await groups.model_group_page(
            check, current, include_usage=False, use_prepared=False
        )
        prepared = await groups.model_group_page(check, current, include_usage=False)
        assert prepared.computed_at == row.computed_at
        assert fresh.computed_at is None
        assert prepared.model_dump(exclude={"computed_at"}) == fresh.model_dump(
            exclude={"computed_at"}
        )

        async def forbidden(*_args, **_kwargs):
            """Require the rebuilt creator page to reuse its prepared cache."""
            raise AssertionError("live score read")

        monkeypatch.setattr(groups, "score_samples", forbidden)
        assert (await groups.model_group_page(check, current)).total == 1


async def test_auth_wakes_are_commit_coalesced_and_transaction_local(
    isolated_engine, monkeypatch
):
    """Owner wakes follow outer commits and survive neither rollback nor pool reuse."""
    pooled = create_async_engine(isolated_engine.url, pool_size=1, max_overflow=0)
    factory = async_sessionmaker(pooled, expire_on_commit=False, autoflush=False)
    requested: list[analyze_rebuild.Owner] = []

    async def forbidden(*_args, **_kwargs):
        """Reject artificial score work for authorization-only writes."""
        raise AssertionError("authorization change projected score history")

    try:
        async with factory() as seed:
            seed.add_all(
                User(user_id=user, role=Role.CONTRIBUTOR) for user in (OWNER, STRANGER)
            )
            await seed.flush()
            benchmark, tasks = await _benchmark(seed, 2)
            control, control_tasks = await _benchmark(seed, 2)
            settings, _ = await _settings(seed, benchmark, tasks)
            untouched, _ = await _settings(seed, control, control_tasks)
            await seed.commit()
        await analyze_rebuild.rebuild_all_marked(factory)
        monkeypatch.setattr(analyze_rebuild, "start_rebuilds", requested.extend)
        monkeypatch.setattr(score_projection, "project_family", forbidden)
        async with factory() as writer:
            backend = await writer.scalar(sa.select(sa.func.pg_backend_pid()))
            writer.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=STRANGER,
                    granted_by=OWNER,
                    can_edit=False,
                )
            )
            await writer.flush()
            async with writer.begin_nested() as savepoint:
                writer.add(
                    CustomBenchmarkShare(
                        benchmark_id=control.benchmark_id,
                        user_id=STRANGER,
                        granted_by=OWNER,
                        can_edit=False,
                    )
                )
                await writer.flush()
                await savepoint.rollback()
            async with writer.begin_nested():
                await writer.execute(
                    sa.update(CustomBenchmarkShare)
                    .where(CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id)
                    .values(can_edit=True)
                )
            assert (
                await writer.scalar(
                    sa.select(sa.func.count()).select_from(ScoreRefreshQueue)
                )
                == 0
            )
            assert requested == []
            await writer.commit()
        assert requested == [("benchmark", benchmark.benchmark_id)]
        async with factory() as recycled:
            assert await recycled.scalar(sa.select(sa.func.pg_backend_pid())) == backend
            assert (
                await recycled.scalar(
                    sa.text("SELECT current_setting('ge.model_rebuild_owners', true)")
                )
                == ""
            )
            row = await recycled.get(LeaderboardModelSettings, settings.id)
            other = await recycled.get(LeaderboardModelSettings, untouched.id)
            assert row is not None
            assert other is not None
            assert row.dirty and row.aggregate_page is None
            assert not other.dirty and other.aggregate_page is not None
            recycled.add(
                CustomBenchmarkShare(
                    benchmark_id=control.benchmark_id,
                    user_id=STRANGER,
                    granted_by=OWNER,
                    can_edit=False,
                )
            )
            await recycled.flush()
            await recycled.rollback()
            await recycled.commit()
        assert requested == [("benchmark", benchmark.benchmark_id)]
        await analyze_rebuild.rebuild_all_marked(factory)
        async with pooled.begin() as external:
            await external.execute(
                sa.delete(CustomBenchmarkShare).where(
                    CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id
                )
            )
        assert requested == [("benchmark", benchmark.benchmark_id)]
        async with factory() as check:
            assert await analyze_rebuild.rebuild_all_marked(factory) == 1
            check.expire_all()
            row = await check.get(LeaderboardModelSettings, settings.id)
            assert row is not None
            assert not row.dirty and row.aggregate_page is not None
        requested.clear()
        async with factory() as principal_change:
            await principal_change.execute(
                sa.update(User).where(User.user_id == OWNER).values(is_active=False)
            )
            assert (
                await principal_change.scalar(
                    sa.select(sa.func.count()).select_from(ScoreRefreshQueue)
                )
                == 0
            )
            await principal_change.commit()
        assert sorted(requested) == sorted(
            [
                ("benchmark", benchmark.benchmark_id),
                ("benchmark", control.benchmark_id),
            ]
        )
        assert await DatabasePrincipalRepository(factory).principal_for(OWNER) is None
    finally:
        await pooled.dispose()
