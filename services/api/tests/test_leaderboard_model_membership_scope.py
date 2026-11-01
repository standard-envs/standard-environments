"""Launch membership invalidates only audiences whose eligible evidence can change."""

import json
from datetime import timedelta
from decimal import Decimal
from time import perf_counter
from uuid import uuid4

import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import prepare_personal_model_pages
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _round
from test_custom_benchmark_rounds_api import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _slot_revision,
    _trial,
)
from test_custom_benchmark_rounds_api import (
    _group as _benchmark_group,
)
from test_dataset_reads_api import _run, _score
from test_leaderboard_model_membership import _dataset
from test_leaderboard_model_refresh import _settings
from test_leaderboard_model_trial_scope import _catalog_trial_insert, _save_audience

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    DraftRevision,
    DraftRevisionRun,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    RunGroupTaskRevision,
    TaskDraft,
    TrialOutcome,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_rebuild, leaderboard_model_refresh
from ge_api.services import leaderboard_model_groups as groups
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

PEOPLE = (ADMIN, OWNER, STRANGER, "membership-other")


async def _group(session, dataset, task, *, creator=OWNER):
    """Persist a canonical launch's group and task slot in finalization order."""
    seed = uuid4().hex
    group = RunGroup(
        dataset_id=dataset,
        dataset_manifest_digest=_digest(seed),
        submitted_by=creator,
        idempotency_key=seed,
        request_digest=_digest(seed + "request"),
        task_set_digest=_digest(seed + "tasks"),
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
        owner_only=True,
    )
    session.add(group)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    await session.flush()
    session.add_all(
        [
            RunGroupTarget(group_id=group.group_id, ordinal=0, harness="codex"),
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=1
            ),
        ]
    )
    await session.flush()
    session.add(
        RunGroupAttemptSlot(
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=0,
        )
    )
    await session.flush()
    return group


async def _draft(session, task):
    """Retain a contributor's immutable draft revision before launching its slot."""
    draft_id, revision_id = uuid4(), uuid4()
    session.add(
        TaskDraft(
            draft_id=draft_id,
            contributor_id=OWNER,
            org=task.org,
            name=task.name,
            base_task_id=task.task_id,
            current_revision_id=revision_id,
        )
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=task.archive_digest,
        harbor_digest=_digest(str(revision_id)),
        created_by=OWNER,
    )
    session.add(revision)
    await session.flush()
    return revision


async def _seed(factory):
    """Warm one public and three personal preparations over public scored evidence."""
    async with factory() as session:
        session.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR)
            for user in PEOPLE
        )
        await session.flush()
        dataset, tasks = await _dataset(session, count=1)
        tasks[0].contributor_id = OWNER
        await _round(session, tasks, rewards=(0.75,))
        revision = await _draft(session, tasks[0])
        await session.commit()
    async with factory() as session:
        ids = {
            user: (await _save_audience(session, dataset, tasks, user)).row.id
            for user in PEOPLE
        }
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    return dataset, tasks[0], revision, ids


async def _snapshots(factory, ids):
    """Read prepared rows past identity maps, keeping their exact cache contents."""
    async with factory() as session:
        rows = (
            await session.scalars(
                sa.select(LeaderboardModelSettings).where(
                    LeaderboardModelSettings.id.in_(ids.values())
                )
            )
        ).all()
        return {
            row.id: (
                row.dirty,
                row.updated_at,
                row.aggregate_page,
                row.aggregate_fingerprint,
            )
            for row in rows
        }


