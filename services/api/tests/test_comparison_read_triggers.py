"""Comparison source invalidation follows activation and ordered counter locking."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_comparison_reads import _ready, _seed
from test_custom_benchmark_rounds_api import OWNER

from ge_api.db.tables import (
    AnalyzeGroupStats,
    ComparisonRead,
    ComparisonSourceVersion,
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    ScoreRefreshQueue,
    Trial,
    TrialReward,
)
from ge_api.services.score_projection import project_family


async def _source_version(session, benchmark_id):
    """Read a durable counter without requiring any registered comparison view."""
    return await session.scalar(
        sa.select(ComparisonSourceVersion.version).where(
            ComparisonSourceVersion.benchmark_id == benchmark_id
        )
    )


async def _unscoped_ancestor(session, job, trial):
    """Retain a historical attempt whose descendant alone identifies its task."""
    ancestor = JobSubmission(
        kind=job.kind,
        status=job.status,
        environment=job.environment,
        submitted_by=OWNER,
        harbor_job_config={},
    )
    session.add(ancestor)
    await session.flush()
    session.add(Job(job_id=ancestor.job_id, harbor_payload={}))
    await session.flush()
    result = Trial(
        trial_id=uuid4(),
        job_id=ancestor.job_id,
        trial_name="unscoped-lineage-ancestor",
        task_name="unindexed-task",
        agent_name=trial.agent_name,
        credential_source=trial.credential_source,
        submitted_by=OWNER,
        harbor_payload={},
    )
    session.add(result)
    await session.flush()
    return ancestor, result


@pytest.mark.parametrize(
    ("edge", "source"),
    [
        ("retry_of_job_id", "job"),
        ("retry_of_trial_id", "job"),
        ("retry_of_trial_id", "reward"),
    ],
)
async def test_retry_lineage_invalidates_only_descendant_benchmark(
    session, users, edge, source
):
    """Two unscoped retry ancestors reach the scored leaf without dirtying peers."""
    benchmark, _task, _group, leaf, trial = await _seed(session)
    root, root_trial = await _unscoped_ancestor(session, leaf, trial)
    middle, middle_trial = await _unscoped_ancestor(session, leaf, trial)
    for child, parent, parent_trial in (
        (middle, root, root_trial),
        (leaf, middle, middle_trial),
    ):
        setattr(
            child,
            edge,
            parent.job_id if edge == "retry_of_job_id" else parent_trial.trial_id,
        )
    await session.flush()
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    _selection, affected = await _ready(session, benchmark)
    other, *_rest = await _seed(session)
    _other_selection, unaffected = await _ready(session, other)
    before = (
        affected.generation,
        await _source_version(session, benchmark.benchmark_id),
    )
    control = (
        unaffected.generation,
        await _source_version(session, other.benchmark_id),
    )
    if source == "job":
        root.finished_at = trial.finished_at
    else:
        session.add(
            TrialReward(trial_id=root_trial.trial_id, dimension="retry", value=0.75)
        )
    await session.flush()
    await session.refresh(affected)
    await session.refresh(unaffected)
    assert affected.generation > before[0]
    assert await _source_version(session, benchmark.benchmark_id) > before[1]
    assert (
        unaffected.generation,
        await _source_version(session, other.benchmark_id),
    ) == control
    assert (
        affected.document
        == unaffected.document
        == {"version": 1, "marker": "published"}
    )


async def test_source_invalidation_follows_database_activation(session, users):
    """Disabled grading writes skip counters; activation tracks even unviewed data."""
    benchmark, _task, _group, _job, trial = await _seed(session)
    assert not await session.scalar(
        sa.text("SELECT enabled FROM sync_authorization_epoch WHERE id=1")
    )
    baseline = await _source_version(session, benchmark.benchmark_id)
    assert baseline == 0
    for enabled in (False, True, False):
        await session.execute(
            sa.text("SELECT set_sync_authorization_enabled(:enabled)"),
            {"enabled": enabled},
        )
        await session.execute(
            sa.insert(TrialReward).values(
                trial_id=trial.trial_id, dimension="activation", value=0.5
            )
        )
        await session.execute(
            sa.update(TrialReward)
            .where(
                TrialReward.trial_id == trial.trial_id,
                TrialReward.dimension == "activation",
            )
            .values(value=0.75)
        )
        await session.execute(
            sa.delete(TrialReward).where(
                TrialReward.trial_id == trial.trial_id,
                TrialReward.dimension == "activation",
            )
        )
        if enabled:
            baseline = (baseline or 0) + 3
        assert await _source_version(session, benchmark.benchmark_id) == baseline
        assert (
            await session.scalar(sa.select(sa.func.count(ComparisonRead.snapshot_id)))
            == 0
        )


async def test_counter_upserts_follow_benchmark_order(session, users):
    """A shared trial's counters lock in UUID order despite descending heap order."""
    benchmark, task, _group, _job, trial = await _seed(session)
    benchmark_ids = [benchmark.benchmark_id, UUID(int=2), UUID(int=1)]
    for benchmark_id in benchmark_ids[1:]:
        session.add(
            CustomBenchmark(
                benchmark_id=benchmark_id,
                owner_id=OWNER,
                name=f"ordered-{benchmark_id}",
                domain_keys=benchmark.domain_keys,
                capability_keys=benchmark.capability_keys,
                taxonomy_version=benchmark.taxonomy_version,
            )
        )
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        await session.flush()
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    await session.execute(
        sa.text(
            "CREATE TEMP TABLE counter_visits "
            "(position bigint GENERATED ALWAYS AS IDENTITY, benchmark_id uuid) "
            "ON COMMIT DROP"
        )
    )
    await session.execute(
        sa.text("""
CREATE FUNCTION pg_temp.record_counter_visit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO counter_visits(benchmark_id) VALUES (NEW.benchmark_id);
 RETURN NEW;
END $$
""")
    )
    await session.execute(
        sa.text(
            "CREATE TRIGGER record_counter_visit AFTER INSERT OR UPDATE "
            "ON comparison_source_versions FOR EACH ROW "
            "EXECUTE FUNCTION pg_temp.record_counter_visit()"
        )
    )
    await session.execute(sa.text("SET LOCAL enable_indexscan=off"))
    await session.execute(sa.text("SET LOCAL enable_bitmapscan=off"))
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.75)
    )
    visited = list(
        await session.scalars(
            sa.text("SELECT benchmark_id FROM counter_visits ORDER BY position")
        )
    )
    assert visited == sorted(benchmark_ids)


