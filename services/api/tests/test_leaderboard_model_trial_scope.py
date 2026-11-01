"""Committed trial noise does not rebuild audiences whose evidence stays identical."""

import json
from time import perf_counter
from uuid import uuid4

import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import prepare_personal_model_pages
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _round
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_dataset_reads_api import _run, _score
from test_leaderboard_model_consistency import _save
from test_leaderboard_model_membership import _dataset

from ge_api.db.tables import LeaderboardModelSettings, Trial, User
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.services import analyze_rebuild, leaderboard_model_refresh
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


def _private_trial_insert(session, _context, _instances):
    """Match result ingestion, which stamps persisted privacy on the trial INSERT."""
    for row in session.new:
        if isinstance(row, Trial):
            row.owner_only = True


def _catalog_trial_insert(session, _context, _instances):
    """Insert eligible evidence for an identity absent from every configured group."""
    for row in session.new:
        if isinstance(row, Trial):
            assert row.evaluation_config is not None
            row.evaluation_config = {
                **row.evaluation_config,
                "model_name": "catalog-only-model",
            }
            row.model_name = "catalog-only-model"
            row.evaluation_config_digest = public_evaluation_configuration_digest(
                row.evaluation_config
            )


async def _save_audience(session, dataset, tasks, user):
    """Prepare a real matching model row for each public or personal audience."""
    kind = "public" if user == ADMIN else "custom"
    principal = Principal(
        user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR
    )
    context = await _save(
        session, groups.ModelGroupOwner(dataset, principal, kind=kind), tasks
    )
    current = await groups.read_model_settings(session, context)
    return await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=current.task_ids,
            groups=[current.groups[0].model_copy(update={"model_name": "gpt-test"})],
        ),
    )


@pytest.mark.parametrize("noise", ["owner_only", "ungraded"])
async def test_committed_trial_noise_preserves_unaffected_model_pages(
    isolated_engine, monkeypatch, noise
):
    """Warm public and foreign personal pages survive repeated ineligible writes."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    people = (ADMIN, OWNER, STRANGER, "scope-other")
    async with factory() as seed:
        seed.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR)
            for user in people
        )
        await seed.flush()
        dataset, tasks = await _dataset(seed, count=1)
        await _round(seed, tasks, rewards=(0.75,))
        await seed.commit()
    async with factory() as seed:
        ids = []
        for user in people:
            context = await _save_audience(seed, dataset, tasks, user)
            ids.append(context.row.id)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, dataset, people[1:])
    refreshes = []
    original = leaderboard_model_refresh.refresh_model_group_settings

    async def counted(session, row):
        """Record actual model-page preparations during the real owner rebuild."""
        refreshes.append(row.id)
        await original(session, row)

    monkeypatch.setattr(
        leaderboard_model_refresh, "refresh_model_group_settings", counted
    )
    scores = []
    score = groups.score_samples

    async def scored(*args, **kwargs):
        """Count model scorings separately from the owner's other board work."""
        scores.append(True)
        return await score(*args, **kwargs)

    monkeypatch.setattr(groups, "score_samples", scored)
    admissions = []
    admission = leaderboard_model_refresh._model_changed_settings

    async def admitted(session, kind, owner_id, changes):
        """Count executed admission SQL independently of query construction."""

        def counted(_connection, _cursor, _statement, _parameters, _context, _many):
            """Record only statements executed while admitting this changed batch."""
            admissions.append(True)

        sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", counted)
        try:
            return await admission(session, kind, owner_id, changes)
        finally:
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", counted
            )

    monkeypatch.setattr(leaderboard_model_refresh, "_model_changed_settings", admitted)
    samples = []
    for index in range(3):
        async with factory() as before:
            rows = (
                await before.scalars(
                    sa.select(LeaderboardModelSettings).where(
                        LeaderboardModelSettings.id.in_(ids)
                    )
                )
            ).all()
            assert all(not row.dirty and row.aggregate_page is not None for row in rows)
            snapshots = {
                row.id: (row.updated_at, row.aggregate_page, row.aggregate_fingerprint)
                for row in rows
            }
        refreshes.clear()
        scores.clear()
        admissions.clear()
        started = perf_counter()
        async with factory() as writer:
            job = await _run(
                writer, tasks[0], status=RunStatus.SUCCEEDED, submitted_by=OWNER
            )
            if noise == "owner_only":
                job.harbor_job_config = {"owner_only": True}
                sa.event.listen(
                    writer.sync_session, "before_flush", _private_trial_insert
                )
            await _score(
                writer,
                job,
                tasks[0],
                seed=str(uuid4()),
                config_version="1.0.0",
                status=RewardStatus.SCORED
                if noise == "owner_only"
                else RewardStatus.ERRORED,
            )
            committing = perf_counter()
            await writer.commit()
        committed = perf_counter()
        async with factory() as check:
            rows = (
                await check.scalars(
                    sa.select(LeaderboardModelSettings).where(
                        LeaderboardModelSettings.id.in_(ids)
                    )
                )
            ).all()
            dirty = [str(row.id) for row in rows if row.dirty]
        await analyze_rebuild.rebuild_all_marked(factory)
        finished = perf_counter()
        samples.append(
            {
                "index": index,
                "write_s": committing - started,
                "commit_s": committed - committing,
                "write_commit_s": committed - started,
                "rebuild_s": finished - committed,
                "total_s": finished - started,
                "dirty": len(dirty),
                "model_refreshes": len(refreshes),
                "model_scorings": len(scores),
                "model_admission_queries": len(admissions),
            }
        )
        async with factory() as check:
            rows = (
                await check.scalars(
                    sa.select(LeaderboardModelSettings).where(
                        LeaderboardModelSettings.id.in_(ids)
                    )
                )
            ).all()
            unchanged = {
                row.id
                for row in rows
                if (row.updated_at, row.aggregate_page, row.aggregate_fingerprint)
                == snapshots[row.id]
            }
        samples[-1]["cache_parity"] = set(ids) <= unchanged
        if index == 2:
            print(
                "SCOPED_TRIAL_MEASUREMENTS="
                + json.dumps(
                    {
                        "noise": noise,
                        "cache": "warm pages/process/DB after seeding; no flush",
                        "dataset_count": 1,
                        "settings_count": 4,
                        "samples": samples,
                    }
                )
            )
    assert all(
        sample["dirty"] == 0
        and sample["model_refreshes"] == 0
        and sample["model_scorings"] == 0
        and sample["cache_parity"]
        and sample["model_admission_queries"] == (2 if noise == "owner_only" else 0)
        for sample in samples
    )