async def test_repeated_draft_launch_membership_preserves_unrelated_prepared_pages(
    isolated_engine, monkeypatch
):
    """Empty draft launches preserve warmed public and every personal preparation."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, task, revision, ids = await _seed(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    refreshes, scorings = [], []
    requested: list[analyze_rebuild.Owner] = []
    refresh = leaderboard_model_refresh.refresh_model_group_settings
    score = groups.score_samples

    async def counted_refresh(session, row):
        """Count actual model page preparations while retaining all rebuild work."""
        refreshes.append(str(row.id))
        await refresh(session, row)

    async def counted_score(*args, **kwargs):
        """Count the model preparations' real scoring calls."""
        scorings.append(True)
        return await score(*args, **kwargs)

    monkeypatch.setattr(
        leaderboard_model_refresh, "refresh_model_group_settings", counted_refresh
    )
    monkeypatch.setattr(groups, "score_samples", counted_score)
    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", requested.extend)
    samples = []
    for index in range(3):
        before = await _snapshots(factory, ids)
        assert all(not row[0] and row[2] is not None for row in before.values())
        refreshes.clear()
        scorings.clear()
        requested.clear()
        started = perf_counter()
        async with factory() as writer:
            job = await _run(writer, task, status=RunStatus.PENDING, submitted_by=OWNER)
            writer.add(
                DraftRevisionRun(
                    job_id=job.job_id,
                    revision_id=revision.revision_id,
                    digest=revision.harbor_digest,
                )
            )
            run = await _group(writer, dataset, task)
            writer.add_all(
                [
                    RunGroupTaskRevision(
                        group_id=run.group_id,
                        task_id=task.task_id,
                        draft_id=revision.draft_id,
                        revision_id=revision.revision_id,
                        revision_digest=revision.harbor_digest,
                        manifest_digest=revision.manifest_digest,
                    ),
                    RunGroupJob(
                        group_id=run.group_id, task_id=task.task_id, job_id=job.job_id
                    ),
                ]
            )
            committing = perf_counter()
            await writer.commit()
        committed = perf_counter()
        marked = await _snapshots(factory, ids)
        owners = await analyze_rebuild.rebuild_all_marked(factory)
        finished = perf_counter()
        after = await _snapshots(factory, ids)
        samples.append(
            {
                "index": index,
                "write_s": committing - started,
                "commit_s": committed - committing,
                "write_commit_s": committed - started,
                "rebuild_s": finished - committed,
                "total_s": finished - started,
                "dirty": [user for user, key in ids.items() if marked[key][0]],
                "cleared_pages": sum(row[2] is None for row in marked.values()),
                "model_refreshes": len(refreshes),
                "model_scorings": len(scorings),
                "rebuild_owners": owners,
                "requested": [(kind, str(key)) for kind, key in requested],
                "cache_parity": before == after,
            }
        )
    print(
        "MEMBERSHIP_SCOPE_MEASUREMENTS="
        + json.dumps(
            {
                "cache": "warm pages/process/PostgreSQL after seeding; no flush",
                "dataset_count": 1,
                "task_count": 1,
                "settings_count": 4,
                "group_family_pairs_per_setup": 1,
                "samples": samples,
            }
        )
    )
    assert all(
        not sample["dirty"]
        and sample["cleared_pages"] == 0
        and sample["model_refreshes"] == 0
        and sample["model_scorings"] == 0
        and sample["cache_parity"]
        for sample in samples
    )


