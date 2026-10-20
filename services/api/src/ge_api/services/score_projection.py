"""Project stored trial, grade and job outcomes for queued task families.

Triggers queue a task family in the transaction that changes its runs; this worker
loop recomputes the whole family from source rows with the same eligibility and
lineage expressions the live readers use, so stored and live eligibility agree."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    JobOutcome,
    JobSubmission,
    ScoreRefreshQueue,
    ScoreRefreshState,
    Task,
    Trial,
    TrialGrade,
    TrialOutcome,
    TrialReward,
)
from ge_api.services.dataset_leaderboard import RoundScope, eligible_round_trials
from ge_api.services.retained_metrics import RETAINED_METRIC_FIELDS
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION, pick_reward
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.trial_policy import authoritative_trial, completed_graded_run
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)
from ge_core.models.trial import RewardStatus

logger = logging.getLogger(__name__)

#: A leased family returns to the queue after this long if its worker died mid-run.
LEASE_SECONDS = 300
#: Failures before a family stops retrying and waits for its next source change.
MAX_ATTEMPTS = 5

OUTCOME_FIELDS = tuple(
    column.name
    for column in TrialOutcome.__table__.columns
    if column.name != "projected_at"
)
GRADE_FIELDS = tuple(column.name for column in TrialGrade.__table__.columns)
JOB_FIELDS = tuple(
    column.name
    for column in JobOutcome.__table__.columns
    if column.name != "projected_at"
)


@dataclass(frozen=True)
class FamilyProjection:
    """Every stored row one task family should hold, keyed as its table is."""

    outcomes: dict[UUID, dict[str, Any]]
    grades: dict[UUID, dict[str, Any]]
    jobs: dict[UUID, dict[str, Any]]


@dataclass(frozen=True)
class ProjectionDifference:
    """One stored value that disagrees with a fresh projection of its source rows."""

    table: str
    key: UUID
    field: str
    stored: Any
    expected: Any


def _family_scope(org: str, name: str) -> RoundScope:
    """Every run of one task family, in one pool, each at the version it ran."""
    task = sa.orm.aliased(Task, name="family_task")

    def members(statement: sa.Select[Any]) -> sa.Select[Any]:
        """*statement*'s trials of this family."""
        return statement.join(task, task.task_id == Trial.task_id).where(
            task.org == org, task.name == name
        )

    return RoundScope(
        restrict_lineage=members,
        restrict_rounds=lambda statement, _root_agent_job: members(statement),
        round_pool=sa.literal_column("'family'", sa.Text),
        task_version=task.version,
    )


def _outcome_class(trial: Any, statuses: set[str]) -> str:
    """The run-group outcome precedence: failed, void, scored, then unscored."""
    payload = trial.harbor_payload or {}
    if payload.get(ATTEMPT_OUTCOME_KEY) == "failed":
        return "failed"
    if trial.exception_type is not None or RewardStatus.ERRORED in statuses:
        return "void"
    if RewardStatus.SCORED in statuses:
        return "scored"
    return "unscored"


def _root(trial_id: UUID, parents: dict[UUID, UUID | None]) -> UUID:
    """Walk regrade parents to the run a grade belongs to; a cycle stops where it
    closes, as the lineage CTE's UNION makes historical cycles converge."""
    seen = {trial_id}
    current = trial_id
    while (parent := parents.get(current)) is not None and parent not in seen:
        seen.add(parent)
        current = parent
    return current


def _grade_status(rewards: Sequence[Any]) -> str:
    """One status for a grade: errored if any dimension errored, else the primary's."""
    if any(row.status == RewardStatus.ERRORED for row in rewards):
        return str(RewardStatus.ERRORED)
    primary = [row for row in rewards if row.dimension == PREFERRED_REWARD_DIMENSION]
    return str(primary[0].status) if primary else "missing"


