"""Match scoped agent roots to unambiguous execution receipts across retries."""

import functools
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    Trial,
    TrialOutcome,
)
from ge_api.db.tables.jobs import HARBOR_RUN_KIND
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import RETRY_POLICY_REGISTRY, SystemErrorKind

# Agent-stage failure reasons meaning no machine took the job, so no agent ran or spent.
UNPLACED_REASONS = sorted(
    reason
    for reason, row in RETRY_POLICY_REGISTRY.items()
    if row.kind is SystemErrorKind.CAPACITY_UNAVAILABLE
)


#: The JSON path test that a Harbor payload's agent started, at its root or in a step.
AGENT_STARTED = (
    "@.agent_execution.started_at != null"
    " || @.step_results[*].agent_execution.started_at != null"
)

#: An agent that started, on the trial or a step, or left an observed trajectory.
_AGENT_RAN = (
    f"$ ? ({AGENT_STARTED} || @.{RETAINED_METRICS_KEY}.observed_trajectories > 0)"
)


#: Raw-SQL form of "an earlier attempt" for `jsonb_array_elements` aliased `e` over a
#: counted run `c`; the other forms of `counted_receipt_sql` are tied to it by a test.
EARLIER_RECEIPT_TEXT = "CAST(e->>'receipt_trial_id' AS uuid) <> c.root_trial_id"


def counted_receipt_sql(receipts: Any) -> sa.ColumnElement[bool]:
    """A run's counted attempt is the receipt whose trial is its root trial; every other
    receipt of its lineage is an earlier, retried attempt."""
    return receipts.c.receipt_trial_id == receipts.c.root_trial_id


def split_receipts(
    receipts: Iterable[Mapping[str, Any]], root_trial_id: str
) -> tuple[list[Mapping[str, Any]], set[str]]:
    """Stored `usage_receipts` split by `counted_receipt_sql`'s rule: the counted
    attempt's receipts, and the ids of the earlier attempts left out."""
    counted: list[Mapping[str, Any]] = []
    earlier: set[str] = set()
    for receipt in receipts:
        identity = receipt.get("receipt_trial_id")
        if identity == root_trial_id:
            counted.append(receipt)
        # Review (2026-11-03, an earlier job with no trial goes unlisted) stands: it has
        # no trial to read spend from, and Analyze's RETRIED skips it too (a NULL id
        # never differs from the root), so both pages leave it out alike.
        elif identity is not None:
            earlier.add(identity)
    return counted, earlier


def agent_spent_sql(trial: Any) -> sa.ColumnElement[bool]:
    """Whether `trial` may have spent on its agent: an agent start, tokens, cost or a
    trajectory. No production trial without an agent window had tokens (0 of 129)."""
    return sa.or_(
        sa.func.jsonb_path_exists(trial.harbor_payload, sa.cast(_AGENT_RAN, JSONPATH)),
        *(
            column.is_not(None)
            for column in (
                trial.n_input_tokens,
                trial.n_output_tokens,
                trial.n_cache_tokens,
                trial.cost_usd,
            )
        ),
    )


def _parent_job(job: Any) -> sa.ColumnElement[Any]:
    """The job `job` retried: an agent retry's source, else the execution a group
    replacement superseded, unless that job still runs another slot."""
    superseded = (
        sa.select(RunGroupAttemptExecution.predecessor_job_id)
        .where(
            RunGroupAttemptExecution.job_id == job.job_id,
            RunGroupAttemptExecution.attempt_number > 0,
            ~sa.exists().where(
                RunGroupAttemptCurrentExecution.job_id
                == RunGroupAttemptExecution.predecessor_job_id
            ),
        )
        .correlate(job)
        .scalar_subquery()
    )
    return sa.func.coalesce(job.retry_of_job_id, superseded)


def replaces_its_ancestors(job: Any) -> sa.ColumnElement[bool]:
    """A succeeded job whose trials are no regrade replaces every run it retried, by
    `_parent_job`; rounds and graded-run counts and lists take the rule from here."""
    return sa.and_(job.status == RunStatus.SUCCEEDED, job.retry_of_trial_id.is_(None))


