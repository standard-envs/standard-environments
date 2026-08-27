"""Runs: the job-shaped view of everything that has been executed (ticket 139-A).

A *run* is one `job_submissions` row of kind `harbor_run`, read together with
the things that make it legible after the fact: the Harbor `jobs` stats row it
produced, the task it aimed at, the canonical dataset that task belongs to, and
the best reward any of its trials scored. Nothing here is a new table and
nothing here recomputes a Harbor metric -- `best_reward` is a `MAX` over
`trial_rewards` for display and sorting, in the same spirit as `/trials`'
`min_reward`/`max_reward` filters, not a scoring rule (D11, SPEC 8.7).

**Why a module rather than more route code.** Three things had to stop being
imperative `if`s inside handlers:

* `job_visible_to` is a `ColumnElement[bool]`, for the reason
  `services.visibility` gives at length: a predicate in the `WHERE` applies to
  the `count()` as well as the page, so a read path that forgets it is a
  missing argument in review rather than a silent leak, and a page whose total
  disagrees with its rows is a loud bug.
* `run_read` is one projection, so the list and the active list cannot drift
  apart about what a stranger reads -- the same split `trial_projection` makes
  between *who may read a row* and *what that row says*.
* `pick_reward` states the reward-summary policy once. `routers/trials.py`
  imports it so a trial's summary reward and a run's mean the same thing.

**Agent and model are read out of `harbor_job_config` here.** They live only in
that JSONB document (`{"agents": [{"name": ..., "model_name": ...}]}`) and the
round-2 survey found no column for either. Promoting them at read time is
deliberate: a generated column or a migration is a later optimization, and the
extraction is a pure function of a document we already load.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetTask,
    Dataset,
    Job,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
)
from ge_api.schemas import JobEnvSelectors, RunRead
from ge_api.services.dataset_reads import dataset_membership_filter
from ge_core.models.job_env import (
    refused_job_env_selector_names,
    safe_job_env_selectors,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

#: The one job kind this surface lists. `job_submissions` is a single queue for
#: every kind of work the worker does -- validity gates (`validity_gate`) and
#: image builds share the table -- so a runs list that does not filter on kind
#: shows a contributor the platform's own bookkeeping as if it were their runs.
HARBOR_RUN_KIND = "harbor_run"

#: rewardkit's name for the single reward of a one-dimension task, and the one
#: a caller means by "the score" when a task has several. Preferred rather than
#: required: a multi-dimension task with no `reward` entry still gets a number
#: instead of a blank column.
PREFERRED_REWARD_DIMENSION = "reward"

#: Withheld from a caller who does not own the run. **Not the error, and not
#: the cost** -- the principal's ruling is that a visible run row is fully
#: public, error text and spend included, because a run nobody can read the
#: failure of is a row that explains nothing. What stays back is the operator's
#: machine: `external_ref` is a pid or a GKE job name, and `env` carries the
#: reviewed per-job selectors. Neither is a fact about the run's outcome, and
#: the `harbor_job_config` bundle paths are never projected onto a row at all,
#: for anyone.
REDACTED_FIELDS = ("external_ref",)


class RunSort(StrEnum):
    """The sortable columns. First sort parameter in this API.

    Deliberately a closed enum rather than a free-text column name: a string
    that reaches `order_by` is an injection surface and an invitation to sort
    by a column whose index does not exist.
    """

    SUBMITTED_AT = "submitted_at"
    STATUS = "status"
    REWARD = "reward"


class SortOrder(StrEnum):
    ASC = "asc"
    DESC = "desc"


@dataclass(frozen=True, slots=True)
class RunRow:
    """One run and everything joined onto it, carried as a record.

    A dataclass rather than a tuple so the projection reads by name -- five
    positional elements of which three are nullable is exactly the shape that
    gets mis-indexed during a later edit.
    """

    job: JobSubmission
    stats: Job | None
    task: Task | None
    dataset: Dataset | None
    best_reward: float | None
    trial_ids: tuple[UUID, ...]


# --------------------------------------------------------------------------
# who may read a run
# --------------------------------------------------------------------------


def job_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """The `WHERE` clause deciding which job rows *principal* may read.

    Two disjuncts:

    1. **Your own runs**, at any status. "I currently cant see my runs when i
       exit this screen" is round 2's first complaint, and an errored run is a
       row here rather than a gap -- the failure is the thing worth reading.
    2. **Runs of a task that is itself public** -- `benchmark`, or `listed` and
       accepted. A run's audience is the task's audience.

    **A run is never public on its own account** (principal ruling,
    2026-08-27): *"anything private by nature shouldnt be included.. including
    a users unpublished tasks that he or she is testing and running."* An
    earlier draft of this predicate carried a third disjunct making every
    `succeeded` run readable whatever its task's visibility, on the theory that
    a finished run is a result and results are what a marketplace publishes.
    That was wrong in the case that matters most: a contributor iterating on an
    unpublished task produces successful runs constantly, and publishing them
    publishes their work in progress, their spend, and the fact that they are
    working on it at all. Publication is a decision someone makes about the
    task, so it is the only thing that can carry the run.

    The public set mirrors `services.visibility.visible_to`'s two public
    disjuncts exactly -- `TaskVisibility.is_public` names the same pair -- and
    `listed` additionally requires `state = accepted` there for the reason it
    gives: a marketplace listing genuinely is a review outcome. Restating it
    here rather than importing it because `visible_to` also carries `own` and
    `shared` clauses over `tasks`, which are not what a *job* inherits; a test
    pins the two against each other so the restatement cannot drift.

    An `EXISTS` on `tasks` rather than a join, for the reason
    `services.visibility` gives: a join can multiply rows and quietly break
    `count()`. `JobSubmission.task_id` is nullable -- gate and historical rows
    may carry none -- and `EXISTS` matches nothing for a null, which is the
    safe direction: a run whose task row is gone inherits no audience and stays
    with its submitter.

    Note what this does **not** grant: reading a run row is not reading its
    trials or its live stream. `trial_visible_to` and `services.trial_stream`
    keep their own rules, so seeing that a run happened is not seeing what it
    did. Two predicates, each enforced where it belongs, rather than one that
    has to be right about both.
    """
    if principal.is_admin:
        return sa.true()
    own = JobSubmission.submitted_by == principal.user_id
    # Load-bearing: the list query LEFT JOINs Task in its outer FROM, and only
    # this correlate keeps the EXISTS's Task local instead of binding to it.
    public_task = (
        sa.exists()
        .where(
            sa.and_(
                Task.task_id == JobSubmission.task_id,
                sa.or_(
                    Task.visibility == TaskVisibility.BENCHMARK,
                    sa.and_(
                        Task.visibility == TaskVisibility.LISTED,
                        Task.state == ReviewState.ACCEPTED,
                    ),
                ),
            )
        )
        .correlate(JobSubmission)
    )
    return sa.or_(own, public_task)


def viewer_owns(job: JobSubmission, principal: Principal) -> bool:
    """Whether *principal* submitted this run (or is an admin).

    Admins read unredacted for the same reason they do on a trial: an admin who
    cannot see the external reference of a stuck job cannot go and kill it.
    """
    return principal.is_admin or job.submitted_by == principal.user_id


# --------------------------------------------------------------------------
# reward summary policy -- stated once, used by /runs and /trials
# --------------------------------------------------------------------------


def pick_reward(
    rewards: Iterable[tuple[str, float | None]],
) -> tuple[str | None, float | None]:
    """The one number that stands for a set of `(dimension, value)` rows.

    Prefer the dimension literally named `reward` -- rewardkit's name for a
    single-dimension task's score, and the one a leaderboard column means.
    Failing that, the highest scored value across dimensions, so a
    multi-dimension task shows something rather than an empty cell.

    Returns the dimension alongside the value, because a bare float in a column
    headed "reward" that actually came from `accuracy` is a number that lies
    quietly. `(None, None)` when nothing was scored -- an errored reward row
    carries a null value and must not be mistaken for a zero.
    """
    scored = [(dim, value) for dim, value in rewards if value is not None]
    if not scored:
        return (None, None)
    for dimension, value in scored:
        if dimension == PREFERRED_REWARD_DIMENSION:
            return (dimension, value)
    return max(scored, key=lambda pair: pair[1])


def _best_reward_expression() -> sa.ColumnElement[float | None]:
    """`pick_reward`'s value half, as SQL correlated to the job.

    A scalar subquery rather than a join for the reason every other aggregate
    here is one: a job has many trials and each trial many reward dimensions, so
    joining would multiply the run row by their product and break both the page
    and its `total`.

    The `COALESCE` is `pick_reward`'s preference expressed in SQL: the `reward`
    dimension when the run produced one, the best of whatever else it produced
    otherwise. Sorting needs this in the database -- ordering a page by a value
    computed in Python sorts the page rather than the result set.
    """
    return (
        sa.select(
            sa.func.coalesce(
                sa.func.max(
                    sa.case(
                        (
                            TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
                            TrialReward.value,
                        )
                    )
                ),
                sa.func.max(TrialReward.value),
            )
        )
        .select_from(TrialReward)
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .where(Trial.job_id == JobSubmission.job_id)
        .correlate(JobSubmission)
        .scalar_subquery()
    )


async def trial_reward_summaries(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, tuple[str | None, float | None]]:
    """`pick_reward` per trial, for a whole page in one query.

    The list projection needs a reward per row and `TrialRead` is built from a
    `Trial` ORM object that has none -- the scores are rows in another table
    precisely because a map inside jsonb cannot be queried across trials. One
    `IN` over the page rather than a correlated subquery per row: the page is
    already bounded by `max_page_size`, and the summary is not sorted on.
    """
    if not trial_ids:
        return {}
    rows = await session.execute(
        sa.select(TrialReward.trial_id, TrialReward.dimension, TrialReward.value)
        .where(TrialReward.trial_id.in_(list(trial_ids)))
        .order_by(TrialReward.trial_id, TrialReward.dimension)
    )
    grouped: dict[UUID, list[tuple[str, float | None]]] = {}
    for trial_id, dimension, value in rows.all():
        grouped.setdefault(trial_id, []).append((dimension, value))
    return {trial_id: pick_reward(entries) for trial_id, entries in grouped.items()}


# --------------------------------------------------------------------------
# reading agent + model out of the Harbor config
# --------------------------------------------------------------------------


def config_agents(config: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """`(agents, models)` from a Harbor `JobConfig`, deduplicated, order kept.

    `task_job_config` expands agents x models into one entry per pair, so the
    document holds the matrix rather than two lists and reading it back is
    two projections of the same array. Order is the config's, not sorted: the
    first agent named is the one a user thinks of as "the" agent of the run.

    Tolerant of every shape a historical row can hold -- a missing key, a
    string where an object was expected -- because this reads rows written
    before the key existed and a `TypeError` here would take out the whole
    list rather than one field of one row.
    """
    entries = (config or {}).get("agents")
    if not isinstance(entries, list):
        return ([], [])
    agents: list[str] = []
    models: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if isinstance(name, str) and name and name not in agents:
            agents.append(name)
        model = entry.get("model_name")
        if isinstance(model, str) and model and model not in models:
            models.append(model)
    return (agents, models)


def agent_filter(agent: str) -> sa.ColumnElement[bool]:
    """`?agent=` as a predicate, over the JSONB the name lives in.

    `@>` containment rather than a text `LIKE` over the serialized document:
    containment matches the *structure* (`agents` holds an object whose `name`
    is this), so an agent named in a model string or a bundle path cannot
    match. It is also the operator a `jsonb_path_ops` index would serve if this
    filter ever gets hot enough to need one.
    """
    return JobSubmission.harbor_job_config["agents"].contains([{"name": agent}])


def text_search(q: str) -> sa.ColumnElement[bool]:
    """`?q=` -- the one box above the table, over the four things a human types.

    Task org, task name, task title, and the agent/model matrix. Case
    insensitive substring, mirroring `routers/tasks.py::list_tasks` down to its
    caveat: good enough for a POC catalog, and when it stops being, the
    replacement is a tsvector column here rather than a search service.

    It has to be a server-side filter and not a client one over a page already
    fetched, which is the whole reason it exists: filtering after pagination
    filters one page and leaves `total` describing a different set, so the
    table reports "1-12 of 340" over three rows that matched.

    **The agent half is a substring of the serialized `agents` array**, not the
    structural `@>` that `agent_filter` uses. Two consequences, both
    deliberate. It matches model names as well as agent names, which is what a
    single search box should do. And it matches the array's own keys, so
    `?q=model_name` matches everything -- the honest trade for a filter that
    can never raise on a historical row whose `agents` is not the shape we
    expect, which is the same tolerance `config_agents` is written for. When
    precision matters, `?agent=` is next door and exact.

    The bundle path is not in the haystack: it lives under `tasks`, a different
    key, and is never part of any projection or filter here.
    """
    pattern = f"%{q}%"
    return sa.or_(
        Task.org.ilike(pattern),
        Task.name.ilike(pattern),
        Task.title.ilike(pattern),
        JobSubmission.harbor_job_config["agents"].astext.ilike(pattern),
    )


# --------------------------------------------------------------------------
# the projection -- what a row says, as opposed to whether it is returned
# --------------------------------------------------------------------------


def run_read(row: RunRow, principal: Principal) -> RunRead:
    """One run row, redacted unless the caller owns it.

    **Fully public means fully public.** `last_error`, `estimated_usd`, and
    `cost_usd` are on a stranger's row by ruling: "In runs, we should show some
    type of an error log, or something as opposed to this" is round 2 item 5,
    and an error hidden from everyone but its author is the state that item
    describes. `submitted_by` stays too (principal ruling, 2026-08-27):
    attribution is part of a public run row, unlike on trials, whose
    projection predates public runs and still redacts it. What a stranger
    does not get is the operator's machine -- `external_ref` and the
    reviewed `env` selectors -- and no caller at any
    level gets the `harbor_job_config` bundle paths, which are an absolute
    filesystem location on the worker host and never a fact about the run.

    `trial_ids` are listed for everyone who may see the row. They are ids, not
    contents: whether any of them opens is `trial_visible_to`'s decision at
    `/trials/{id}`, and duplicating that rule here would create a second place
    for it to be wrong.
    """
    job = row.job
    agents, models = config_agents(job.harbor_job_config)
    owns = viewer_owns(job, principal)
    raw_env = {entry.name: entry.value for entry in job.env}
    refused = sorted(refused_job_env_selector_names(raw_env))
    read = RunRead(
        job_id=job.job_id,
        kind=job.kind,
        status=str(job.status),
        terminal_status=str(job.terminal_status) if job.terminal_status else None,
        cancel_requested_at=job.cancel_requested_at,
        task_id=job.task_id,
        task_org=row.task.org if row.task else None,
        task_name=row.task.name if row.task else None,
        task_title=row.task.title if row.task else None,
        task_visibility=row.task.visibility if row.task else None,
        dataset_id=row.dataset.dataset_id if row.dataset else None,
        dataset_name=row.dataset.name if row.dataset else None,
        agents=agents,
        models=models,
        submitted_by=job.submitted_by,
        submitted_at=job.submitted_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        attempts=job.attempts,
        last_error=job.last_error,
        estimated_usd=job.estimated_usd,
        cost_usd=row.stats.cost_usd if row.stats else None,
        n_total_trials=row.stats.n_total_trials if row.stats else None,
        n_completed_trials=row.stats.n_completed_trials if row.stats else None,
        n_errored_trials=row.stats.n_errored_trials if row.stats else None,
        n_running_trials=row.stats.n_running_trials if row.stats else None,
        n_pending_trials=row.stats.n_pending_trials if row.stats else None,
        n_cancelled_trials=row.stats.n_cancelled_trials if row.stats else None,
        best_reward=row.best_reward,
        trial_ids=list(row.trial_ids),
        external_ref=job.external_ref,
        env=JobEnvSelectors.from_mapping(safe_job_env_selectors(raw_env)),
        refused_env_names=refused,
        refused_env_count=len(refused),
    )
    if owns:
        return read
    for field in REDACTED_FIELDS:
        setattr(read, field, None)
    read.env = JobEnvSelectors()
    read.refused_env_names = []
    read.refused_env_count = 0
    read.redacted = True
    return read


# --------------------------------------------------------------------------
# the queries
# --------------------------------------------------------------------------


def _membership() -> sa.Subquery:
    """One canonical dataset per task version, as a joinable subquery.

    A task may appear in two publications -- membership is unique per
    `(dataset_id, ordinal)` and says nothing about a task belonging to one
    corpus only -- so joining `canonical_dataset_tasks` directly would multiply
    the run row. `DISTINCT ON` picks one first, which is what a "which
    benchmark is this?" column on a row needs. Deterministic rather than
    meaningful: a task in two corpora reports the lowest dataset id, and the
    `?dataset=` filter (which asks `dataset_membership_filter`, not this) still
    finds it under both.

    `DISTINCT ON` rather than a `min()`: `dataset_id` is a uuid and Postgres
    has no `min(uuid)`, so the aggregate form needs a cast to text and a cast
    back -- two conversions to express "pick one deterministically", which is
    exactly what `DISTINCT ON` says directly.
    """
    return (
        sa.select(
            CanonicalDatasetTask.task_id.label("task_id"),
            CanonicalDatasetTask.task_digest.label("task_digest"),
            CanonicalDatasetTask.dataset_id.label("dataset_id"),
        )
        .distinct(CanonicalDatasetTask.task_id, CanonicalDatasetTask.task_digest)
        .order_by(
            CanonicalDatasetTask.task_id,
            CanonicalDatasetTask.task_digest,
            CanonicalDatasetTask.dataset_id,
        )
        .subquery()
    )


def _order_by(
    sort: RunSort, order: SortOrder, best_reward: sa.ColumnElement[float | None]
) -> list[sa.ColumnElement[Any]]:
    """The `ORDER BY`, always ending in a total order.

    `job_id` is the tiebreaker on every sort. Ordering by a non-total order
    makes pagination drop and repeat rows -- the same reason
    `list_publications` orders by `(created_at, dataset_id)` -- and `status`
    especially is a five-value column over which ties are the normal case.

    Nulls sort last in both directions deliberately: a run with no reward yet
    is not the worst-scoring run, and a descending leaderboard that opens with
    a page of blanks is the version of this that gets reported as a bug.
    """
    columns = {
        RunSort.SUBMITTED_AT: JobSubmission.submitted_at,
        # Postgres orders an enum by its declared order, which for `run_status`
        # is pending, running, succeeded, failed, cancelled -- lifecycle order,
        # so ascending puts what is still happening first.
        RunSort.STATUS: JobSubmission.status,
        RunSort.REWARD: best_reward,
    }
    column = columns[sort]
    directed = column.asc() if order is SortOrder.ASC else column.desc()
    return [directed.nullslast(), JobSubmission.job_id.desc()]


async def list_runs(
    session: AsyncSession,
    principal: Principal,
    *,
    statuses: Sequence[RunStatus] | None = None,
    task_id: UUID | None = None,
    dataset_id: UUID | None = None,
    agent: str | None = None,
    submitted_by: str | None = None,
    q: str | None = None,
    since: datetime | None = None,
    sort: RunSort = RunSort.SUBMITTED_AT,
    order: SortOrder = SortOrder.DESC,
    limit: int,
    offset: int,
) -> tuple[list[RunRow], int]:
    """One page of runs plus the total, both under the same predicate.

    The predicate is first and applies to the count as well as the page, for
    the reason `services.visibility` states: a total that disagrees with the
    rows tells the caller exactly how much they are not being shown, and a
    count computed without it would page over rows that are then filtered away.

    Every filter is likewise a `WHERE` and never a pass over a fetched page,
    which is what keeps `total` describing the same set the rows came from --
    the property the table's "1-50 of 812" is reading out loud.
    """
    membership = _membership()
    best_reward = _best_reward_expression()

    conditions: list[sa.ColumnElement[bool]] = [
        JobSubmission.kind == HARBOR_RUN_KIND,
        job_visible_to(principal),
    ]
    if statuses:
        conditions.append(JobSubmission.status.in_(list(statuses)))
    if task_id is not None:
        conditions.append(JobSubmission.task_id == task_id)
    if submitted_by:
        # A filter, not a widening: it narrows what the predicate already
        # allows. Passing your own id is the "only mine" checkbox; passing
        # someone else's shows their runs that were already public to you, and
        # cannot show one that was not.
        conditions.append(JobSubmission.submitted_by == submitted_by)
    if q:
        conditions.append(text_search(q))
    if dataset_id is not None:
        # `dataset_membership_filter` is a predicate over `tasks`, so it is
        # wrapped in the EXISTS that ties this job to its task rather than
        # re-implemented against `job_submissions`. One statement of what
        # membership means, used by the dataset routes and by this one.
        conditions.append(
            sa.exists()
            .where(
                sa.and_(
                    Task.task_id == JobSubmission.task_id,
                    dataset_membership_filter(dataset_id),
                )
            )
            .correlate(JobSubmission)
        )
    if agent:
        conditions.append(agent_filter(agent))
    if since is not None:
        conditions.append(JobSubmission.submitted_at >= since)

    where = sa.and_(*conditions)

    def joined(statement: sa.Select[Any]) -> sa.Select[Any]:
        """The one FROM, applied to the page and to the count alike.

        Not an optimization -- a correctness requirement. `?q=` reaches `tasks`
        columns, so a count taken over `job_submissions` alone would either
        fail to compile or, worse, correlate the task join implicitly and
        report a total for a different query than the rows came from. Every
        join is `LEFT` and single-valued (job -> its stats, its task, that
        task's one dataset), so counting over them cannot multiply a row.
        """
        return (
            statement.select_from(JobSubmission)
            .outerjoin(Job, Job.job_id == JobSubmission.job_id)
            .outerjoin(Task, Task.task_id == JobSubmission.task_id)
            .outerjoin(
                membership,
                sa.and_(
                    membership.c.task_id == Task.task_id,
                    membership.c.task_digest == Task.digest,
                ),
            )
            .outerjoin(Dataset, Dataset.dataset_id == membership.c.dataset_id)
            .where(where)
        )

    total = await session.scalar(joined(sa.select(sa.func.count())))

    statement = (
        joined(
            sa.select(
                JobSubmission, Job, Task, Dataset, best_reward.label("best_reward")
            )
        )
        .order_by(*_order_by(sort, order, best_reward))
        .limit(limit)
        .offset(offset)
    )
    fetched = (await session.execute(statement)).all()

    job_ids = [job.job_id for job, *_ in fetched]
    trials = await _trial_ids_by_job(session, job_ids)
    return (
        [
            RunRow(
                job=job,
                stats=stats,
                task=task,
                dataset=dataset,
                best_reward=reward,
                trial_ids=trials.get(job.job_id, ()),
            )
            for job, stats, task, dataset, reward in fetched
        ],
        total or 0,
    )


async def _trial_ids_by_job(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> dict[UUID, tuple[UUID, ...]]:
    """Ingested trial ids for a page of runs, in one query.

    One `IN` over the page rather than the per-row work `routers/jobs.py::_read`
    does: that helper also scans the filesystem for live streams
    (`list_live_streams`), which is correct for one job and unaffordable for
    fifty. A list row therefore carries the ids that exist in the database and
    nothing that requires touching a disk.
    """
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(Trial.job_id, Trial.trial_id)
        .where(Trial.job_id.in_(list(job_ids)))
        .order_by(Trial.started_at.asc().nullslast(), Trial.trial_id.asc())
    )
    grouped: dict[UUID, list[UUID]] = {}
    for job_id, trial_id in rows.all():
        if job_id is not None:
            grouped.setdefault(job_id, []).append(trial_id)
    return {job_id: tuple(ids) for job_id, ids in grouped.items()}
