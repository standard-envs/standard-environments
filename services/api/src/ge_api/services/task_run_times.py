"""How long tasks took to run, from the runs every signed-in account can see, pooled
across each task's versions and forks."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobSubmission, RunListKey, Task, Trial
from ge_api.db.tables.score_projection import TrialMetricValue, TrialOutcome
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.run_visibility import account_run_keys

#: The stored trial metrics a time is read from, preferred first (`metric_registry`).
TIMINGS = {"agent": "agent_execution_seconds", "whole_trial": "wall_seconds"}


def trial_agent_worked() -> sa.ColumnElement[bool]:
    """Read the root trial's output flag without granting access to its payload."""
    view = sa.table(
        "trial_agent_worked",
        sa.column("trial_id", sa.Uuid),
        sa.column("agent_worked", sa.Boolean),
        schema="public",
    )
    return (
        sa.select(view.c.agent_worked)
        .where(view.c.trial_id == Trial.trial_id)
        .correlate(Trial)
        .scalar_subquery()
    )


@dataclass(frozen=True, slots=True)
class RunTimes:
    """The spread of one task's or benchmark's run times; no runs gives no figures."""

    runs: int = 0
    median_seconds: float | None = None
    p90_seconds: float | None = None
    #: Which `TIMINGS` row the figures come from.
    timing: str | None = None
    #: The `org/name` whose lineage's runs are pooled; tasks sharing it share figures.
    lineage: str | None = None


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


def _ended(forked_from: Any) -> sa.ColumnElement[bool]:
    """Whether *forked_from* terminates a lineage walk (NULL or dangling digest)."""
    named = aliased(Task)
    return sa.or_(
        forked_from.is_(None),
        ~sa.exists().where(named.digest == forked_from),
    )


def _roots(name: str, start: sa.Select[tuple[UUID]]) -> sa.CTE:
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
    return (
        sa.select(walk.c.start, walk.c.org, walk.c.name)
        .where(_ended(walk.c.forked_from_digest))
        .cte(name)
    )


def _descendants(roots: sa.CTE) -> sa.CTE:
    """Every task whose lineage could start at one of *roots*: the roots' versions and
    whatever forks down from them, so trials are read for these families only."""
    child = aliased(Task)
    down = (
        sa.select(Task.org, Task.name, Task.digest)
        .where(sa.tuple_(Task.org, Task.name).in_(sa.select(roots.c.org, roots.c.name)))
        .cte("descendants", recursive=True)
    )
    return down.union(
        sa.select(child.org, child.name, child.digest).join(
            down, child.forked_from_digest == down.c.digest
        )
    )