def _best_display_reward(rewards: Iterable[Any]) -> float | None:
    """The run list's best reward: the primary dimension's max, else any's max."""
    values = [row for row in rewards if row.value is not None]
    preferred = [
        row.value for row in values if row.dimension == PREFERRED_REWARD_DIMENSION
    ]
    if preferred:
        return max(preferred)
    return max((row.value for row in values), default=None)


async def compute_family(
    session: AsyncSession, org: str, name: str
) -> FamilyProjection:
    """Recompute one family's rows from source tables without writing anything."""
    eligible_cte = eligible_round_trials(
        _family_scope(org, name), include_sample_order=True
    )
    eligible = {
        row.trial_id: row
        for row in (await session.execute(sa.select(eligible_cte))).all()
    }
    duration = sa.extract("epoch", Trial.finished_at - Trial.started_at)
    trials = (
        await session.execute(
            sa.select(
                Trial.trial_id,
                Trial.job_id,
                Trial.task_id,
                Trial.task_digest,
                Trial.exception_type,
                Trial.finished_at,
                Trial.cost_usd,
                Trial.harbor_payload,
                Trial.evaluation_config_digest,
                duration.label("runtime_seconds"),
                authoritative_trial(Trial).label("authoritative"),
                Task.version.label("task_version"),
                JobSubmission.retry_of_trial_id,
                JobSubmission.submitted_at,
                JobSubmission.submitted_by,
            )
            .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .join(Task, Task.task_id == Trial.task_id)
            .where(
                Task.org == org,
                Task.name == name,
                JobSubmission.kind == HARBOR_RUN_KIND,
            )
        )
    ).all()
    trial_ids = [row.trial_id for row in trials]
    rewards: dict[UUID, list[Any]] = {trial_id: [] for trial_id in trial_ids}
    if trial_ids:
        for row in (
            await session.execute(
                sa.select(
                    TrialReward.trial_id,
                    TrialReward.dimension,
                    TrialReward.value,
                    TrialReward.status,
                ).where(TrialReward.trial_id.in_(trial_ids))
            )
        ).all():
            rewards[row.trial_id].append(row)
    jobs = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                completed_graded_run().label("eligible"),
            )
            .join(Task, Task.task_id == JobSubmission.task_id)
            .where(
                Task.org == org,
                Task.name == name,
                JobSubmission.kind == HARBOR_RUN_KIND,
            )
        )
    ).all()
    parents = {row.trial_id: row.retry_of_trial_id for row in trials}
    outcomes: dict[UUID, dict[str, Any]] = {}
    grades: dict[UUID, dict[str, Any]] = {}
    for trial in trials:
        trial_rewards = rewards[trial.trial_id]
        statuses = {str(row.status) for row in trial_rewards}
        score = next(
            (
                row.value
                for row in trial_rewards
                if row.dimension == PREFERRED_REWARD_DIMENSION
                and row.status == RewardStatus.SCORED
            ),
            None,
        )
        ranked = eligible.get(trial.trial_id)
        root = _root(trial.trial_id, parents)
        runtime = trial.runtime_seconds
        outcomes[trial.trial_id] = {
            "trial_id": trial.trial_id,
            "job_id": trial.job_id,
            "task_id": trial.task_id,
            "task_org": org,
            "task_name": name,
            "task_version": trial.task_version,
            "task_digest": trial.task_digest,
            "root_trial_id": ranked.root_trial_id if ranked is not None else root,
            "authoritative": bool(trial.authoritative),
            "eligible": ranked is not None,
            "outcome_class": _outcome_class(trial, statuses),
            "no_answer": (trial.harbor_payload or {}).get(SCORE_REASON_KEY)
            == NO_ANSWER,
            "score_reward": score,
            "display_reward": pick_reward(
                (row.dimension, row.value) for row in trial_rewards
            )[1],
            "evaluation_config_digest": trial.evaluation_config_digest,
            "contributor_user_id": (
                ranked.contributor_user_id if ranked is not None else trial.submitted_by
            ),
            "order_started_at": ranked.order_started_at if ranked else None,
            "root_agent_job_id": ranked.root_agent_job_id if ranked else None,
            "root_finished_at": ranked.root_finished_at if ranked else None,
            "finished_at": trial.finished_at,
            "cost_usd": trial.cost_usd,
            "runtime_seconds": float(runtime) if runtime is not None else None,
            "is_imported": bool(ranked.is_imported) if ranked else None,
            "attempt_count": ranked.attempt_count if ranked else None,
            **{
                f"retained_{field}": (
                    (ranked.retained_metrics or {}).get(field) if ranked else None
                )
                for field in RETAINED_METRIC_FIELDS
            },
        }
        # A regrade's trial is a grade even without a reward: stored, not counted.
        if trial_rewards or trial.retry_of_trial_id is not None:
            grades[trial.trial_id] = {
                "grade_trial_id": trial.trial_id,
                "run_trial_id": root,
                "grading_job_id": trial.job_id,
                "reward": score,
                "status": _grade_status(trial_rewards),
                "submitted_at": trial.submitted_at,
                "authoritative": ranked is not None,
            }
    by_job: dict[UUID, list[Any]] = {}
    for trial in trials:
        by_job.setdefault(trial.job_id, []).append(trial)
    job_rows: dict[UUID, dict[str, Any]] = {}
    for job in jobs:
        members = by_job.get(job.job_id, [])
        retained = [trial for trial in members if trial.authoritative]
        job_rows[job.job_id] = {
            "job_id": job.job_id,
            "task_org": org,
            "task_name": name,
            "eligible": bool(job.eligible),
            "best_display_reward": _best_display_reward(
                row for trial in retained for row in rewards[trial.trial_id]
            ),
            "trial_count": len(members),
            "graded_count": sum(
                1
                for trial in members
                if outcomes[trial.trial_id]["score_reward"] is not None
            ),
        }
    return FamilyProjection(outcomes=outcomes, grades=grades, jobs=job_rows)


