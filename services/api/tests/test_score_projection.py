"""Stored outcomes match the live eligibility rules, keep every grade, project in the
writing transaction, and never cost a write when the projection fails."""

import asyncio
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from asyncpg.exceptions import DeadlockDetectedError
from custom_benchmark_rounds_api_support import (
    OWNER,
    _benchmark,
    _group,
    _replaced_slot,
    _trial,
)
from run_groups_api_support import USER, _request
from run_groups_api_support import _benchmark as _route_benchmark
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_ingest import _trial_result

from ge_api.db.tables import (
    Job,
    JobOutcome,
    JobSubmission,
    RunGroupAttemptExecution,
    RunListAsk,
    ScoreRefreshQueue,
    Task,
    Trial,
    TrialGrade,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.services import analyze_stats, score_projection
from ge_api.services.lock_order import LockOrderError, reach
from ge_api.services.results import ingest_job_result
from ge_api.services.retained_metrics import (
    RETAINED_METRIC_FIELDS,
    RETAINED_METRIC_LABELS,
    retained_metric_columns,
)
from ge_api.services.score_projection import (
    compute_family,
    lineage_jobs,
    project_family,
    projection_differences,
)
from ge_api.testing import as_user, drain_score_queue, plan_modes_seen
from ge_core.harbor.attempt_outcome import NO_ANSWER, REFUSAL, SCORE_REASON_KEY
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

JOBS_READ_MARKER = "SELECT job_submissions.job_id, job_submissions.status ="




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










# Review (Devin) does not hold: tests STA-107 deleted covered the rollback that releases
# a lock and its record, one of them with a real advisory lock.
def _deadlocked_family_locks(monkeypatch, times: int) -> list[int]:
    """Make the first *times* family lock calls fail as a deadlock does; returns a
    list that gains one item per call."""
    real = score_projection.lock_families
    calls: list[int] = []

    async def flaky(session, families):
        """Raise the driver's deadlock error for the first calls, then lock as usual."""
        calls.append(1)
        if len(calls) <= times:
            raise DBAPIError(
                "SELECT pg_advisory_xact_lock(hashtext(k))",
                {},
                DeadlockDetectedError("deadlock detected"),
            )
        await real(session, families)

    monkeypatch.setattr(score_projection, "lock_families", flaky)
    return calls








def _fails_once(monkeypatch, module, name: str) -> list[int]:
    """Make *module*'s *name* raise once, as a bad source row does, then run as usual;
    returns a list that gains one item per call."""
    real = getattr(module, name)
    calls: list[int] = []

    async def once(*args, **kwargs):
        """Raise on the first call, then call the real function."""
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bad source row")
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, name, once)
    return calls


async def _commit_after_a_follow(session, write):
    """Run *write* in an app session, project before its locks, reach campaigns as a
    member mark's follow does, then commit; returns the write and the commit's error."""
    written, error = None, None
    try:
        async with _sessions(session)() as committing, committing.begin():
            written = await write(committing)
            await score_projection.project_before_locks(committing)
            reach(committing, "campaigns", "campaign")
    except LockOrderError as exc:
        if written is None:
            raise
        error = exc
    return written, error








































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






















def _count_projections(monkeypatch):
    """Record each family `project_changes` is asked to project."""
    asked: list[tuple[str, str, object]] = []
    working = score_projection.project_changes

    async def counting(session, changes):
        """Note the changes, then project them as usual."""
        asked.extend(changes)
        return await working(session, changes)

    monkeypatch.setattr(score_projection, "project_changes", counting)
    return asked








def select_job_outcomes(task):
    """The summed trial counts of the stored job rows of `task`'s family."""
    return (
        sa.select(sa.func.coalesce(sa.func.sum(JobOutcome.trial_count), 0))
        .select_from(JobOutcome)
        .where(JobOutcome.task_org == task.org, JobOutcome.task_name == task.name)
    )








async def _projection_versions(session, trial_ids, job_ids):
    """Read each stored row's business values and Postgres tuple-version markers."""
    specs = (
        ("trial_outcomes", ("trial_id",), "trial_id", trial_ids),
        ("trial_grades", ("grade_trial_id",), "grade_trial_id", trial_ids),
        ("trial_metric_values", ("trial_id", "metric_key"), "trial_id", trial_ids),
        ("job_outcomes", ("job_id", "task_org", "task_name"), "job_id", job_ids),
    )
    versions = {}
    for table, keys, lookup, ids in specs:
        key_sql = ", ".join(f"t.{key}" for key in keys)
        query = sa.text(
            f"SELECT {key_sql}, t.xmin::text, t.xmax::text, "
            f"to_jsonb(t) - 'projected_at' FROM {table} t "
            f"WHERE t.{lookup} = ANY(:ids)"
        ).bindparams(sa.bindparam("ids", type_=sa.ARRAY(sa.Uuid)))
        found = (await session.execute(query, {"ids": ids})).all()
        versions[table] = {
            tuple(row[: len(keys)]): tuple(row[len(keys) :]) for row in found
        }
    return versions




