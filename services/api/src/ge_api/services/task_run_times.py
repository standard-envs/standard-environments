"""How long tasks took to run, from the runs every signed-in account can see, pooled
across each task's versions and forks."""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobSubmission, RunListKey, Task
from ge_api.db.tables.score_projection import TrialMetricValue, TrialOutcome
from ge_api.services.run_visibility import account_run_keys

#: The stored trial metrics a time is read from, preferred first (`metric_registry`).
TIMINGS = {"agent": "agent_execution_seconds", "whole_trial": "wall_seconds"}


@dataclass(frozen=True, slots=True)
class RunTimes:
    """The spread of one task's or benchmark's run times; no runs gives no figures."""

    runs: int = 0
    median_seconds: float | None = None
    p90_seconds: float | None = None
    #: Which `TIMINGS` row the figures come from.
    timing: str | None = None


def spread(values: Sequence[float]) -> tuple[float, float]:
    """The median and 90th percentile of *values*, interpolated between neighbours as
    Postgres's `percentile_cont` does, so a benchmark's figures match a task's."""
    ordered = sorted(values)

    def at(fraction: float) -> float:
        """The value *fraction* of the way along the ordered values."""
        position = fraction * (len(ordered) - 1)
        low, high = math.floor(position), math.ceil(position)
        return ordered[low] + (ordered[high] - ordered[low]) * (position - low)

    return at(0.5), at(0.9)


def _roots(name: str, start: sa.Select[tuple[UUID]]) -> sa.Subquery:
    """Each task in *start* with the `org/name` its fork lineage starts at: the task
    whose `forked_from_digest` is null or names no task (it has no foreign key)."""
    origin = aliased(Task)
    walk = (
        sa.select(
            Task.task_id.label("start"),
            Task.org,
            Task.name,
            Task.forked_from_digest,
        )
        .where(Task.task_id.in_(start))
        .cte(f"{name}_walk", recursive=True)
    )
    # Digests are unique and a fork names an older version, so the walk ends.
    walk = walk.union_all(
        sa.select(
            walk.c.start, origin.org, origin.name, origin.forked_from_digest
        ).join(origin, origin.digest == walk.c.forked_from_digest)
    )
    named = aliased(Task)
    ended = ~sa.exists().where(named.digest == walk.c.forked_from_digest)
    return sa.select(walk.c.start, walk.c.org, walk.c.name).where(ended).subquery(name)


async def task_run_times(
    session: AsyncSession, task_ids: Collection[UUID]
) -> dict[UUID, RunTimes]:
    """Each task's run times, over the runs of every task sharing its lineage's start;
    a task with no such run is absent."""
    if not task_ids:
        return {}
    visible = (
        sa.select(TrialOutcome.trial_id, TrialOutcome.task_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .where(
            TrialOutcome.authoritative,
            TrialOutcome.outcome_class != "void",
            TrialOutcome.failure_class.is_distinct_from("system"),
            JobSubmission.purged_at.is_(None),
            sa.exists().where(
                RunListKey.job_id == TrialOutcome.job_id,
                RunListKey.key.in_(account_run_keys()),
            ),
        )
        .cte("visible_trials")
    )
    targets = _roots(
        "target_roots", sa.select(sa.func.unnest(uuid_array(sorted(task_ids))))
    )
    ran = _roots("ran_roots", sa.select(visible.c.task_id))
    columns = []
    joins = []
    for kind, key in TIMINGS.items():
        metric = aliased(TrialMetricValue, name=f"{kind}_metric")
        joins.append(
            (
                metric,
                sa.and_(
                    metric.trial_id == visible.c.trial_id,
                    metric.metric_key == key,
                    metric.complete,
                ),
            )
        )
        columns += [
            sa.func.count(metric.value),
            sa.func.percentile_cont(0.5).within_group(metric.value),
            sa.func.percentile_cont(0.9).within_group(metric.value),
        ]
    statement = (
        sa.select(targets.c.start, *columns)
        .select_from(targets)
        .join(ran, sa.and_(ran.c.org == targets.c.org, ran.c.name == targets.c.name))
        .join(visible, visible.c.task_id == ran.c.start)
    )
    for metric, condition in joins:
        statement = statement.outerjoin(metric, condition)
    rows = await session.execute(statement.group_by(targets.c.start))
    found: dict[UUID, RunTimes] = {}
    for task_id, *figures in rows.tuples():
        for place, kind in enumerate(TIMINGS):
            runs, median, p90 = figures[place * 3 : place * 3 + 3]
            if runs:
                found[task_id] = RunTimes(runs, median, p90, kind)
                break
    return found


def benchmark_run_times(times: Collection[RunTimes]) -> RunTimes:
    """A benchmark's figures: the spread of its tasks' medians under the first
    `TIMINGS` row any task has, with the runs behind them."""
    for kind in TIMINGS:
        held = [time for time in times if time.timing == kind]
        if held:
            median, p90 = spread(
                [
                    time.median_seconds
                    for time in held
                    if time.median_seconds is not None
                ]
            )
            return RunTimes(sum(time.runs for time in held), median, p90, kind)
    return RunTimes()