async def _bump_comparisons(session: AsyncSession, org: str, name: str) -> None:
    """Re-dirty prepared comparisons that read this family, after its rows changed,
    so a rebuild never publishes numbers from before this projection."""
    await session.execute(
        sa.text(
            """
WITH family AS (
 SELECT task_id FROM tasks WHERE org = :org AND name = :name
), dependencies AS (
 SELECT benchmark_id AS id FROM custom_benchmark_tasks
  WHERE task_id IN (SELECT task_id FROM family)
 UNION SELECT g.custom_benchmark_id FROM run_groups g
  JOIN run_group_tasks m USING (group_id)
  WHERE m.task_id IN (SELECT task_id FROM family)
), bumped AS (
 INSERT INTO comparison_source_versions(benchmark_id, version)
  SELECT benchmark_id, 1 FROM custom_benchmarks
  WHERE benchmark_id IN (SELECT id FROM dependencies)
   AND EXISTS (SELECT 1 FROM sync_authorization_epoch WHERE id = 1 AND enabled)
  ORDER BY benchmark_id
 ON CONFLICT (benchmark_id) DO UPDATE
  SET version = comparison_source_versions.version + 1
 RETURNING benchmark_id
)
UPDATE comparison_reads SET generation = generation + 1, attempts = 0,
 available_at = CASE WHEN generation = published_generation
  THEN clock_timestamp() ELSE available_at END,
 dirty_since = COALESCE(dirty_since, clock_timestamp())
WHERE benchmark_id IN (SELECT benchmark_id FROM bumped)
"""
        ),
        {"org": org, "name": name},
    )