@pytest.mark.parametrize(
    "change",
    [
        "public_hide",
        "public_reveal",
        "public_insert",
        "public_other_model",
        "public_ungrade",
        "public_digest",
        "public_job_privacy",
        "own_reward",
    ],
)
async def test_committed_evidence_changes_mark_only_eligible_model_audiences(
    isolated_engine, change
):
    """Public evidence marks every audience; private scores mark their owner."""
    from test_dataset_groups import _own_round

    from ge_api.db.tables import TrialReward

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    people = (ADMIN, OWNER, STRANGER, "scope-other")
    async with factory() as seed:
        seed.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR)
            for user in people
        )
        await seed.flush()
        dataset, tasks = await _dataset(seed, count=1)
        public = await _round(seed, tasks, rewards=(0.75,))
        private = await _own_round(seed, dataset, tasks, OWNER)
        if change == "public_reveal":
            trial = await seed.get(Trial, public[0][0])
            assert trial is not None
            trial.owner_only = True
        await seed.commit()
    async with factory() as seed:
        ids = {}
        for user in people:
            context = await _save_audience(seed, dataset, tasks, user)
            ids[user] = context.row.id
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    await prepare_personal_model_pages(factory, dataset, people[1:])
    async with factory() as before:
        snapshots = {
            row.id: (row.updated_at, row.aggregate_page, row.aggregate_fingerprint)
            for row in await before.scalars(
                sa.select(LeaderboardModelSettings).where(
                    LeaderboardModelSettings.id.in_(ids.values())
                )
            )
        }
    async with factory() as writer:
        if change == "own_reward":
            await writer.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id == private[0].trial_id)
                .values(value=0.2)
            )
        elif change in {"public_insert", "public_other_model"}:
            job = await _run(
                writer, tasks[0], status=RunStatus.SUCCEEDED, submitted_by=OWNER
            )
            if change == "public_other_model":
                sa.event.listen(
                    writer.sync_session, "before_flush", _catalog_trial_insert
                )
            await _score(
                writer,
                job,
                tasks[0],
                seed=str(uuid4()),
                config_version="1.0.0",
                value=0.5,
            )
        elif change == "public_ungrade":
            await writer.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id == public[0][0])
                .values(
                    status=RewardStatus.ERRORED,
                    value=None,
                    error="verifier failed",
                    kind="verifier_error",
                )
            )
        elif change == "public_digest":
            trial = await writer.get(Trial, public[0][0])
            assert trial is not None
            trial.task_digest = "sha256:" + "0" * 64
        elif change == "public_job_privacy":
            from ge_api.db.tables import JobSubmission

            job = await writer.get(JobSubmission, public[0][1])
            assert job is not None
            job.harbor_job_config = {"owner_only": True}
        else:
            trial = await writer.get(Trial, public[0][0])
            assert trial is not None
            trial.owner_only = change == "public_hide"
        await writer.commit()
    async with factory() as check:
        rows = (
            await check.scalars(
                sa.select(LeaderboardModelSettings).where(
                    LeaderboardModelSettings.id.in_(ids.values())
                )
            )
        ).all()
        affected = {ids[OWNER]} if change == "own_reward" else set(ids.values())
        assert {row.id for row in rows if row.dirty} == affected
        for row in rows:
            if row.id not in affected:
                assert (
                    row.updated_at,
                    row.aggregate_page,
                    row.aggregate_fingerprint,
                ) == snapshots[row.id]
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as check:
        for user in people[1:]:
            settings_row = await check.get(LeaderboardModelSettings, ids[user])
            assert settings_row is not None
            assert settings_row.dirty == (ids[user] in affected)
    await prepare_personal_model_pages(
        factory, dataset, [user for user in people[1:] if ids[user] in affected]
    )
    async with factory() as check:
        for user, settings_id in ids.items():
            settings_row = await check.get(LeaderboardModelSettings, settings_id)
            assert settings_row is not None and not settings_row.dirty
            assert settings_row.aggregate_page is not None
            item = settings_row.aggregate_page["items"][0]
            if user != OWNER:
                assert str(private[0].trial_id) not in {
                    e["trial_id"] for e in item["evidence"]
                }
            expected = {
                "public_hide": (1.0, None),
                "public_reveal": (0.875, 0.75),
                "public_insert": (0.75, 0.625),
                "public_other_model": (0.875, 0.75),
                "public_ungrade": (1.0, None),
                "public_digest": (1.0, None),
                "public_job_privacy": (1.0, None),
                "own_reward": (0.475, 0.75),
            }[change][user != OWNER]
            assert item["mean_score"] == (
                pytest.approx(expected) if expected is not None else None
            )
        if change == "public_other_model":
            context = await groups.model_group_context(
                check, groups.ModelGroupOwner(dataset, None, kind="public")
            )
            metadata = await groups.read_model_settings(check, context)
            assert "catalog-only-model" in {
                identity.model_name for identity in metadata.models
            }