@functools.cache
def superseded_agent_jobs() -> sa.Select[tuple[Any]]:
    """Every job a `replaces_its_ancestors` job retried, directly or through retries
    between; one shared expression, so a statement holds one CTE of that name."""
    # Review (PR 1271, an unscoped closure in every graded read) stands as built: the
    # whole closure is 66 jobs of 7,321 and about 5 ms on the server (EXPLAIN ANALYZE,
    # 2026-10-28); scope it by task when a measured read shows it costs more.
    retries = sa.union(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.retry_of_job_id.is_not(None)
        ),
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.attempt_number > 0
        ),
    ).subquery("retry_jobs")
    retry = sa.orm.aliased(JobSubmission, name="superseding_retry")
    retry_parent = (
        sa.select(_parent_job(retry).label("job_id"))
        .correlate(retry)
        .lateral("superseding_retry_parent")
    )
    ancestors = (
        sa.select(retry_parent.c.job_id)
        .select_from(retries)
        .join(retry, retry.job_id == retries.c.job_id)
        .join(retry_parent, sa.true())
        .where(
            replaces_its_ancestors(retry),
            # Rounds reach a retry only through one of its trials.
            sa.exists().where(Trial.job_id == retry.job_id),
            retry_parent.c.job_id.is_not(None),
        )
        .cte("superseded_agent_jobs", recursive=True)
    )
    parent = sa.orm.aliased(JobSubmission, name="superseded_parent")
    next_parent = (
        sa.select(_parent_job(parent).label("job_id"))
        .correlate(parent)
        .lateral("superseded_next_parent")
    )
    ancestors = ancestors.union(
        sa.select(next_parent.c.job_id)
        .select_from(ancestors)
        .join(parent, parent.job_id == ancestors.c.job_id)
        .join(next_parent, sa.true())
        .where(next_parent.c.job_id.is_not(None))
    )
    return sa.select(ancestors.c.job_id)


def _retry_children(parent_col: Any, *, suffix: str) -> Any:
    """Direct retry children whose `_parent_job` equals *parent_col*."""
    direct = sa.orm.aliased(JobSubmission, name=f"scoped_direct_retry_{suffix}")
    slot_job = sa.orm.aliased(JobSubmission, name=f"scoped_slot_retry_{suffix}")
    slot_exec = sa.orm.aliased(
        RunGroupAttemptExecution, name=f"scoped_slot_exec_{suffix}"
    )
    by_retry = sa.select(direct.job_id.label("job_id")).where(
        direct.retry_of_job_id == parent_col
    )
    by_slot = (
        sa.select(slot_exec.job_id.label("job_id"))
        .join(slot_job, slot_job.job_id == slot_exec.job_id)
        .where(
            slot_exec.predecessor_job_id == parent_col,
            slot_exec.attempt_number > 0,
            slot_job.retry_of_job_id.is_(None),
            ~sa.exists()
            .where(
                RunGroupAttemptCurrentExecution.job_id == slot_exec.predecessor_job_id
            )
            .correlate(slot_exec),
        )
    )
    return sa.union(by_retry, by_slot).subquery().lateral(f"retry_children_{suffix}")


def superseded_among(
    candidate_jobs: sa.Select[tuple[Any]] | Collection[UUID],
) -> sa.Select[tuple[Any]]:
    """Roots of *candidate_jobs* superseded by a retry, walked forward from those roots
    instead of scanning every retry in the database."""
    if isinstance(candidate_jobs, Collection) and not candidate_jobs:
        return sa.select(sa.cast(sa.null(), sa.Uuid).label("job_id")).where(sa.false())
    regraded = sa.orm.aliased(Trial, name="scoped_regraded_trial")
    cand = sa.orm.aliased(JobSubmission, name="scoped_cand_job")
    match = (
        cand.job_id == sa.any_(uuid_array(candidate_jobs))
        if isinstance(candidate_jobs, Collection)
        else cand.job_id.in_(candidate_jobs)
    )
    roots = (
        sa.select(sa.func.coalesce(regraded.job_id, cand.job_id).label("root_job_id"))
        .select_from(cand)
        .outerjoin(regraded, regraded.trial_id == cand.retry_of_trial_id)
        .where(match)
        .distinct()
        .cte("scoped_candidate_roots")
    )
    first_children = _retry_children(roots.c.root_job_id, suffix="base")
    walk = (
        sa.select(roots.c.root_job_id, first_children.c.job_id)
        .select_from(roots)
        .join(first_children, sa.true())
        .cte("scoped_superseded_walk", recursive=True)
    )
    next_children = _retry_children(walk.c.job_id, suffix="step")
    walk = walk.union(
        sa.select(walk.c.root_job_id, next_children.c.job_id)
        .select_from(walk)
        .join(next_children, sa.true())
    )
    winner = sa.orm.aliased(JobSubmission, name="scoped_superseding_job")
    return (
        sa.select(walk.c.root_job_id.label("job_id"))
        .select_from(walk)
        .join(winner, winner.job_id == walk.c.job_id)
        .where(
            replaces_its_ancestors(winner),
            sa.exists().where(Trial.job_id == winner.job_id),
        )
        .distinct()
    )