async def project_family(
    session: AsyncSession, org: str, name: str
) -> FamilyProjection:
    """Replace one family's stored rows with a fresh projection, inside the caller's
    transaction, serialized per family so two projectors never interleave."""
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(sa.func.hashtext(f"score:{org}/{name}"))
        )
    )
    projection = await compute_family(session, org, name)
    stored = sa.select(TrialOutcome.trial_id).where(
        TrialOutcome.task_org == org, TrialOutcome.task_name == name
    )
    await session.execute(
        sa.delete(TrialGrade).where(
            sa.or_(
                TrialGrade.grade_trial_id.in_(stored),
                TrialGrade.grade_trial_id.in_(list(projection.grades)),
            )
        )
    )
    # By key too: a task renamed into this family may still hold rows under its old one.
    await session.execute(
        sa.delete(TrialOutcome).where(
            sa.or_(
                sa.and_(TrialOutcome.task_org == org, TrialOutcome.task_name == name),
                TrialOutcome.trial_id.in_(list(projection.outcomes)),
            )
        )
    )
    await session.execute(
        sa.delete(JobOutcome).where(
            sa.or_(
                sa.and_(JobOutcome.task_org == org, JobOutcome.task_name == name),
                JobOutcome.job_id.in_(list(projection.jobs)),
            )
        )
    )
    for table, rows in (
        (TrialOutcome, projection.outcomes),
        (TrialGrade, projection.grades),
        (JobOutcome, projection.jobs),
    ):
        if rows:
            await session.execute(sa.insert(table), list(rows.values()))
    await _bump_comparisons(session, org, name)
    return projection


