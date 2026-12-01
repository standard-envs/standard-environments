"""A real owner deletion stays in its family and reaches the next personal read."""

from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _digest,
    _trial,
)
from dataset_reads_api_support import _member, _publication
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_leaderboard_model_consistency import _save

from ge_api.db.tables import (
    CanonicalDatasetTask,
    JobSubmission,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupTask,
    TrialOutcome,
    User,
)
from ge_api.services import analyze_rebuild, owned_run_deletion, score_projection
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.analyze_parts import marks_of
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import ModelPageSelection, readable_pages
from ge_api.testing import stored_setup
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
    # Trials and the setup save commit apart, as ingest and the save route write them:
    # one transaction would project the trials' families after the save's marks began.
    await session.commit()
    context = await _save(session, owner, tasks)
    await session.commit()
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
async def test_owned_run_delete_reaches_the_next_personal_read(
    isolated_engine, monkeypatch, tmp_path, family_count
):
    """Deletion projects its one family and leaves others alone; the creator's setup is
    marked, and no read is served the page that covers the deleted trial."""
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
    async with factory() as before:
        current = await groups.model_group_context(before, context.owner)
        page = await groups.model_group_page(before, current)
        assert page.items[0].mean_score == pytest.approx(0.75)
        outcomes = await _outcomes(before, [*jobs[1:], *control_jobs])
    calls = []
    project_family = score_projection.project_family

    async def project(session, org, name, scope=None, **kwargs):
        """Record each native projection while executing its complete real work."""
        calls.append((org, name, scope))
        return await project_family(session, org, name, scope, **kwargs)

    async def no_files(*_args):
        """Keep storage deletion hermetic while retaining real database deletion."""
        return 0

    async def no_live_relay(_job: JobSubmission, _phase: str) -> None:
        """Represent missing live relay data when purging is stubbed in this test."""
        return None

    monkeypatch.setattr(score_projection, "project_family", project)
    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", no_files)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", no_files)
    async with factory() as writer:
        preview = await owned_run_deletion.preview_owned_deletion(
            writer, OWNER, jobs[:1]
        )
        await writer.commit()
        result = await owned_run_deletion.delete_owned_runs(
            writer,
            OWNER,
            preview["preview_token"],
            live_relay_store=no_live_relay,
            data_root=tmp_path,
        )
        await writer.commit()
    assert result["deleted_job_ids"] == jobs[:1] and not result["failed_job_ids"]
    assert [(org, name) for org, name, _ in calls] == [(tasks[0].org, tasks[0].name)]
    assert all(scope is not None for _, _, scope in calls)
    async with factory() as check:
        assert await _outcomes(check, [*jobs[1:], *control_jobs]) == outcomes
        row = await check.get(LeaderboardModelSettings, context.row.id)
        assert row is not None
        stored = await stored_setup(check, row)
        assert row.dirty and await marks_of(check, [stored.board_id])
        selection = ModelPageSelection(settings_id=row.id, owner="dataset")
        for user in (STRANGER, OWNER):
            reader = await DatabasePrincipalRepository.read_principal(check, user)
            assert reader is not None
            assert await readable_pages(check, reader, [selection]) == []
        current = await groups.model_group_context(check, context.owner)
        assert (await groups.model_group_page(check, current)).items[
            0
        ].completed_rounds == 0
