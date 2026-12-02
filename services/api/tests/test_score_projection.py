"""Stored outcomes match the live eligibility rules, keep every grade, project in the
writing transaction, and never cost a write when the projection fails."""

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    _benchmark,
    _group,
    _trial,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    JobSubmission,
    ScoreRefreshQueue,
    TrialOutcome,
    TrialReward,
)
from ge_api.services import score_projection
from ge_api.services.retained_metrics import (
    RETAINED_METRIC_FIELDS,
    RETAINED_METRIC_LABELS,
    retained_metric_columns,
)
from ge_core.models.trial import RewardStatus


def _sessions(session):
    """Worker sessions that share the test's rolled-back connection."""
    return async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )


async def _family(session):
    """One benchmark task and a launch group for it."""
    benchmark, tasks = await _benchmark(session, 1)
    return benchmark, tasks[0], await _group(session, benchmark, tasks)


async def _outcome(session, trial) -> TrialOutcome:
    """The stored outcome row of `trial`."""
    return await session.scalar(
        sa.select(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .execution_options(populate_existing=True)
    )


async def _regrade(session, group, task, original, *, reward, status, at):
    """A grader rerun of `original`, as `ensure_regrade_job` records one."""
    job, trial = await _trial(session, group, task, reward=None, member=False)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(retry_of_trial_id=original.trial_id, submitted_at=at, status=status)
    )
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=reward,
            status=RewardStatus.SCORED if reward is not None else RewardStatus.ERRORED,
            # Ingest's shape for a grader that gave up: message, kind and attempts.
            **(
                {}
                if reward is not None
                else {"error": "judge timed out", "kind": "aggregate", "attempts": 3}
            ),
        )
    )
    await session.flush()
    return job, trial


def test_job_eligibility_is_read_once_per_job():
    """The shared completed-run rule is one materialized job read.
    A per-trial count would scan a large job once for every trial."""
    sql = str(
        score_projection._family_statement("acme", "task", None).compile(
            dialect=postgresql.dialect()
        )
    )
    folded = " ".join(sql.split())
    assert "job_inventory" not in folded
    assert "family_jobs AS MATERIALIZED" in folded


async def _commit(session):
    """Commit through an app session sharing the test transaction, as a request or
    the worker does, so its before-commit hook projects the queued changes."""
    async with _sessions(session)() as committing, committing.begin():
        await committing.execute(sa.select(1))


async def _queued(session, task):
    """The queue rows still held for `task`'s family."""
    return (
        await session.scalars(
            sa.select(ScoreRefreshQueue)
            .where(ScoreRefreshQueue.task_name == task.name)
            .execution_options(populate_existing=True)
        )
    ).all()


def test_stored_retained_columns_are_the_aggregated_fields():
    """A new retained-usage field fails here until stored outcomes keep it too."""
    stored = [
        column.name.removeprefix("retained_")
        for column in TrialOutcome.__table__.columns
        if column.name.startswith("retained_")
    ]
    assert stored == [*RETAINED_METRIC_FIELDS, *RETAINED_METRIC_LABELS]


def test_every_aggregated_retained_column_is_stored():
    """Each column a round aggregates from a lineage's retained metrics, labels
    included, has a stored column, so the stored reader can rebuild that object."""
    lineage = sa.table(
        "lineage",
        sa.column("retained_metrics", JSONB),
        sa.column("cost_usd", sa.Float),
    )
    aggregated = {column.name for column in retained_metric_columns(lineage)}
    stored = {c.name for c in TrialOutcome.__table__.columns}
    assert aggregated <= stored


def test_stored_pricing_basis_lists_each_basis_in_a_fixed_order():
    """A lineage with several pricing bases stores them sorted, so re-projecting an
    unchanged family writes the same label and the projection check stays clean."""
    from sqlalchemy.dialects import postgresql

    lineage = sa.table(
        "lineage",
        sa.column("retained_metrics", JSONB),
        sa.column("cost_usd", sa.Float),
    )
    basis = next(
        column
        for column in retained_metric_columns(lineage)
        if column.name == "retained_pricing_basis"
    )
    sql = str(basis.compile(dialect=postgresql.dialect()))
    assert "string_agg(DISTINCT" in sql and " ORDER BY " in sql