def replaced_by_retry_among(
    candidate_jobs: sa.Select[tuple[Any]] | Collection[UUID],
) -> sa.ColumnElement[bool]:
    """`replaced_by_retry` scoped to retry chains reachable from *candidate_jobs*."""
    regraded = sa.orm.aliased(Trial, name="regraded_trial")
    regraded_run = (
        sa.select(regraded.job_id)
        .where(regraded.trial_id == JobSubmission.retry_of_trial_id)
        .correlate(JobSubmission)
        .scalar_subquery()
    )
    return sa.func.coalesce(regraded_run, JobSubmission.job_id).in_(
        superseded_among(candidate_jobs)
    )


def replaced_by_retry() -> sa.ColumnElement[bool]:
    """A run a retry replaced, or a regrade of such a run (keyed, as rounds key it, by
    the job of the trial it regrades); graded-run counts and lists leave these out."""
    # Review (PR 1271: nested regrades; a root trial re-owned by a regrade) stands: all
    # 197 production regrades point at a root trial no regrade owns (2026-10-28), and
    # `jobs.retry_grading_job` points new ones at the root, so one hop reaches it.
    regraded = sa.orm.aliased(Trial, name="regraded_trial")
    regraded_run = (
        sa.select(regraded.job_id)
        .where(regraded.trial_id == JobSubmission.retry_of_trial_id)
        .correlate(JobSubmission)
        .scalar_subquery()
    )
    # DISTINCT drops no rows (the closure is a UNION), but Postgres estimates it at 200,
    # so the IN test is hashed once however far it overestimates the recursion.
    return sa.func.coalesce(regraded_run, JobSubmission.job_id).in_(
        superseded_agent_jobs().distinct()
    )


def _retry_lineage(root_jobs: Any) -> Any:
    """Each root's own job and every job it retried, by `_parent_job`, as a CTE."""
    root_job = sa.orm.aliased(JobSubmission, name="leaderboard_root_job")
    agent_lineage = (
        sa.select(
            root_jobs.c.root_trial_id,
            root_job.job_id.label("lineage_job_id"),
            _parent_job(root_job).label("parent_job_id"),
        )
        .select_from(root_jobs)
        .join(root_job, root_job.job_id == root_jobs.c.root_job_id)
        .cte("agent_retry_lineage", recursive=True)
    )
    parent_job = sa.orm.aliased(JobSubmission, name="agent_retry_parent")
    # UNION makes malformed historical cycles converge instead of recursing forever.
    return agent_lineage.union(
        sa.select(
            agent_lineage.c.root_trial_id,
            parent_job.job_id,
            _parent_job(parent_job),
        ).join(parent_job, parent_job.job_id == agent_lineage.c.parent_job_id)
    )


def replaced_attempts(
    trials: Iterable[str], counted: sa.ColumnElement[bool]
) -> sa.Select[tuple[Any, Any, Any]]:
    """(counted trial, replaced trial, its job) for each earlier attempt that the run
    of one of *trials* replaced and *counted* admits; the rounds leave these out."""
    member = sa.orm.aliased(TrialOutcome, name="replacing_outcome")
    root = sa.orm.aliased(Trial, name="replacing_trial")
    root_job = sa.orm.aliased(JobSubmission, name="replacing_job")
    runs = (
        sa.select(
            member.trial_id.label("root_trial_id"),
            root.job_id.label("root_job_id"),
            root.task_id,
            root.evaluation_config_digest,
        )
        .join(root, root.trial_id == member.root_trial_id)
        .join(root_job, root_job.job_id == root.job_id)
        .where(
            member.trial_id == sa.any_(uuid_array(map(UUID, trials))),
            replaces_its_ancestors(root_job),
        )
        .cte("replacing_runs")
    )
    lineage = _retry_lineage(runs)
    job = sa.orm.aliased(JobSubmission, name="replaced_job")
    return (
        sa.select(runs.c.root_trial_id, Trial.trial_id, Trial.job_id)
        .join(lineage, lineage.c.root_trial_id == runs.c.root_trial_id)
        .join(Trial, Trial.job_id == lineage.c.lineage_job_id)
        .join(job, job.job_id == Trial.job_id)
        # Outcomes are what the board counts; a trial never projected has none.
        .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(
            Trial.job_id != runs.c.root_job_id,
            Trial.task_id == runs.c.task_id,
            Trial.evaluation_config_digest.is_not_distinct_from(
                runs.c.evaluation_config_digest
            ),
            # The ungraded rounds' own tests, but for the retry. A regrade ran no agent,
            # so each attempt counts once, as it ended itself, whoever graded it later.
            job.kind == HARBOR_RUN_KIND,
            job.status.in_((RunStatus.SUCCEEDED, RunStatus.FAILED)),
            job.purged_at.is_(None),
            job.retry_of_trial_id.is_(None),
            counted,
        )
        .order_by(Trial.trial_id, runs.c.root_trial_id)
    )