@pytest.mark.parametrize("regrade", [False, True])
async def test_retry_and_regrade_invalidate_prepared_model_evidence(
    session, users, regrade
):
    """A replacement outside launch membership refreshes its retained root sample."""
    from datetime import timedelta

    from test_custom_benchmark_leaderboard import _launch
    from test_custom_benchmark_rounds_api import FINISHED, _benchmark, _trial
    from test_leaderboard_model_refresh import _settings

    from ge_api.testing import drain_score_queue, worker_sessions

    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    source, original = await _trial(
        session, run, tasks[0], reward=0.2 if regrade else None, failed=not regrade
    )
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await session.refresh(settings)
    assert not settings.dirty
    replacement, final = await _trial(
        session,
        run,
        tasks[0],
        reward=0.6,
        member=False,
        retry_of=None if regrade else source,
        finished_at=FINISHED + timedelta(days=1),
    )
    if regrade:
        replacement.retry_of_trial_id = original.trial_id
        replacement.source_agent_job_id = source.job_id
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    await session.refresh(settings)
    assert settings.dirty
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    await session.refresh(settings)
    assert not settings.dirty
    item = settings.aggregate_page["items"][0]
    assert item["mean_score"] == pytest.approx(0.6)
    assert item["completed_rounds"] == 1
    assert [e["trial_id"] for e in item["evidence"]] == [str(final.trial_id)]


async def test_model_candidate_batch_exceeds_postgres_scalar_bind_limit(session):
    """A large changed batch remains one bound document and round-trips every row."""
    from ge_api.services.dataset_leaderboard import ModelEvidenceChanges

    candidate = (uuid4(), uuid4(), uuid4())
    source = ModelEvidenceChanges((candidate,) * 22_000).source()
    statement = sa.select(sa.func.count()).select_from(source)
    assert len(statement.compile().params) == 1
    assert await session.scalar(statement) == 22_000