def _visible_trials(
    allowed_keys: Sequence[str], *, families: sa.CTE | None = None
) -> sa.CTE:
    """Visible non-system root trials over *allowed_keys*, optionally family-scoped."""
    # A run's grade may sit on a regrade trial, even one of a newer version; its time,
    # work and task are its root trial's.
    root_job = aliased(JobSubmission, name="root_job")
    clauses: list[sa.ColumnElement[bool]] = []
    if families is not None:
        clauses.append(
            sa.tuple_(TrialOutcome.task_org, TrialOutcome.task_name).in_(
                sa.select(families.c.org, families.c.name)
            )
        )
    stmt = (
        sa.select(TrialOutcome.root_trial_id, Trial.task_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .join(Trial, Trial.trial_id == TrialOutcome.root_trial_id)
        .where(
            *clauses,
            TrialOutcome.authoritative,
            TrialOutcome.outcome_class != "void",
            # Failures and no-answers need evidence that the agent did work.
            sa.or_(
                sa.and_(
                    TrialOutcome.outcome_class == "scored",
                    TrialOutcome.no_answer.is_not(True),
                ),
                trial_agent_worked(),
            ),
            TrialOutcome.failure_class.is_distinct_from("system"),
            JobSubmission.purged_at.is_(None),
            ~sa.exists(root_job.job_id).where(
                root_job.job_id == Trial.job_id, root_job.purged_at.is_not(None)
            ),
            # Keys are per job; a trial kept to its owner stays hidden in a shared run.
            Trial.owner_only.is_(False),
            ~replaced_by_retry(),
            sa.exists().where(
                RunListKey.job_id == TrialOutcome.job_id,
                RunListKey.key.in_(allowed_keys),
            ),
        )
    )
    if families is None:
        return stmt.distinct().cte("visible_trials").prefix_with("MATERIALIZED")
    return stmt.cte("visible_trials")


def _timing_metrics(
    counted: Any,
) -> tuple[list[Any], list[tuple[Any, sa.ColumnElement[bool]]], list[Any]]:
    """Build per-timing count/p50/p90 projections, outer joins, and count terms."""
    columns: list[Any] = []
    joins: list[tuple[Any, sa.ColumnElement[bool]]] = []
    counts: list[Any] = []
    for kind, key in TIMINGS.items():
        metric = aliased(TrialMetricValue, name=f"{kind}_metric")
        joins.append(
            (
                metric,
                sa.and_(
                    metric.trial_id == counted.c.root_trial_id,
                    metric.metric_key == key,
                    metric.complete,
                ),
            )
        )
        count_col = sa.func.count(metric.value)
        counts.append(count_col)
        columns += [
            count_col.label(f"{kind}_runs"),
            sa.func.percentile_cont(0.5)
            .within_group(metric.value)
            .label(f"{kind}_p50"),
            sa.func.percentile_cont(0.9)
            .within_group(metric.value)
            .label(f"{kind}_p90"),
        ]
    return columns, joins, counts


def _decode_run_times(
    rows: Iterable[tuple[Any, ...]], *, allowed_ids: set[UUID] | None = None
) -> dict[UUID, RunTimes]:
    """Decode `(task_id, org, name, *figures)` rows into `RunTimes` by priority."""
    found: dict[UUID, RunTimes] = {}
    for task_id, org, name, *figures in rows:
        if allowed_ids is not None and task_id not in allowed_ids:
            continue
        for place, kind in enumerate(TIMINGS):
            runs, median, p90 = figures[place * 3 : place * 3 + 3]
            if runs:
                found[task_id] = RunTimes(runs, median, p90, kind, f"{org}/{name}")
                break
    return found


async def task_run_times(
    session: AsyncSession,
    task_ids: Collection[UUID],
    *,
    run_keys: Sequence[str] | None = None,
) -> dict[UUID, RunTimes]:
    """Each task's run times over *run_keys* (default every signed-in account's),
    pooled across versions and forks; a task with no such run is absent."""
    allowed_keys = list(account_run_keys() if run_keys is None else run_keys)
    if not task_ids or not allowed_keys:
        return {}
    targets = _roots(
        "target_roots", sa.select(sa.func.unnest(uuid_array(sorted(task_ids))))
    )
    families = _descendants(targets)
    visible = _visible_trials(allowed_keys, families=families)
    ran = _roots("ran_roots", sa.select(visible.c.task_id))
    # A failed regrade stays authoritative beside the run it graded, so each root counts
    # once; deduped here, since a distinct `visible` misleads the lineage walk's plan.
    counted = sa.select(visible).distinct().subquery("counted")
    columns, joins, _ = _timing_metrics(counted)
    statement = (
        sa.select(targets.c.start, targets.c.org, targets.c.name, *columns)
        .select_from(targets)
        .join(ran, sa.and_(ran.c.org == targets.c.org, ran.c.name == targets.c.name))
        .join(counted, counted.c.task_id == ran.c.start)
    )
    for metric, condition in joins:
        statement = statement.outerjoin(metric, condition)
    rows = await session.execute(
        statement.group_by(targets.c.start, targets.c.org, targets.c.name)
    )
    return _decode_run_times(rows.tuples())


def build_bulk_task_run_times_query(allowed_keys: Sequence[str]) -> sa.Select[Any]:
    """Build a single-pass catalog runtime query starting from visible trials."""
    visible = _visible_trials(allowed_keys)
    ran_tasks = (
        sa.select(Task.task_id, Task.org, Task.name, Task.forked_from_digest)
        .where(Task.task_id.in_(sa.select(visible.c.task_id)))
        .cte("ran_tasks")
        .prefix_with("MATERIALIZED")
    )
    origin = aliased(Task, name="lineage_origin")
    walk = (
        sa.select(
            ran_tasks.c.task_id.label("start"),
            ran_tasks.c.org,
            ran_tasks.c.name,
            ran_tasks.c.forked_from_digest,
        )
        .where(ran_tasks.c.forked_from_digest.is_not(None))
        .cte("ran_roots_walk", recursive=True)
    )
    walk = walk.union_all(
        sa.select(walk.c.start, origin.org, origin.name, origin.forked_from_digest)
        .join(origin, origin.digest == walk.c.forked_from_digest)
        .where(walk.c.forked_from_digest.is_not(None))
    )
    ran = sa.union_all(
        sa.select(
            ran_tasks.c.task_id.label("start"), ran_tasks.c.org, ran_tasks.c.name
        ).where(ran_tasks.c.forked_from_digest.is_(None)),
        sa.select(walk.c.start, walk.c.org, walk.c.name).where(
            _ended(walk.c.forked_from_digest)
        ),
    ).cte("ran_roots")

    columns, joins, counts = _timing_metrics(visible)
    lineage_stmt = (
        sa.select(ran.c.org, ran.c.name, *columns)
        .select_from(ran)
        .join(visible, visible.c.task_id == ran.c.start)
    )
    for metric, condition in joins:
        lineage_stmt = lineage_stmt.outerjoin(metric, condition)
    lineage_times = (
        lineage_stmt.group_by(ran.c.org, ran.c.name)
        .having(sa.or_(*(count > 0 for count in counts)))
        .cte("lineage_times")
        .prefix_with("MATERIALIZED")
    )

    # Seed only ended root rows so a same-(org,name) version forked from another
    # lineage stays mapped to its own `_roots` ancestor, matching `task_run_times`.
    child = aliased(Task, name="lineage_child")
    members = (
        sa.select(
            Task.task_id,
            Task.digest,
            Task.org.label("root_org"),
            Task.name.label("root_name"),
        )
        .where(
            sa.tuple_(Task.org, Task.name).in_(
                sa.select(lineage_times.c.org, lineage_times.c.name)
            ),
            _ended(Task.forked_from_digest),
        )
        .cte("lineage_members", recursive=True)
    )
    members = members.union(
        sa.select(
            child.task_id,
            child.digest,
            members.c.root_org,
            members.c.root_name,
        ).join(members, child.forked_from_digest == members.c.digest)
    )

    figure_cols = [
        lineage_times.c[f"{kind}_{suffix}"]
        for kind in TIMINGS
        for suffix in ("runs", "p50", "p90")
    ]
    return (
        sa.select(
            members.c.task_id,
            lineage_times.c.org,
            lineage_times.c.name,
            *figure_cols,
        )
        .select_from(members)
        .join(
            lineage_times,
            sa.and_(
                lineage_times.c.org == members.c.root_org,
                lineage_times.c.name == members.c.root_name,
            ),
        )
    )


async def bulk_task_run_times(
    session: AsyncSession,
    task_ids: Collection[UUID] | None = None,
    *,
    run_keys: Sequence[str] | None = None,
) -> dict[UUID, RunTimes]:
    """Bulk task run times over *run_keys*, optionally filtered to *task_ids*."""
    allowed_keys = list(account_run_keys() if run_keys is None else run_keys)
    if not allowed_keys or (task_ids is not None and not task_ids):
        return {}
    allowed_ids = None if task_ids is None else set(task_ids)
    rows = await session.execute(build_bulk_task_run_times_query(allowed_keys))
    return _decode_run_times(rows.tuples(), allowed_ids=allowed_ids)


def benchmark_run_times(times: Collection[RunTimes]) -> tuple[RunTimes, int]:
    """A benchmark's figures, the spread of its lineages' medians under the first
    `TIMINGS` row any has, and how many lineages they come from, each counted once."""
    for kind in TIMINGS:
        held = {time.lineage: time for time in times if time.timing == kind}
        if held:
            medians = [time.median_seconds for time in held.values()]
            median, p90 = spread([value for value in medians if value is not None])
            runs = sum(time.runs for time in held.values())
            return RunTimes(runs, median, p90, kind), len(held)
    return RunTimes(), 0