def held_by_a_round() -> sa.ColumnElement[bool]:
    """A stored outcome some round holds, graded or errored; an attempt a successful
    retry replaced is neither, and Analyze counts it in its outcomes alone."""
    return sa.or_(TrialOutcome.eligible, TrialOutcome.ungraded)


def agent_receipt_lineage(root_jobs: Any) -> tuple[Any, Any]:
    """Share retry traversal and sibling-safe task matching for admitted trial roots."""
    agent_lineage = _retry_lineage(root_jobs)
    receipt_root = sa.orm.aliased(Trial, name="receipt_root")
    receipt = sa.orm.aliased(Trial, name="agent_receipt")
    lineage_job = sa.orm.aliased(JobSubmission, name="agent_receipt_job")
    # A job with no trial that never started, or whose agent stage was never placed, ran
    # no agent and adds no receipt; any other started job without a trial stays unknown.
    receipt_jobs = (
        sa.select(agent_lineage.c.root_trial_id, agent_lineage.c.lineage_job_id)
        .join(lineage_job, lineage_job.job_id == agent_lineage.c.lineage_job_id)
        .where(
            sa.or_(
                sa.and_(
                    lineage_job.started_at.is_not(None),
                    sa.or_(
                        lineage_job.failure_stage.is_distinct_from("agent"),
                        lineage_job.failure_reason.is_(None),
                        lineage_job.failure_reason.not_in(UNPLACED_REASONS),
                    ),
                ),
                sa.exists().where(Trial.job_id == lineage_job.job_id),
            )
        )
        .distinct()
        .cte("distinct_agent_receipt_jobs")
    )
    task_trial_counts = (
        sa.select(Trial.job_id, Trial.task_id, sa.func.count().label("trial_count"))
        .where(Trial.job_id.in_(sa.select(receipt_jobs.c.lineage_job_id)))
        .group_by(Trial.job_id, Trial.task_id)
        .cte("receipt_task_trial_counts")
    )
    root_count = task_trial_counts.alias("root_task_trial_count")
    receipt_count = task_trial_counts.alias("receipt_task_trial_count")
    receipts = (
        sa.select(
            receipt_jobs.c.root_trial_id,
            receipt.trial_id.label("receipt_trial_id"),
            receipt.cost_usd,
            receipt.n_input_tokens,
            receipt.n_output_tokens,
            receipt.n_cache_tokens,
            receipt.harbor_payload[RETAINED_METRICS_KEY].label("retained_metrics"),
        )
        .join(receipt_root, receipt_root.trial_id == receipt_jobs.c.root_trial_id)
        .join(
            root_count,
            sa.and_(
                root_count.c.job_id == receipt_root.job_id,
                root_count.c.task_id == receipt_root.task_id,
            ),
        )
        .outerjoin(
            receipt_count,
            sa.and_(
                receipt_count.c.job_id == receipt_jobs.c.lineage_job_id,
                receipt_count.c.task_id == receipt_root.task_id,
            ),
        )
        .outerjoin(
            receipt,
            sa.and_(
                receipt.job_id == receipt_jobs.c.lineage_job_id,
                receipt.task_id == receipt_root.task_id,
                sa.or_(
                    receipt.trial_id == receipt_root.trial_id,
                    sa.and_(
                        receipt.job_id != receipt_root.job_id,
                        root_count.c.trial_count == 1,
                        receipt_count.c.trial_count == 1,
                    ),
                ),
            ),
        )
        # An earlier execution whose trial never started its agent adds no receipt.
        .where(
            sa.or_(
                receipt.trial_id.is_(None),
                receipt.trial_id == receipt_root.trial_id,
                agent_spent_sql(receipt),
            )
        )
        .cte("task_agent_receipts")
    )
    return receipts, agent_lineage