async def project_once(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """Lease and project the family queued longest; False when nothing is ready."""
    lease = uuid4()
    async with sessions() as session, session.begin():
        leased = (
            await session.execute(
                sa.text(
                    """
WITH ready AS (
 SELECT q.task_org, q.task_name, min(q.queued_at) AS first_queued
 FROM score_refresh_queue q
 LEFT JOIN score_refresh_state s USING (task_org, task_name)
 WHERE s.task_org IS NULL OR s.available_at <= clock_timestamp()
 GROUP BY q.task_org, q.task_name
 ORDER BY first_queued, q.task_org, q.task_name LIMIT 1
)
INSERT INTO score_refresh_state AS s (task_org, task_name, lease_id, available_at)
 SELECT task_org, task_name, :lease,
  clock_timestamp() + :seconds * interval '1 second' FROM ready
ON CONFLICT (task_org, task_name) DO UPDATE SET lease_id = EXCLUDED.lease_id,
 available_at = EXCLUDED.available_at,
 attempts = CASE WHEN s.failed_at IS NULL THEN s.attempts ELSE 0 END,
 failed_at = NULL
WHERE s.available_at <= clock_timestamp()
RETURNING s.task_org, s.task_name, s.attempts
"""
                ),
                {"lease": lease, "seconds": LEASE_SECONDS},
            )
        ).first()
        if leased is None:
            return False
        org, name, attempts = leased
        # Delete only the ids read here; the projection below sees them all. Ids are
        # not in commit order, so deleting up to the largest one could drop a change.
        queued = list(
            await session.scalars(
                sa.select(ScoreRefreshQueue.queue_id).where(
                    ScoreRefreshQueue.task_org == org,
                    ScoreRefreshQueue.task_name == name,
                )
            )
        )
    state = (
        ScoreRefreshState.task_org == org,
        ScoreRefreshState.task_name == name,
        ScoreRefreshState.lease_id == lease,
    )
    consumed = sa.delete(ScoreRefreshQueue).where(
        ScoreRefreshQueue.queue_id.in_(queued)
    )
    try:
        async with sessions() as session, session.begin():
            await project_family(session, org, name)
            await session.execute(consumed)
            await session.execute(sa.delete(ScoreRefreshState).where(*state))
    except Exception as exc:
        failures = attempts + 1
        logger.warning(
            "score projection failed family=%s/%s attempt=%d type=%s error=%s",
            org,
            name,
            failures,
            type(exc).__name__,
            exc,
        )
        failed = failures >= MAX_ATTEMPTS
        async with sessions() as session, session.begin():
            if failed:
                # Consumed into the failure: only a new change re-queues the family.
                await session.execute(consumed)
            await session.execute(
                sa.update(ScoreRefreshState)
                .where(*state)
                .values(
                    lease_id=None,
                    attempts=failures,
                    last_error=f"{type(exc).__name__}: {exc}"[:2000],
                    available_at=sa.func.clock_timestamp()
                    + sa.literal_column(
                        "interval '0 seconds'"
                        if failed
                        else f"interval '{2**failures} seconds'"
                    ),
                    failed_at=sa.func.clock_timestamp() if failed else None,
                )
            )
    return True


async def run_score_projection(
    sessions: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Drain the refresh queue until stopped, polling each second when it is empty."""
    while not stop.is_set():
        try:
            worked = await project_once(sessions)
        except Exception as exc:
            logger.warning("score projection queue failed type=%s", type(exc).__name__)
            worked = False
        if not worked:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)


def _compare(
    table: str,
    fields: Sequence[str],
    stored: dict[UUID, dict[str, Any]],
    expected: dict[UUID, dict[str, Any]],
) -> list[ProjectionDifference]:
    """Field-by-field differences between stored and expected rows of one table."""
    differences = []
    for key in sorted(stored.keys() | expected.keys(), key=str):
        have, want = stored.get(key), expected.get(key)
        if have is None or want is None:
            differences.append(
                ProjectionDifference(
                    table, key, "<row>", have is not None, want is not None
                )
            )
            continue
        differences.extend(
            ProjectionDifference(table, key, field, have[field], want[field])
            for field in fields
            if have[field] != want[field]
        )
    return differences


async def projection_differences(
    session: AsyncSession, families: Sequence[tuple[str, str]] | None = None
) -> tuple[list[ProjectionDifference], int]:
    """Compare stored rows with a fresh projection for every family not waiting in
    the queue; returns the differences and how many queued families were skipped."""
    queued = set(
        (
            await session.execute(
                sa.select(
                    ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name
                ).distinct()
            )
        ).all()
    )
    if families is None:
        families = [
            tuple(row)
            for row in (
                await session.execute(
                    sa.select(Task.org, Task.name)
                    .join(JobSubmission, JobSubmission.task_id == Task.task_id)
                    .where(JobSubmission.kind == HARBOR_RUN_KIND)
                    .distinct()
                    .order_by(Task.org, Task.name)
                )
            ).all()
        ]
    differences: list[ProjectionDifference] = []
    skipped = 0
    for org, name in families:
        if (org, name) in queued:
            skipped += 1
            continue
        expected = await compute_family(session, org, name)
        outcomes = {
            row.trial_id: {field: getattr(row, field) for field in OUTCOME_FIELDS}
            for row in await session.scalars(
                sa.select(TrialOutcome).where(
                    TrialOutcome.task_org == org, TrialOutcome.task_name == name
                )
            )
        }
        grade_rows = {
            row.grade_trial_id: {field: getattr(row, field) for field in GRADE_FIELDS}
            for row in await session.scalars(
                sa.select(TrialGrade).where(
                    TrialGrade.grade_trial_id.in_(
                        list(outcomes) + list(expected.outcomes)
                    )
                )
            )
        }
        job_rows = {
            row.job_id: {field: getattr(row, field) for field in JOB_FIELDS}
            for row in await session.scalars(
                sa.select(JobOutcome).where(
                    JobOutcome.task_org == org, JobOutcome.task_name == name
                )
            )
        }
        differences += _compare(
            "trial_outcomes", OUTCOME_FIELDS, outcomes, expected.outcomes
        )
        differences += _compare(
            "trial_grades", GRADE_FIELDS, grade_rows, expected.grades
        )
        differences += _compare("job_outcomes", JOB_FIELDS, job_rows, expected.jobs)
    return differences, skipped