async def test_a_score_projection_dirties_the_published_comparison(session, users):
    """Leaderboards read stored outcomes, so a projection must rebuild the page."""
    benchmark, task, _group, _job, _trial = await _seed(session)
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    _selection, row = await _ready(session, benchmark)
    generation = row.generation
    await project_family(session, task.org, task.name)
    await session.refresh(row)
    assert row.generation == generation + 1
    assert row.dirty_since is not None


async def test_a_failed_projection_dirties_the_published_comparison(session, users):
    """A page built while its family was queued says "updating"; the failure writes
    no outcome, so marking the queue row failed must rebuild it as stale."""
    benchmark, task, _group, _job, _trial = await _seed(session)
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await session.flush()
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    _selection, row = await _ready(session, benchmark)
    generation = row.generation
    await session.execute(
        sa.update(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.task_name == task.name)
        .values(failed_at=datetime.now(UTC), last_error="RuntimeError")
    )
    await session.refresh(row)
    assert row.generation == generation + 1
    assert row.dirty_since is not None


async def test_an_empty_successful_projection_dirties_the_published_comparison(
    session, users
):
    """A family whose last trials were deleted projects no outcome, so a successful
    projection (it deletes the family's queue rows) must rebuild an "updating" page."""
    benchmark, task, _group, _job, _trial = await _seed(session)
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await session.flush()
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    _selection, row = await _ready(session, benchmark)
    generation = row.generation
    await session.execute(
        sa.delete(ScoreRefreshQueue).where(ScoreRefreshQueue.task_name == task.name)
    )
    await session.refresh(row)
    assert row.generation == generation + 1
    assert row.dirty_since is not None
    assert row.document is not None


async def test_refreshed_board_dirties_comparison_reads(session, users):
    """Storing or replacing a group's board and page dirties its benchmark's documents
    without erasing them, and leaves another benchmark's alone."""
    benchmark, *_rest = await _seed(session)
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    _selection, row = await _ready(session, benchmark)
    other, *_rest = await _seed(session)
    _other_selection, unaffected = await _ready(session, other)
    before = (row.generation, await _source_version(session, benchmark.benchmark_id))
    control = unaffected.generation
    stored = AnalyzeGroupStats(
        benchmark_id=benchmark.benchmark_id,
        group_id=uuid4(),
        partition_id="",
        trial_ids=[],
        run_group_ids=[],
        document={},
    )
    session.add(stored)
    await session.flush()
    await session.refresh(row)
    assert row.generation > before[0]
    assert await _source_version(session, benchmark.benchmark_id) > before[1]
    generation = row.generation
    await session.delete(stored)
    await session.flush()
    await session.refresh(row)
    await session.refresh(unaffected)
    assert row.generation > generation
    assert row.document == {"version": 1, "marker": "published"}
    assert unaffected.generation == control