@pytest.mark.parametrize("source", ["legacy", "execution"])
@pytest.mark.parametrize("lineage", ["root", "continuation", "regrade"])
async def test_eligible_membership_backfill_and_removal_marks_only_its_creator(
    isolated_engine, source, lineage
):
    """Both membership arms admit retained root evidence and remove it again."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, task, _revision, ids = await _seed(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    async with factory() as session:
        run = await _group(session, dataset, task)
        root, original = await _trial(
            session,
            run,
            task,
            model="gpt-test",
            reward=0.6
            if lineage == "root"
            else (0.2 if lineage == "regrade" else None),
            failed=lineage == "continuation",
            member=False,
        )
        root.harbor_job_config = {"owner_only": True}
        original.owner_only = True
        final = original
        if lineage != "root":
            replacement, final = await _trial(
                session,
                run,
                task,
                model="gpt-test",
                reward=0.6,
                member=False,
                retry_of=root if lineage == "continuation" else None,
                finished_at=FINISHED + timedelta(days=1),
            )
            replacement.harbor_job_config = {"owner_only": True}
            final.owner_only = True
            if lineage == "regrade":
                replacement.retry_of_trial_id = original.trial_id
                replacement.source_agent_job_id = root.job_id
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    async with factory() as session:
        outcome = await session.get(TrialOutcome, final.trial_id)
        assert outcome is not None
        assert outcome.eligible and outcome.root_agent_job_id == root.job_id
        if lineage != "root":
            assert outcome.job_id != root.job_id
    before = await _snapshots(factory, ids)
    assert before[ids[OWNER]][2]["items"][0]["completed_rounds"] == 1
    async with factory() as session:
        edge: RunGroupJob | RunGroupAttemptExecution
        if source == "legacy":
            edge = RunGroupJob(
                group_id=run.group_id, task_id=task.task_id, job_id=root.job_id
            )
        else:
            slot = await session.scalar(
                sa.select(RunGroupAttemptSlot).where(
                    RunGroupAttemptSlot.group_id == run.group_id
                )
            )
            assert slot is not None
            edge = RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                group_id=run.group_id,
                task_id=task.task_id,
                job_id=root.job_id,
                attempt_number=0,
            )
        session.add(edge)
        await session.commit()
    marked = await _snapshots(factory, ids)
    assert {key for key, row in marked.items() if row[0]} == {ids[OWNER]}
    assert marked[ids[OWNER]][2] is None
    await analyze_rebuild.rebuild_all_marked(factory)
    assert (await _snapshots(factory, ids))[ids[OWNER]][0]
    await prepare_personal_model_pages(factory, dataset, [OWNER])
    after = await _snapshots(factory, ids)
    assert after[ids[OWNER]][2]["items"][0]["completed_rounds"] == 2
    assert str(final.trial_id) in {
        item["trial_id"] for item in after[ids[OWNER]][2]["items"][0]["evidence"]
    }
    assert all(after[key] == before[key] for user, key in ids.items() if user != OWNER)
    async with factory() as session:
        await session.execute(
            sa.delete(type(edge)).where(type(edge).job_id == root.job_id)
        )
        await session.commit()
    marked = await _snapshots(factory, ids)
    assert {key for key, row in marked.items() if row[0]} == {ids[OWNER]}
    await analyze_rebuild.rebuild_all_marked(factory)
    assert (await _snapshots(factory, ids))[ids[OWNER]][0]
    await prepare_personal_model_pages(factory, dataset, [OWNER])
    after = await _snapshots(factory, ids)
    assert after[ids[OWNER]][2]["items"][0]["completed_rounds"] == 1
    assert all(after[key] == before[key] for user, key in ids.items() if user != OWNER)


@pytest.mark.parametrize("change", ["creator", "dataset", "membership", "delete"])
async def test_group_moves_invalidate_old_and_new_personal_audiences(
    isolated_engine, change
):
    """Moving retained evidence marks both affected creators and no public pages."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, task, _revision, ids = await _seed(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    all_ids = {(dataset, user): key for user, key in ids.items()}
    async with factory() as session:
        other, _tasks = await _dataset(session, count=1)
        original = await session.get(CanonicalDatasetTask, (dataset, 0))
        assert original is not None
        member = {
            column.name: getattr(original, column.name)
            for column in original.__table__.columns
        }
        member["dataset_id"] = other
        await session.execute(
            sa.delete(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == other
            )
        )
        await session.execute(sa.insert(CanonicalDatasetTask).values(member))
        for user in PEOPLE:
            context = await _save_audience(session, other, [task], user)
            all_ids[(other, user)] = context.row.id
        run = await _group(session, dataset, task)
        job, trial = await _trial(session, run, task, model="gpt-test", reward=0.6)
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
        destination = await _group(session, dataset, task, creator=STRANGER)
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    await prepare_personal_model_pages(factory, other, PEOPLE[1:])
    before = await _snapshots(factory, all_ids)
    destination_dataset = other if change == "dataset" else dataset
    destination_creator = OWNER if change == "dataset" else STRANGER
    async with factory() as session:
        if change == "delete":
            await session.execute(
                sa.delete(RunGroup).where(RunGroup.group_id == run.group_id)
            )
        elif change == "membership":
            await session.execute(
                sa.update(RunGroupJob)
                .where(RunGroupJob.job_id == job.job_id)
                .values(group_id=destination.group_id)
            )
        else:
            await session.execute(
                sa.update(RunGroup)
                .where(RunGroup.group_id == run.group_id)
                .values(
                    {"dataset_id": other}
                    if change == "dataset"
                    else {"submitted_by": STRANGER}
                )
            )
        await session.commit()
    expected = {all_ids[(dataset, OWNER)]}
    if change != "delete":
        expected.add(all_ids[(destination_dataset, destination_creator)])
    marked = await _snapshots(factory, all_ids)
    assert {key for key, row in marked.items() if row[0]} == expected
    await analyze_rebuild.rebuild_all_marked(factory)
    for (owner_dataset, creator), key in all_ids.items():
        if key in expected:
            assert (await _snapshots(factory, all_ids))[key][0]
            await prepare_personal_model_pages(factory, owner_dataset, [creator])
    after = await _snapshots(factory, all_ids)
    assert after[all_ids[(dataset, OWNER)]][2]["items"][0]["completed_rounds"] == 1
    if change != "delete":
        moved = after[all_ids[(destination_dataset, destination_creator)]][2]["items"][
            0
        ]
        assert moved["completed_rounds"] == 2
    assert all(after[key] == before[key] for key in before if key not in expected)


async def test_new_public_model_updates_every_audiences_catalog(isolated_engine):
    """Eligible public evidence still updates catalogs outside the selected model."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, task, _revision, ids = await _seed(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    async with factory() as session:
        job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=OWNER)
        sa.event.listen(session.sync_session, "before_flush", _catalog_trial_insert)
        await _score(session, job, task, seed=uuid4().hex, config_version="1.0.0")
        await session.commit()
    marked = await _snapshots(factory, ids)
    assert all(row[0] for row in marked.values())
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, dataset, PEOPLE[1:])
    async with factory() as session:
        for user in PEOPLE:
            principal = Principal(
                user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR
            )
            context = await groups.model_group_context(
                session,
                groups.ModelGroupOwner(
                    dataset, principal, kind="public" if user == ADMIN else "custom"
                ),
            )
            metadata = await groups.read_model_settings(session, context)
            assert "catalog-only-model" in {
                model.model_name for model in metadata.models
            }
            assert context.row is not None
            assert not context.row.dirty
            assert context.row.aggregate_page is not None
            assert context.row.aggregate_page["items"][0][
                "mean_score"
            ] == pytest.approx(0.75)


@pytest.mark.parametrize("source", ["task", "revision"])
async def test_benchmark_membership_removal_keeps_reader_catalog_invalidation(
    isolated_engine, source
):
    """Shared benchmark readers still observe removed slots and revealed sources."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        session.add_all(
            User(user_id=user, role=Role.CONTRIBUTOR) for user in (OWNER, STRANGER)
        )
        await session.flush()
        benchmark, tasks = await _benchmark(session, 2)
        for task in tasks:
            task.visibility = TaskVisibility.BENCHMARK
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=False,
            )
        )
        run = await _benchmark_group(session, benchmark, tasks)
        if source == "revision":
            await _slot_revision(session, run, tasks[1])
        await session.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkTask.task_id == tasks[1].task_id,
            )
        )
        settings, _context = await _settings(session, benchmark, tasks[:1])
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    reader = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    async with factory() as session:
        before = await groups.model_group_context(session, reader)
        assert (tasks[1].task_id in {task.task_id for task in before.tasks}) == (
            source == "task"
        )
        assert before.row is not None
        stamp = before.row.updated_at
    async with factory() as session:
        table = RunGroupTask if source == "task" else RunGroupTaskRevision
        await session.execute(
            sa.delete(table).where(
                table.group_id == run.group_id, table.task_id == tasks[1].task_id
            )
        )
        await session.commit()
    async with factory() as session:
        row = await session.get(LeaderboardModelSettings, settings.id)
        assert row is not None
        assert row.dirty and row.aggregate_page is None and row.updated_at > stamp
        after = await groups.model_group_context(session, reader)
        assert (tasks[1].task_id in {task.task_id for task in after.tasks}) == (
            source == "revision"
        )
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as session:
        row = await session.get(LeaderboardModelSettings, settings.id)
        assert row is not None
        assert not row.dirty and row.aggregate_page is not None
