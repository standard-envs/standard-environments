"""Rebuild stored trial, grade and job outcomes for the lineages a transaction changed,
before it commits, using the live readers' own expressions so the two agree."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_session, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.util import await_only

from ge_api.db.background import retry_beside
from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    DraftRevisionRun,
    GatewayCallRecord,
    JobGatewayRoute,
    JobOutcome,
    JobSubmission,
    RunGroupAttemptExecution,
    ScoreRefreshQueue,
    Task,
    Trial,
    TrialGrade,
    TrialMetricProjection,
    TrialMetricValue,
    TrialOutcome,
    TrialReward,
)
from ge_api.db.tables.gateway_routes import TTFT_CALL_PREDICATE
from ge_api.services.agent_receipts import agent_spent_sql
from ge_api.services.board_inputs import (
    backfill_stored_inputs,
    class_of_failure,
    input_rows,
    misclassed_families,
)
from ge_api.services.dataset_leaderboard import RoundScope, family_round_rows
from ge_api.services.gateway_ttft import trial_ttft
from ge_api.services.leaderboard_usage import usage_by_root
from ge_api.services.lock_order import (
    PLAN_OWNERS,
    LockOrderError,
    lock_families,
    lock_runs,
    reach,
    unplanned_jobs,
)
from ge_api.services.metric_registry import (
    TTFT_METRIC_KEYS,
    RewardInput,
    TrialMetricInput,
    extract_metrics,
)
from ge_api.services.pass_timing import (
    DRAIN_BOARD_STEPS,
    DRAIN_BOARD_TIMING,
    DrainBoardTiming,
    lap,
    startup_pass,
)
from ge_api.services.retained_metrics import (
    RETAINED_METRIC_FIELDS,
    RETAINED_METRIC_LABELS,
    retained_metric_columns,
)
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.reward_rules import (
    display_reward,
    project_trial_reward,
    reward_rows,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.score_drain import LEAVE_KEY, can_drain, request_score_drain
from ge_api.services.trace_metrics import current_projection, revision_of
from ge_api.services.trace_tool_metrics import TOOL_CLASSES
from ge_api.services.trial_policy import (
    agent_worked,
    agent_worked_sql,
    authoritative_trial,
    completed_graded_run,
    counted_trial,
    grade_status_unscored,
    outcome_class,
    trial_runtime_seconds,
)
from ge_api.services.visibility import job_evidence_allowed
from ge_core.harbor.attempt_outcome import (
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
)
from ge_core.models.trial import RewardStatus
from ge_core.process_logging import info_line
from ge_core.reward_map import ProjectedReward, sentinel_scores

logger = logging.getLogger(__name__)
#: `drain`'s timing line, which production reads in every process.
_drain_line = info_line(f"{__name__}.drain")

#: The name of `project_queued`'s whole pass, and the retry keys and names of its two
#: halves.
START_PASS = "score worker start pass"
REPAIR_STORED = "repair of stored boards and totals"
PROJECT_QUEUED = "score projection of queued changes"
#: Immediate retries of a projection that hit a lock timeout, deadlock or
#: serialization failure; any other error is a bug, recorded on the queue row.
TRANSIENT_ATTEMPTS = 3
#: Set while a drain (`DRAINING_KEY`) or `project_before_locks` (`SETTLING_KEY`) runs,
#: so their steps settle nothing; `DEFER_KEY` holds the jobs and family-wide families
#: a drain leaves its caller.
DRAINING_KEY = "score_draining"
SETTLING_KEY = "score_settling"
DEFER_KEY = "score_deferred"
#: The families a path recounts after its drain, which locks their publications too.
PLAN_RECOUNTS = "score_plan_recounts"
#: The queue rows a drain failed in this transaction; its commit leaves them.
FAILED_KEY = "score_failed"
STARTUP_DEFER_KEY = "score_defer_startup"
#: SQLSTATEs worth an immediate retry: serialization, deadlock, lock not available.
TRANSIENT_STATES = frozenset({"40001", "40P01", "55P03"})
_DRAIN_TIMING_KEY = "score_drain_timings"


@dataclass(eq=False)
class _DrainLine:
    """A drain's exit measurements, held until its successful projection commits."""

    clock: Callable[[], float]
    values: tuple[int, ...] | None = None

    def log(self, projected_at: float | None = None) -> None:
        """Emit completed measurements, with zero hold time when nothing committed."""
        if self.values is None:
            return
        held = 0.0 if projected_at is None else self.clock() - projected_at
        _drain_line.info(
            "score drain families=%d jobs=%d statements=%d skip_ms=%d "
            "projection_ms=%d run_lock_ms=%d marks_ms=%d totals_ms=%d campaign_ms=%d "
            "comparisons_ms=%d total_ms=%d family_lock_ms=%d turn_lock_ms=%d "
            "owner_lock_ms=%d holdings_ms=%d mark_select_ms=%d mark_write_ms=%d "
            "owners=%d setup_rows=%d db_ms=%d projection_to_commit_ms=%d",
            *self.values,
            round(held * 1000),
        )


def _note_projection(session: Session, line: _DrainLine) -> None:
    """Keep the earliest projection end that survives this transaction's savepoints."""
    owner = session.get_nested_transaction() or session.get_transaction()
    frames = session.info.setdefault(_DRAIN_TIMING_KEY, {})
    frame = frames.setdefault(owner, {})
    frame.setdefault(line, line.clock())


def commit_drain_timings(session: Session) -> None:
    """Merge released savepoints' measurements, or log them after root commit."""
    frames = session.info.get(_DRAIN_TIMING_KEY)
    if not frames:
        return
    nested = session.get_nested_transaction()
    if nested is not None:
        parent = frames.setdefault(nested.parent, {})
        for line, ended in frames.pop(nested, {}).items():
            parent[line] = min(parent.get(line, ended), ended)
        return
    for frame in session.info.pop(_DRAIN_TIMING_KEY).values():
        for line, ended in frame.items():
            line.log(ended)


def discard_drain_timings(session: Session, transaction: SessionTransaction) -> None:
    """Drop an ended frame; uncommitted completed drains log a zero commit window."""
    frames = session.info.get(_DRAIN_TIMING_KEY)
    if frames is None:
        return
    discarded = [frames.pop(transaction, {})]
    if transaction.parent is None:
        discarded.extend(frames.values())
        session.info.pop(_DRAIN_TIMING_KEY, None)
    for frame in discarded:
        for line in frame:
            line.log()


def _finish_drain_line(session: Session, line: _DrainLine, raised: bool) -> None:
    """Buffer successful drains; raised or projection-free calls log at drain exit."""
    frames = session.info.get(_DRAIN_TIMING_KEY, {})
    if not raised and any(line in frame for frame in frames.values()):
        return
    for frame in frames.values():
        frame.pop(line, None)
    line.log()


OUTCOME_FIELDS = tuple(
    column.name
    for column in TrialOutcome.__table__.columns
    if column.name != "projected_at"
)
VALUE_FIELDS = ("value", "complete")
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
    #: Keyed by (trial_id, metric_key).
    metric_values: dict[tuple[UUID, str], dict[str, Any]]
    #: The evaluation-config digests of the stored outcomes this projection replaced.
    replaced: frozenset[str] = frozenset()
    #: The tables in which this projection wrote or deleted a row.
    moved: frozenset[str] = frozenset()

    @property
    def digests(self) -> set[str]:
        """The evaluation-config digests of the trials it rewrote; a trial re-keyed to
        another digest leaves its old configuration, so both follow."""
        found = {row["evaluation_config_digest"] for row in self.outcomes.values()}
        return {digest for digest in found | self.replaced if digest is not None}


@dataclass(frozen=True)
class ProjectionDifference:
    """One stored value that disagrees with a fresh projection of its source rows."""

    table: str
    key: UUID | str
    field: str
    stored: Any
    expected: Any


def _family_scope(
    org: str, name: str, jobs: Sequence[UUID] | None = None
) -> RoundScope:
    """Every run of one task family, in one pool, each at the version it ran; *jobs*
    keeps only those jobs' trials."""
    task = sa.orm.aliased(Task, name="family_task")

    def members(statement: sa.Select[Any]) -> sa.Select[Any]:
        """*statement*'s trials of this family, within *jobs* when given."""
        statement = statement.join(task, task.task_id == Trial.task_id).where(
            task.org == org, task.name == name
        )
        if jobs is not None:
            statement = statement.where(Trial.job_id == sa.any_(uuid_array(jobs)))
        return statement

    return RoundScope(
        restrict_lineage=members,
        restrict_rounds=lambda statement, _root_agent_job: members(statement),
        round_pool=sa.literal_column("'family'", sa.Text),
        task_version=task.version,
    )


def _has_reward(status: str) -> sa.ColumnElement[bool]:
    """Whether the selected trial has any reward dimension in `status`."""
    return (
        sa.exists()
        .where(TrialReward.trial_id == Trial.trial_id, TrialReward.status == status)
        .correlate(Trial)
    )


def _root(trial_id: UUID, parents: dict[UUID, UUID | None]) -> UUID:
    """Walk regrade parents to the run a grade belongs to; a cycle stops where it
    closes, as the lineage CTE's UNION makes historical cycles converge."""
    seen = {trial_id}
    current = trial_id
    while (parent := parents.get(current)) is not None and parent not in seen:
        seen.add(parent)
        current = parent
    return current


def _grade_status(rewards: Sequence[Any], trial_grade_status: str | None = None) -> str:
    """One status for a grade: withheld or errored first, else primary's status."""
    if trial_grade_status in ("withheld", "errored"):
        return trial_grade_status
    if any(row.status == RewardStatus.ERRORED for row in rewards):
        return str(RewardStatus.ERRORED)
    primary = [row for row in rewards if row.dimension == PREFERRED_REWARD_DIMENSION]
    if primary and trial_grade_status != "incomplete":
        return str(primary[0].status)
    return "incomplete" if trial_grade_status == "incomplete" else "missing"


@dataclass(frozen=True)
class _LoadedJob:
    """One job's shared eligibility flag, taken once from the family read."""

    job_id: UUID
    eligible: bool


def _family_jobs(scope: Sequence[UUID] | None, family_tasks: sa.Select[Any]) -> sa.CTE:
    """Each family job once, with `completed_graded_run` and a purge exclusion.
    Materialized so a trial row does not run that count again."""
    # Review (2026-11-25, whole-family OR): both arms are membership. A submitted
    # family task, or a trial in the family; a spanning job and a moved trial need
    # both. No plan showed unrelated jobs scanned, and the statement budget does
    # not measure one.
    eligible = sa.and_(
        JobSubmission.purged_at.is_(None),
        completed_graded_run(),
    )
    return (
        sa.select(JobSubmission.job_id, eligible.label("job_eligible"))
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            sa.or_(
                JobSubmission.task_id.in_(family_tasks),
                sa.exists().where(
                    Trial.job_id == JobSubmission.job_id,
                    Trial.task_id.in_(family_tasks),
                ),
            ),
            *(
                ()
                if scope is None
                else (JobSubmission.job_id == sa.any_(uuid_array(scope)),)
            ),
        )
        .cte("family_jobs")
        .prefix_with("MATERIALIZED")
    )


def _trial_detail(org: str, name: str, scope: Sequence[UUID] | None) -> sa.Select[Any]:
    """Every harbor trial of the family. Eligibility is joined once per job.
    Joined to the round rows in the same statement, not issued beside them."""
    return (
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            Trial.task_id,
            Trial.task_digest,
            Trial.grader_task_digest,
            Trial.rubric_revision,
            Trial.grade_status,
            Trial.exception_type,
            Trial.finished_at,
            Trial.cost_usd,
            Trial.harbor_payload,
            Trial.evaluation_config_digest,
            Trial.agent_name,
            Trial.n_input_tokens,
            Trial.n_cache_tokens,
            Trial.n_output_tokens,
            Trial.artifacts_digest,
            JobSubmission.output_dir,
            JobSubmission.failure_reason,
            sa.cast(trial_runtime_seconds(), sa.Float).label("runtime_seconds"),
            authoritative_trial(Trial).label("authoritative"),
            counted_trial(Trial).label("counted"),
            outcome_class(
                Trial,
                errored=_has_reward(RewardStatus.ERRORED),
                scored=_has_reward(RewardStatus.SCORED),
            ).label("outcome_class"),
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
            *(() if scope is None else (Trial.job_id == sa.any_(uuid_array(scope)),)),
        )
    )


def _family_statement(
    org: str, name: str, scope: Sequence[UUID] | None
) -> sa.CompoundSelect[Any]:
    """Trials, their round facts and jobs with no trial here, as one statement.
    Eligibility is `completed_graded_run`, read once per job."""
    # Review (2026-11-25, round inventory): trial rounds still filter with
    # completed_graded_run in the shared round statement, as before this fold.
    # family_jobs materializes the job row only. That per-trial filter is not a
    # new repeat, and dropping it would change which trials enter a round.
    ranked = family_round_rows(_family_scope(org, name, scope))
    family_tasks = sa.select(Task.task_id).where(Task.org == org, Task.name == name)
    jobs = _family_jobs(scope, family_tasks)
    detail = _trial_detail(org, name, scope).subquery("family_trial_detail")
    loaded = (
        sa.select(
            *detail.c,
            jobs.c.job_eligible,
            ranked.c.root_trial_id,
            ranked.c.contributor_user_id,
            ranked.c.order_started_at,
            ranked.c.root_agent_job_id,
            ranked.c.root_finished_at,
            ranked.c.is_imported,
            ranked.c.attempt_count,
            ranked.c.retained_metrics,
            ranked.c.from_ungraded,
        )
        .select_from(detail)
        .join(jobs, jobs.c.job_id == detail.c.job_id)
        .outerjoin(ranked, ranked.c.trial_id == detail.c.trial_id)
    ).subquery("family_loaded_trials")
    present = {
        "job_id": jobs.c.job_id,
        "job_eligible": jobs.c.job_eligible,
    }
    jobless = (
        sa.select(
            *[
                present.get(column.key, sa.cast(sa.null(), column.type)).label(
                    column.key
                )
                for column in loaded.c
            ]
        )
        .select_from(jobs)
        .where(
            ~sa.exists().where(
                Trial.job_id == jobs.c.job_id,
                Trial.task_id.in_(family_tasks),
            )
        )
    )
    return sa.union_all(sa.select(*loaded.c), jobless)


async def _read_family(
    session: AsyncSession, statement: sa.CompoundSelect[Any], *, family_wide: bool
) -> list[Any]:
    """Run the family's one read. Family-wide lineage turns nested loops off;
    a scoped read keeps them on (0.21 s against 0.88 s off, production 2026-10-22)."""
    if not family_wide:
        return list((await session.execute(statement)).all())
    previous = await session.scalar(
        sa.select(sa.func.current_setting("enable_nestloop"))
    )
    await session.execute(sa.select(sa.func.set_config("enable_nestloop", "off", True)))
    rows = (await session.execute(statement)).all()
    await session.execute(
        sa.select(sa.func.set_config("enable_nestloop", previous, True))
    )
    return list(rows)


async def _load_family(
    session: AsyncSession, org: str, name: str, scope: Sequence[UUID] | None
) -> tuple[dict[UUID, Any], dict[UUID, Any], list[Any], list[_LoadedJob]]:
    """Eligible rows, ungraded rows, trials and jobs from one read in this drain.
    Later steps use these rows; the drain does not query them again."""
    rows = await _read_family(
        session, _family_statement(org, name, scope), family_wide=scope is None
    )
    eligible: dict[UUID, Any] = {}
    ungraded: dict[UUID, Any] = {}
    trials: list[Any] = []
    jobs: dict[UUID, _LoadedJob] = {}
    for row in rows:
        if row.job_id not in jobs:
            jobs[row.job_id] = _LoadedJob(row.job_id, bool(row.job_eligible))
        if row.trial_id is None:
            continue
        trials.append(row)
        if row.from_ungraded is True:
            ungraded[row.trial_id] = row
        elif row.from_ungraded is False:
            eligible[row.trial_id] = row
    return eligible, ungraded, trials, list(jobs.values())


async def _metric_values(
    session: AsyncSession, trials: Sequence[Any], rewards: dict[UUID, list[Any]]
) -> dict[tuple[UUID, str], dict[str, Any]]:
    """Every registry metric each trial has a value for, from its own stored facts;
    trace projections stream through one at a time so a family never sits in memory."""
    ids = uuid_array(t.trial_id for t in trials)
    job_trials = {
        row.job_id: row.n
        for row in await session.execute(
            sa.select(Trial.job_id, sa.func.count().label("n"))
            .where(Trial.job_id == sa.any_(uuid_array({t.job_id for t in trials})))
            .group_by(Trial.job_id)
        )
    }
    ttft = await trial_ttft(session, {t.job_id for t in trials})
    by_trial = {t.trial_id: t for t in trials}
    values: dict[tuple[UUID, str], dict[str, Any]] = {}

    def record(trial: Any, trace: Any) -> None:
        """Store what the registry extracts for one trial and its saved trace."""
        runtime = trial.runtime_seconds
        source = TrialMetricInput(
            agent_name=trial.agent_name,
            n_input_tokens=trial.n_input_tokens,
            n_cache_tokens=trial.n_cache_tokens,
            n_output_tokens=trial.n_output_tokens,
            cost_usd=trial.cost_usd,
            runtime_seconds=float(runtime)
            if runtime is not None and runtime >= 0
            else None,
            harbor_payload=trial.harbor_payload,
            job_trial_count=job_trials.get(trial.job_id, 1),
            rewards=[
                RewardInput(r.dimension, r.value, r.status)
                for r in rewards[trial.trial_id]
            ],
            trace=trace,
            ttft_ms=ttft.get(trial.trial_id),
        )
        for key, measured in extract_metrics(source).items():
            values[(trial.trial_id, key)] = {
                "trial_id": trial.trial_id,
                "metric_key": key,
                "value": measured.value,
                "complete": measured.complete,
            }

    traced: set[UUID] = set()
    stream = await session.stream_scalars(
        sa.select(TrialMetricProjection)
        .where(TrialMetricProjection.trial_id == sa.any_(ids))
        .execution_options(yield_per=100)
    )
    async for cached in stream:
        trial = by_trial[cached.trial_id]
        revision = revision_of(
            trial.artifacts_digest,
            trial.output_dir,
            trial.finished_at,
            trial.harbor_payload,
        )
        record(trial, current_projection(cached, revision, allow_prior=True))
        traced.add(cached.trial_id)
    for trial in trials:
        if trial.trial_id not in traced:
            record(trial, None)
    return values


async def compute_family(
    session: AsyncSession, org: str, name: str, scope: Sequence[UUID] | None = None
) -> FamilyProjection:
    """Recompute one family's rows from source tables without writing anything;
    *scope* limits it to those jobs, which must be whole lineages (`lineage_jobs`)."""
    eligible, ungraded, trials, jobs = await _load_family(session, org, name, scope)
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
                ).where(TrialReward.trial_id == sa.any_(uuid_array(trial_ids)))
            )
        ).all():
            rewards[row.trial_id].append(row)
    parents = {row.trial_id: row.retry_of_trial_id for row in trials}
    outcomes: dict[UUID, dict[str, Any]] = {}
    grades: dict[UUID, dict[str, Any]] = {}
    rules = await reward_rows(session, {trial.task_id for trial in trials})
    for trial in trials:
        trial_rewards = rewards[trial.trial_id]
        rule = rules[trial.task_id]
        worked = agent_worked(trial.harbor_payload, trial.n_output_tokens)
        grade_status = getattr(trial, "grade_status", None)
        projected = project_trial_reward(
            {
                r.dimension: r.value
                for r in trial_rewards
                if r.status == RewardStatus.SCORED and r.value is not None
            },
            rule,
            worked=worked,
            agent_name=trial.agent_name,
        )
        shown_reward = display_reward(
            ((r.dimension, r.value) for r in trial_rewards),
            rule,
            agent_name=trial.agent_name,
            worked=worked,
        )[1]
        if grade_status_unscored(grade_status):
            projected = ProjectedReward(score=None, solved=None, unscored=True)
            shown_reward = None
        score = projected.score
        # A sentinel with no agent output leaves the run unpositioned, like an error.
        # Review (#1265): the job row keeps the shared SQL eligibility; all 3 stored
        # sentinels followed agent output (2026-11-01), so no job is graded without one.
        if projected.unscored:
            ranked_row = eligible.pop(trial.trial_id, None)
            if ranked_row is not None:
                ungraded[trial.trial_id] = ranked_row
        # Order, root and run metrics are lineage facts both sets carry alike.
        ranked = eligible.get(trial.trial_id) or ungraded.get(trial.trial_id)
        root = _root(trial.trial_id, parents)
        runtime = trial.runtime_seconds
        outcome = (
            "unscored"
            if grade_status_unscored(grade_status) and trial.outcome_class == "scored"
            else trial.outcome_class
        )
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
            "eligible": trial.trial_id in eligible,
            "ungraded": trial.trial_id in ungraded,
            "outcome_class": outcome,
            "failure_class": class_of_failure(
                outcome,
                trial.failure_reason,
                trial.harbor_payload,
                trial.n_output_tokens,
                regrade=trial.retry_of_trial_id is not None,
            ),
            "no_answer": (trial.harbor_payload or {}).get(SCORE_REASON_KEY)
            == NO_ANSWER,
            "refusal": (trial.harbor_payload or {}).get(SCORE_REASON_KEY) == REFUSAL,
            "score_reward": score,
            "solved": projected.solved,
            "display_reward": shown_reward,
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
                for field in (*RETAINED_METRIC_FIELDS, *RETAINED_METRIC_LABELS)
            },
        }
        # A regrade's trial is a grade even without a reward: stored, not counted.
        if (
            trial_rewards
            or trial.retry_of_trial_id is not None
            or grade_status == "withheld"
        ):
            # Review (PR 4301), shown invalid: STA-1075B wires Trial ingest; copying
            # these nullable columns keeps `_write_projection` from raising KeyError.
            grades[trial.trial_id] = {
                "grade_trial_id": trial.trial_id,
                "run_trial_id": root,
                "grading_job_id": trial.job_id,
                "reward": score,
                "status": _grade_status(trial_rewards, grade_status),
                "submitted_at": trial.submitted_at,
                "counted": trial.trial_id in eligible,
                "grader_task_digest": trial.grader_task_digest,
                "rubric_revision": trial.rubric_revision,
            }
    # Usage is read once per scored run here, so leaderboards never rebuild receipts.
    usage = await usage_by_root(
        session, {row.root_trial_id for row in eligible.values()}
    )
    for trial_id, outcome in outcomes.items():
        outcome["usage"] = usage.get(trial_id)
    by_job: dict[UUID, list[Any]] = {}
    for trial in trials:
        by_job.setdefault(trial.job_id, []).append(trial)
    job_rows: dict[UUID, dict[str, Any]] = {}
    for job in jobs:
        members = by_job.get(job.job_id, [])
        best, solved = _job_best(members, outcomes)
        job_rows[job.job_id] = {
            "job_id": job.job_id,
            "task_org": org,
            "task_name": name,
            "eligible": job.eligible,
            "best_display_reward": best,
            "solved": solved,
            "trial_count": len(members),
            "graded_count": sum(
                1
                for trial in members
                if outcomes[trial.trial_id]["score_reward"] is not None
            ),
        }
    values = await _metric_values(session, trials, rewards)
    values |= input_rows(outcomes, values)
    return FamilyProjection(
        outcomes=outcomes, grades=grades, jobs=job_rows, metric_values=values
    )


def _job_best(
    members: Sequence[Any], outcomes: dict[UUID, dict[str, Any]]
) -> tuple[float | None, bool | None]:
    """The run list's best reward and solved flag: the authoritative trials' best grade,
    counted trials first so a voided sibling's grade never leads."""
    graded = [
        (trial, outcomes[trial.trial_id])
        for trial in members
        if trial.authoritative
        and outcomes[trial.trial_id]["display_reward"] is not None
    ]
    pool = [outcome for trial, outcome in graded if trial.counted] or [
        outcome for _, outcome in graded
    ]
    if not pool:
        return None, None
    flags = [outcome["solved"] for outcome in pool if outcome["solved"] is not None]
    return max(outcome["display_reward"] for outcome in pool), (
        any(flags) if flags else None
    )


# Review finding (split persistence into its own module) shown invalid: the extraction
# is beyond this PR's purpose; project_family holds the family lock for these writes.
async def _write_projection(
    session: AsyncSession, model: Any, rows: dict[Any, Any]
) -> int:
    """Insert new rows and update only rows whose stored business fields changed;
    returns how many it wrote."""
    if not rows:
        return 0
    table = model.__table__
    keys = {column.name for column in table.primary_key}
    fields = [
        column for column in table.columns if column.name not in keys | {"projected_at"}
    ]
    columns = [column for column in table.columns if column.name != "projected_at"]
    proposed = (
        sa.func.unnest(
            *(
                sa.literal(
                    [row[column.name] for row in rows.values()],
                    type_=sa.ARRAY(column.type),
                )
                for column in columns
            )
        )
        .table_valued(*(column.name for column in columns))
        .render_derived()
    )
    equal = sa.exists(
        sa.select(1)
        .select_from(table)
        .where(
            *(
                column == proposed.c[column.name]
                if column.name in keys
                else column.is_not_distinct_from(proposed.c[column.name])
                for column in columns
            )
        )
        .correlate(proposed)
    )
    incoming = sa.select(*(proposed.c[column.name] for column in columns)).where(~equal)
    statement = insert(table).from_select([column.name for column in columns], incoming)
    values = {column.name: statement.excluded[column.name] for column in fields}
    if "projected_at" in table.c:
        values["projected_at"] = sa.func.clock_timestamp()
    written = await session.execute(
        statement.on_conflict_do_update(
            index_elements=list(table.primary_key),
            set_=values,
            where=sa.or_(
                *(
                    column.is_distinct_from(statement.excluded[column.name])
                    for column in fields
                )
            ),
        )
    )
    return int(written.rowcount)  # type: ignore[attr-defined]


async def project_family(
    session: AsyncSession, org: str, name: str, jobs: Sequence[UUID] | None = None
) -> FamilyProjection:
    """Update one family's stored rows under its advisory lock.
    A score drain advances listing fingerprints separately via project_changes."""
    await lock_families(session, [(org, name)])
    projection = await compute_family(session, org, name, jobs)
    family = sa.and_(TrialOutcome.task_org == org, TrialOutcome.task_name == name)
    if jobs is not None:
        family = sa.and_(family, TrialOutcome.job_id == sa.any_(uuid_array(jobs)))
    stored = sa.select(TrialOutcome.trial_id).where(family)
    replaced = await session.scalars(
        sa.select(TrialOutcome.evaluation_config_digest).where(
            sa.or_(
                family,
                TrialOutcome.trial_id == sa.any_(uuid_array(projection.outcomes)),
            )
        )
    )
    projection = replace(projection, replaced=frozenset(d for d in replaced if d))
    moved: set[str] = set()

    async def clear(model: Any, *stale: sa.ColumnElement[bool]) -> None:
        """Delete the *stale* rows of one table, noting it when there were any."""
        cleared = await session.execute(sa.delete(model).where(*stale))
        if cleared.rowcount:  # type: ignore[attr-defined]
            moved.add(model.__tablename__)

    values_kept = in_arrays(
        (TrialMetricValue.trial_id, TrialMetricValue.metric_key),
        uuid_array(trial_id for trial_id, _ in projection.metric_values),
        text_array(key for _, key in projection.metric_values),
    )
    await clear(
        TrialMetricValue,
        sa.or_(
            TrialMetricValue.trial_id.in_(stored),
            TrialMetricValue.trial_id == sa.any_(uuid_array(projection.outcomes)),
        ),
        ~values_kept,
    )
    await clear(
        TrialGrade,
        sa.or_(
            TrialGrade.grade_trial_id.in_(stored),
            TrialGrade.grade_trial_id == sa.any_(uuid_array(projection.grades)),
        ),
        TrialGrade.grade_trial_id != sa.all_(uuid_array(projection.grades)),
    )
    # By key too: a task renamed into this family may still hold rows under its old one.
    await clear(
        TrialOutcome,
        sa.or_(
            family,
            TrialOutcome.trial_id == sa.any_(uuid_array(projection.outcomes)),
        ),
        TrialOutcome.trial_id != sa.all_(uuid_array(projection.outcomes)),
    )
    job_rows = sa.and_(JobOutcome.task_org == org, JobOutcome.task_name == name)
    if jobs is not None:
        job_rows = sa.and_(job_rows, JobOutcome.job_id == sa.any_(uuid_array(jobs)))
    await clear(
        JobOutcome, job_rows, JobOutcome.job_id != sa.all_(uuid_array(projection.jobs))
    )
    for table, rows in (
        (TrialOutcome, projection.outcomes),
        (TrialGrade, projection.grades),
        (JobOutcome, projection.jobs),
        (TrialMetricValue, projection.metric_values),
    ):
        if await _write_projection(session, table, rows):
            moved.add(table.__tablename__)
    return replace(projection, moved=frozenset(moved))


#: Every job one link away from `:jobs`, both ways: regrades, agent retries, slot
#: replacements, graded agent jobs, and stored roots, which outlive a deleted source.
_LINKS = """
SELECT j.retry_of_job_id FROM job_submissions j WHERE j.job_id = ANY(:jobs)
UNION SELECT j.job_id FROM job_submissions j WHERE j.retry_of_job_id = ANY(:jobs)
UNION SELECT j.source_agent_job_id FROM job_submissions j WHERE j.job_id = ANY(:jobs)
UNION SELECT j.job_id FROM job_submissions j WHERE j.source_agent_job_id = ANY(:jobs)
UNION SELECT e.predecessor_job_id FROM run_group_attempt_executions e
 WHERE e.job_id = ANY(:jobs) AND e.attempt_number > 0
UNION SELECT e.job_id FROM run_group_attempt_executions e
 WHERE e.predecessor_job_id = ANY(:jobs) AND e.attempt_number > 0
UNION SELECT t.job_id FROM job_submissions j
 JOIN trials t ON t.trial_id = j.retry_of_trial_id WHERE j.job_id = ANY(:jobs)
UNION SELECT j.job_id FROM trials t
 JOIN job_submissions j ON j.retry_of_trial_id = t.trial_id WHERE t.job_id = ANY(:jobs)
UNION SELECT r.job_id FROM trial_outcomes o
 JOIN trial_outcomes r ON r.trial_id = o.root_trial_id WHERE o.job_id = ANY(:jobs)
UNION SELECT d.job_id FROM trial_outcomes o
 JOIN trial_outcomes d ON d.root_trial_id = o.trial_id WHERE o.job_id = ANY(:jobs)
UNION SELECT o.root_agent_job_id FROM trial_outcomes o WHERE o.job_id = ANY(:jobs)
UNION SELECT o.job_id FROM trial_outcomes o WHERE o.root_agent_job_id = ANY(:jobs)
"""


async def lineage_jobs(session: AsyncSession, jobs: Sequence[UUID]) -> list[UUID]:
    """*jobs* and every job sharing a regrade, agent-retry or stored lineage with them,
    walked through source and stored rows alike, so a deleted job's lineage counts."""
    seen = set(jobs)
    frontier = set(jobs)
    while frontier:
        linked = await session.scalars(
            sa.text(_LINKS).bindparams(
                sa.bindparam("jobs", list(frontier), type_=sa.ARRAY(sa.Uuid))
            )
        )
        frontier = {job for job in linked if job is not None} - seen
        seen |= frontier
    return sorted(seen)


async def _projection_maxima(
    session: AsyncSession, org: str, name: str, scope: Sequence[UUID] | None
) -> dict[UUID, Any]:
    """Read the outcome timestamp fingerprint for each job before projecting."""
    query = sa.select(
        TrialOutcome.job_id, sa.func.max(TrialOutcome.projected_at)
    ).where(TrialOutcome.task_org == org, TrialOutcome.task_name == name)
    if scope is not None:
        query = query.where(TrialOutcome.job_id == sa.any_(uuid_array(scope)))
    rows = await session.execute(query.group_by(TrialOutcome.job_id))
    return {job: maximum for job, maximum in rows}


async def _advance_projection_maxima(
    session: AsyncSession, org: str, name: str, previous: dict[UUID, Any]
) -> None:
    """Move unchanged job fingerprints after source queue work under the family lock."""
    if not previous:
        return
    statement = sa.text("""
        WITH previous AS (
            SELECT unnest(CAST(:jobs AS uuid[])) AS job_id,
                   unnest(CAST(:maxima AS timestamptz[])) AS maximum
        ), chosen AS (
            SELECT DISTINCT ON (o.job_id) o.trial_id, o.projected_at, p.maximum
            FROM trial_outcomes o JOIN previous p ON p.job_id = o.job_id
            WHERE o.task_org = :org AND o.task_name = :name
            ORDER BY o.job_id, o.projected_at DESC, o.trial_id
        )
        UPDATE trial_outcomes o
        SET projected_at = greatest(
            clock_timestamp(), c.maximum + interval '1 microsecond'
        )
        FROM chosen c
        WHERE o.trial_id = c.trial_id AND c.projected_at <= c.maximum
    """).bindparams(
        sa.bindparam("jobs", type_=sa.ARRAY(sa.Uuid)),
        sa.bindparam("maxima", type_=sa.ARRAY(sa.DateTime(timezone=True))),
    )
    await session.execute(
        statement,
        {
            "jobs": list(previous),
            "maxima": list(previous.values()),
            "org": org,
            "name": name,
        },
    )


async def project_changes(
    session: AsyncSession, changes: Sequence[tuple[str, str, UUID | None]]
) -> dict[tuple[str, str], FamilyProjection]:
    """Project each family's changed lineages, or the whole family when a change names
    no job, in key order so two transactions take family locks the same way."""
    families: dict[tuple[str, str], set[UUID] | None] = {}
    projections: dict[tuple[str, str], FamilyProjection] = {}
    for org, name, job in changes:
        jobs = families.get((org, name), set())
        if job is None or jobs is None:
            families[(org, name)] = None
        else:
            families[(org, name)] = jobs | {job}
    for (org, name), jobs in sorted(families.items()):
        scope = None if jobs is None else await lineage_jobs(session, sorted(jobs))
        await lock_families(session, [(org, name)])
        previous = await _projection_maxima(session, org, name, scope)
        projection = await project_family(session, org, name, scope)
        await _advance_projection_maxima(session, org, name, previous)
        projections[(org, name)] = projection
    return projections


def _withdrawable(jobs: Collection[UUID]) -> sa.Select[Any]:
    """For each stored job of *jobs*, whether it holds a trial, whether its stored row
    still counts one, and each thing that hides its trials."""
    holds = sa.exists().where(Trial.job_id == JobSubmission.job_id)
    counted = sa.exists().where(
        JobOutcome.job_id == JobSubmission.job_id, JobOutcome.trial_count > 0
    )
    draft = sa.exists().where(DraftRevisionRun.job_id == JobSubmission.job_id)
    return sa.select(
        JobSubmission.job_id,
        holds.label("holds_trial"),
        counted.label("counted_trial"),
        (~job_evidence_allowed(None)).label("private"),
        holds.where(Trial.owner_only.is_(True)).label("owner_only"),
        draft.label("draft"),
    ).where(JobSubmission.job_id == sa.any_(uuid_array(jobs)))


def _withdraws(job: Any) -> bool:
    """Whether a changed job may take a shown score away: a private, owner-only or draft
    one, or one whose last trial went. A launch has shown none, so it takes none."""
    if not job.holds_trial:
        return bool(job.counted_trial)
    return bool(job.private or job.owner_only or job.draft)


async def _removes(session: AsyncSession, rows: Sequence[Any]) -> bool:
    """Whether queue rows may remove or hide data: a family-wide row a task's change
    or delete queued, a job gone or purged, or a non-insert job that `_withdraws`."""
    if any(row.job_id is None and not row.queued_by_insert for row in rows):
        return True
    jobs = {row.job_id for row in rows if row.job_id is not None}
    if not jobs:
        return False
    ids = uuid_array(jobs)
    alive = await session.scalars(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.job_id == sa.any_(ids),
            JobSubmission.purged_at.is_(None),
        )
    )
    if len(set(alive)) < len(jobs):
        return True
    # Only non-insert rows (updates/deletes) can hide previously public data;
    # a freshly inserted job or private launch has nothing to withdraw.
    non_insert_jobs = {
        row.job_id
        for row in rows
        if row.job_id is not None and not row.queued_by_insert
    }
    if not non_insert_jobs:
        return False
    found = await session.execute(_withdrawable(non_insert_jobs))
    return any(_withdraws(job) for job in found)


async def _holds_a_trial(session: AsyncSession, rows: Sequence[Any]) -> bool:
    """Whether a queued job holds a trial, all a board reads; a launch, or a retry or
    cancel before any trial landed, holds none."""
    # Review finding (PR 1306, a job that lost its last trial marks nothing) does not
    # hold: `_removes` finds it by the count its stored row keeps. Owned-run deletion
    # and purge set `purged_at`, which it reads too. A trial outlives its job (NULL).
    ids = uuid_array({row.job_id for row in rows})
    return bool(
        await session.scalar(sa.select(sa.exists().where(Trial.job_id == sa.any_(ids))))
    )


async def unscored_families(
    session: AsyncSession, queued: Sequence[Any]
) -> set[tuple[str, str]]:
    """The families whose queue rows all change a task and nothing else (no job) and
    that hold no trial, Harbor job or stored outcome row: nothing to score or clear."""
    families = {(row.task_org, row.task_name) for row in queued}
    families -= {(row.task_org, row.task_name) for row in queued if row.job_id}
    if not families:
        return set()
    ordered = sorted(families)
    candidates = (
        sa.func.unnest(
            sa.literal([org for org, _ in ordered], sa.ARRAY(sa.Text)),
            sa.literal([name for _, name in ordered], sa.ARRAY(sa.Text)),
        )
        .table_valued("org", "name")
        .render_derived()
    )
    # Review (job-less stored outcome rows) does not hold as a gap: a trial outcome
    # cascades from its trial, so only an imported trial with no `task_id` is found by
    # the outcome branch alone, and a stored job row and a Harbor job by the last two.
    scored = sa.union(
        sa.select(Task.org, Task.name)
        .join(Trial, Trial.task_id == Task.task_id)
        .join(
            candidates,
            sa.and_(candidates.c.org == Task.org, candidates.c.name == Task.name),
        ),
        sa.select(TrialOutcome.task_org, TrialOutcome.task_name).join(
            candidates,
            sa.and_(
                candidates.c.org == TrialOutcome.task_org,
                candidates.c.name == TrialOutcome.task_name,
            ),
        ),
        sa.select(JobOutcome.task_org, JobOutcome.task_name).join(
            candidates,
            sa.and_(
                candidates.c.org == JobOutcome.task_org,
                candidates.c.name == JobOutcome.task_name,
            ),
        ),
        sa.select(Task.org, Task.name)
        .join(JobSubmission, JobSubmission.task_id == Task.task_id)
        .join(
            candidates,
            sa.and_(candidates.c.org == Task.org, candidates.c.name == Task.name),
        )
        .where(JobSubmission.kind == HARBOR_RUN_KIND),
    )
    return families - {(org, name) for org, name in await session.execute(scored)}


# Families one drain sweep locks and commits at a time, under Postgres' lock table.
SWEEP_FAMILIES = 500


async def _unlocked_unscored(
    session: AsyncSession, queued: Sequence[Any]
) -> set[tuple[str, str]]:
    """The unscored families whose `project_family` lock is free, rechecked under it,
    held to commit; a family a projector holds is left to the projection."""
    ordered = sorted(await unscored_families(session, queued))
    if not ordered:
        return set()
    candidates = (
        sa.func.unnest(
            sa.literal([org for org, _ in ordered], sa.ARRAY(sa.Text)),
            sa.literal([name for _, name in ordered], sa.ARRAY(sa.Text)),
        )
        .table_valued("org", "name")
        .render_derived()
    )
    free = await session.execute(
        sa.select(candidates.c.org, candidates.c.name).where(
            sa.func.pg_try_advisory_xact_lock(
                sa.func.hashtext(
                    sa.func.concat("score:", candidates.c.org, "/", candidates.c.name)
                )
            )
        )
    )
    held = set(free.all())
    for org, name in held:
        reach(session, "families", f"score:{org}/{name}")
    return await unscored_families(
        session, [r for r in queued if (r.task_org, r.task_name) in held]
    )


async def skip_unscored(
    session: AsyncSession,
    queued: Sequence[Any],
    deferred: dict[tuple[str, str], list[int]] | None = None,
) -> list[Any]:
    """*queued* without the rows of families with nothing to score, dequeued unprojected
    and their boards marked once; with *deferred* the drain marks them later."""
    # Imported here because the board reads leaderboards, whose modules import this one.
    from ge_api.services.analyze_rebuild import request_rebuilds
    from ge_api.services.analyze_stats import mark_family_boards
    from ge_api.services.campaign_cells import follow_queued_jobs
    from ge_api.services.canonical_task_counts import (
        lock_canonical_members,
        refresh_canonical_task_counts,
    )
    from ge_api.services.completed_rounds import mark_round_registry
    from ge_api.services.leaderboard_totals import store_task_totals
    from ge_api.services.publication_ranking import refresh_publication_run_counts

    if queued:
        await lock_canonical_members(
            session,
            families={(r.task_org, r.task_name) for r in queued},
            follow_runs=False,
        )
    try:
        async with session.begin_nested():
            skipped = await _unlocked_unscored(session, queued)
            if not skipped:
                return list(queued)
            ids = [r.queue_id for r in queued if (r.task_org, r.task_name) in skipped]
            if deferred is not None:
                # The drain marks these with its other boards, after its owner locks.
                for row in queued:
                    if (row.task_org, row.task_name) in skipped:
                        deferred.setdefault((row.task_org, row.task_name), []).append(
                            row.queue_id
                        )
                return [r for r in queued if (r.task_org, r.task_name) not in skipped]
            await _dequeue(session, ids)
            # A skipped parent can hold only a returned fork's runs, so it marks too.
            await mark_round_registry(session, skipped)
            # Review (#1830, pass these rows' jobs) does not hold: `unscored_families`
            # takes only families whose rows are all job-less task changes and that hold
            # no trial or job, so no account's run is behind this family-wide mark.
            if owners := await mark_family_boards(session, skipped):
                request_rebuilds(session, owners, cause="score_data")
            # A family whose last trial went keeps no totals; a fork's parent refills.
            await store_task_totals(session, owners, skipped)
            # Recount after owner locks are taken inside `mark_family_boards`.
            await refresh_publication_run_counts(session, families=skipped)
            await refresh_canonical_task_counts(session, families=skipped)
            # As the drain does, the skipped task changes follow their carried tiles.
            await follow_queued_jobs(session, (), families=skipped)
    except LockOrderError:
        raise
    except Exception as exc:
        # A failed skip undoes only itself; every row goes on to the projection.
        logger.warning("score skip failed type=%s error=%s", type(exc).__name__, exc)
        return list(queued)
    return [row for row in queued if (row.task_org, row.task_name) not in skipped]


def _is_bulk(queued: Sequence[Any]) -> bool:
    """Whether these rows span several families, which the drain projects later."""
    return len({(row.task_org, row.task_name) for row in queued}) > 1


async def queue_parked_batch_trial(session: AsyncSession, job_id: UUID) -> None:
    """Send the parked trial through the same score refresh as a requeued trial."""
    source = (
        sa.select(Task.org, Task.name, RunGroupAttemptExecution.job_id)
        .join(
            RunGroupAttemptExecution, RunGroupAttemptExecution.task_id == Task.task_id
        )
        .where(RunGroupAttemptExecution.job_id == job_id)
        .distinct()
    )
    await session.execute(
        sa.insert(ScoreRefreshQueue).from_select(
            ("task_org", "task_name", "job_id"), source
        )
    )


async def project_pending(session: AsyncSession) -> None:
    """Project this transaction's changes and earlier rows of the same families; a bulk
    or drain-only change that removes nothing waits for the drain; failures mark it."""
    defer_startup = session.info.pop(STARTUP_DEFER_KEY, False)
    left_to_drain = session.info.pop(LEAVE_KEY, False)
    # `before_commit` runs before the commit's own flush, so pending writes go first.
    await session.flush()
    in_commit = ScoreRefreshQueue.xact_id == sa.func.txid_current_if_assigned()
    mine = sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name).where(
        in_commit
    )
    queued = (
        await session.execute(
            sa.select(*QUEUE_COLUMNS, in_commit.label("in_commit")).where(
                sa.tuple_(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name).in_(
                    mine
                )
            )
        )
    ).all()
    left = session.info.get(FAILED_KEY, ())
    queued = [row for row in queued if row.queue_id not in left]
    if not queued:
        return
    # Only this commit's rows decide: an older insert or removal row would project
    # inline under a revoke's board-key lock; the drain takes it with its family.
    own = [row for row in queued if row.in_commit]
    if (
        defer_startup
        and own
        and all(row.drain_only for row in own)
        and not await _removes(session, own)
    ):
        return
    later = _is_bulk(queued) or all(row.drain_only for row in own)
    starter = can_drain()
    # Before `_removes`, which counts a private job's re-read trial as a removal.
    if starter and left_to_drain:
        if reread := [row.queue_id for row in own if row.job_id]:
            await session.execute(
                sa.update(ScoreRefreshQueue)
                .where(ScoreRefreshQueue.queue_id.in_(reread))
                .values(drain_only=True)
                .execution_options(synchronize_session=False)
            )
        request_score_drain(session)
        return
    if starter and later and not await _removes(session, own):
        request_score_drain(session)
        return
    # Leave concurrent jobs outside the member plan queued for a fresh transaction.
    # This writer's own rows still go through the lock-order checks.
    external = {r.job_id for r in queued if not r.in_commit and r.job_id}
    if starter and external and (late := unplanned_jobs(session, external)):
        queued = [r for r in queued if r.in_commit or r.job_id not in late]
        request_score_drain(session)
    await drain(session, queued)


async def project_before_locks(
    session: AsyncSession,
    owners: Collection[UUID] = (),
    *,
    defer: bool = False,
    recounts: Collection[tuple[str, str]] = (),
) -> tuple[set[UUID], set[tuple[str, str]]]:
    """Project queued families and settled asks before a path marks or locks campaigns;
    *owners* and *recounts* join its locks, *defer* returns what is left to follow."""
    # Imported here because the run-ends module reaches this one through the boards.
    from ge_api.services.run_ends import ask_settled_now

    deferred: tuple[set[UUID], set[tuple[str, str]]] = (set(), set())
    if session.info.get(DRAINING_KEY) or session.info.get(SETTLING_KEY):
        return deferred
    session.info[SETTLING_KEY] = True
    session.info[PLAN_OWNERS] = set(owners)
    if recounts:
        session.info[PLAN_RECOUNTS] = set(recounts)
    if defer:
        session.info[DEFER_KEY] = deferred
    try:
        await project_pending(session)
        await ask_settled_now(session)
    finally:
        for key in (SETTLING_KEY, PLAN_OWNERS, PLAN_RECOUNTS, DEFER_KEY):
            session.info.pop(key, None)
    return deferred


async def project_then_mark(
    session: AsyncSession,
    mark: Callable[[], Awaitable[None]],
    owners: Collection[UUID] = (),
    recounts: Collection[tuple[str, str]] = (),
) -> None:
    """`project_before_locks` with its campaign follow held, *mark*, then that follow;
    a queued job can be a campaign tile's run, and marks come before campaigns."""
    from ge_api.services.campaign_cells import follow_queued_jobs
    from ge_api.services.comparison_verdicts import follow_comparisons

    projected, changed = await project_before_locks(
        session, owners, defer=True, recounts=recounts
    )
    # The drain's timing log ends before this follow, so its campaign_ms omits it.
    await mark()
    await follow_queued_jobs(session, projected, families=changed)
    await follow_comparisons(session, projected)


def _unlocked_queue_ids(ids: Sequence[int]) -> sa.Select[tuple[int]]:
    """Unlocked queue rows of *ids*, ordered by `queue_id`, with `SKIP LOCKED` so
    drains never block on a writer bumping a row before taking member locks."""
    return (
        sa.select(ScoreRefreshQueue.queue_id)
        .where(
            ScoreRefreshQueue.queue_id
            == sa.any_(sa.literal(ids, sa.ARRAY(sa.BigInteger)))
        )
        .order_by(ScoreRefreshQueue.queue_id)
        .with_for_update(skip_locked=True)
    )


async def _dequeue(session: AsyncSession, ids: Sequence[int]) -> None:
    """Delete unlocked queue rows of *ids*, leaving any row locked by a writer."""
    await session.execute(
        sa.delete(ScoreRefreshQueue).where(
            ScoreRefreshQueue.queue_id.in_(_unlocked_queue_ids(ids))
        )
    )


async def _still_queued(session: AsyncSession, queued: Sequence[Any]) -> list[Any]:
    """*queued* without rows already dequeued or locked by another writer; locks
    surviving rows in `queue_id` order with `SKIP LOCKED` to stay deadlock-free."""
    if not queued:
        return []
    ids = [row.queue_id for row in queued]
    alive = set(await session.scalars(_unlocked_queue_ids(ids)))
    return [row for row in queued if row.queue_id in alive]


def _lap(laps: dict[str, float], step: str) -> AbstractContextManager[None]:
    """`lap` on this module's clock, which the drain's tests replace."""
    return lap(laps, step, lambda: time.monotonic())


async def drain(session: AsyncSession, queued: Sequence[Any]) -> int:
    """Project *queued* rows per family, mark the boards holding them, ask for their
    rebuild after commit and move campaign cells; returns the failures."""

    def clock() -> float:
        """Read the drain's patchable monotonic clock."""
        return time.monotonic()

    line = _DrainLine(clock)
    tally = _Tally(board=DrainBoardTiming(clock), line=line)
    cursors: dict[Any, float] = {}

    def count(
        _conn: Any, _cursor: Any, _sql: Any, _args: Any, context: Any, _many: Any
    ) -> None:
        """Count one statement and start its client-side cursor duration."""
        tally.statements += 1
        cursors[context] = clock()

    def finished(
        _conn: Any, _cursor: Any, _sql: Any, _args: Any, context: Any, _many: Any
    ) -> None:
        """Add a cursor's driver, network and scheduling time, not server CPU time."""
        if (began := cursors.pop(context, None)) is not None:
            tally.laps["db"] = tally.laps.get("db", 0.0) + clock() - began

    def failed(context: sa.ExceptionContext) -> None:
        """Account for a failed cursor only when this drain started its context."""
        if context.connection is connection:
            finished(None, None, None, None, context.execution_context, None)

    # Review (take the connection only once rows remain) does not hold: every caller
    # (project_pending, _project_families, testing.drain_score_queue) has just run a
    # statement on this session, so this returns the connection it holds.
    connection = (await session.connection()).sync_connection
    assert connection is not None
    started = clock()
    sa.event.listen(connection, "before_cursor_execute", count)
    sa.event.listen(connection, "after_cursor_execute", finished)
    sa.event.listen(connection.engine, "handle_error", failed)
    token = DRAIN_BOARD_TIMING.set(None)
    session.info[DRAINING_KEY] = True
    raised = True
    try:
        result = await _drain(session, queued, tally)
        raised = False
        return result
    finally:
        DRAIN_BOARD_TIMING.reset(token)
        session.info.pop(DRAINING_KEY, None)
        sa.event.remove(connection, "before_cursor_execute", count)
        sa.event.remove(connection, "after_cursor_execute", finished)
        sa.event.remove(connection.engine, "handle_error", failed)
        # Logged for any call given rows, raised or not, with what it counted so far.
        if queued:
            laps = {**tally.laps, "marks": tally.marks()}
            line.values = (
                tally.families,
                len(tally.projected),
                tally.statements,
                *(round(laps.get(step, 0.0) * 1000) for step in DRAIN_STEPS),
                round((clock() - started) * 1000),
                round(laps.get("family_lock", 0.0) * 1000),
                round(laps.get("turn_lock", 0.0) * 1000),
                *(
                    round(tally.board.laps.get(step, 0.0) * 1000)
                    for step in DRAIN_BOARD_STEPS
                ),
                len(tally.board.owners),
                tally.board.setup_rows,
                round(laps.get("db", 0.0) * 1000),
            )
            _finish_drain_line(session.sync_session, line, raised)


@dataclass
class _Tally:
    """What one `drain` call has counted, readable even after it raised."""

    board: DrainBoardTiming
    line: _DrainLine
    laps: dict[str, float] = field(default_factory=dict)
    families: int = 0
    projected: set[UUID] = field(default_factory=set)
    statements: int = 0
    #: When the family loop started and, once reached, ended.
    looping: float | None = None
    looped: float | None = None

    def marks(self) -> float:
        """The loop's time less its projection, run-end reads and totals, to now if it
        raised; derived, not lapped, so the loop keeps its indentation."""
        if self.looping is None:
            return 0.0
        end = time.monotonic() if self.looped is None else self.looped
        spent = sum(
            self.laps.get(step, 0.0) for step in ("projection", "run_lock", "totals")
        )
        return end - self.looping - spent


#: The steps `drain` times, in the order its line logs them.
DRAIN_STEPS = (
    "skip",
    "projection",
    "run_lock",
    "marks",
    "totals",
    "campaign",
    "comparisons",
)


@dataclass
class _Plan:
    """What one family's drain reads before it writes: its rows, runs and boards."""

    rows: list[Any]
    jobs: set[UUID] = field(default_factory=set)
    marks_family: bool = False
    removes: bool = False
    closed: set[UUID] = field(default_factory=set)
    going: bool = False
    holds: bool = False
    finished: set[UUID] = field(default_factory=set)
    ended: set[tuple[str, str]] = field(default_factory=set)
    #: The families whose boards this family's rows mark.
    marks: set[tuple[str, str]] = field(default_factory=set)


async def _isolated(
    session: AsyncSession, work: Callable[[], Awaitable[None]]
) -> Exception | None:
    """Run *work* in a savepoint, again after a transient failure; returns the error
    that stopped it, None when it finished."""
    error: Exception | None = None
    for _attempt in range(TRANSIENT_ATTEMPTS):
        try:
            async with session.begin_nested():
                await work()
            return None
        except DBAPIError as exc:
            error = exc
            if getattr(exc.orig, "sqlstate", None) not in TRANSIENT_STATES:
                break
        except LockOrderError:
            raise
        except Exception as exc:
            error = exc
            break
    return error


async def _fail(
    session: AsyncSession, ids: Sequence[int], label: str, error: Exception
) -> None:
    """Log *label*'s failure and keep its queue rows, stamped, for the next change,
    which this transaction's commit leaves to it."""
    logger.warning(
        "score projection failed family=%s type=%s error=%s",
        label,
        type(error).__name__,
        error,
    )
    await session.execute(
        sa.update(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.queue_id.in_(_unlocked_queue_ids(ids)))
        .values(
            failed_at=sa.func.clock_timestamp(),
            last_error=f"{type(error).__name__}: {error}"[:2000],
        )
    )
    # Review finding (the key outlives a rolled-back savepoint) cannot happen: no caller
    # rolls back a savepoint that projected and then commits. The builder retries only
    # on ForkRefused, raised before forks.py projects; a follow's savepoint locks
    # campaigns first, so a projection there raises LockOrderError before any _fail.
    session.info.setdefault(FAILED_KEY, set()).update(ids)


async def _decide(
    session: AsyncSession,
    plan: _Plan,
    laps: dict[str, float],
    planned: Collection[UUID],
) -> None:
    """Read what a family's rows ask of runs and boards, writing nothing; a run the
    re-read just found stays going."""
    from ge_api.services.run_ends import (
        run_families,
        run_jobs,
        runs_ended,
        settled_runs,
    )

    rows, (org, name) = plan.rows, (plan.rows[0].task_org, plan.rows[0].task_name)
    # A removal or any family-wide row marks the family's boards, an insert's too: it
    # only waits for the drain, a board still reads it.
    plan.removes = await _removes(session, rows)
    plan.marks_family = plan.removes or any(row.job_id is None for row in rows)
    # Read even beside a family-wide row: a run's last job in the same batch still ends
    # the run for the other families it touched.
    with _lap(laps, "run_lock"):
        plan.closed, plan.going = await runs_ended(session, plan.jobs, planned)
        # A metric re-read changes no job's status, so it ends no run by itself.
        # Reviews do not hold: `leave_to_drain`'s two callers write only a trial's
        # metric row, and a board holding no task of this family counts no trial of it.
        acted = {row.job_id for row in rows if row.job_id and not row.drain_only}
        if plan.closed and acted < plan.jobs:
            plan.closed &= await settled_runs(session, acted)
    plan.holds = plan.marks_family or await _holds_a_trial(session, rows)
    # A run still going (a paused one is not, `_unsettled`) asks for nothing: its score
    # mark is held, and its end asks once.
    if plan.holds and plan.going and not plan.marks_family:
        plan.marks = {(org, name)}
    elif plan.holds or plan.closed:
        # A run's last job marks every board the run touched that may count it; a
        # removal or task change marks every board.
        plan.finished = await run_jobs(session, plan.closed)
        plan.ended = await run_families(session, plan.closed)
        plan.marks = {(org, name), *plan.ended}


async def _project_only(
    session: AsyncSession, org: str, name: str, plan: _Plan, tally: _Tally
) -> FamilyProjection | None:
    """Project one family and mark its round registry, returning its projection."""
    from ge_api.services.completed_rounds import mark_round_registry

    with _lap(tally.laps, "projection"):
        projections = await project_changes(
            session, [(org, name, row.job_id) for row in plan.rows]
        )
    await mark_round_registry(session, {(org, name)})
    _note_projection(session.sync_session, tally.line)
    return projections.get((org, name))


async def _mark_and_dequeue_batch(
    session: AsyncSession,
    batch: Sequence[tuple[tuple[str, str], _Plan, FamilyProjection | None]],
    tally: _Tally,
) -> None:
    """Refresh counts, mark boards, rewrite totals, and dequeue a batch of already
    projected families once, preserving each family's board mark semantics."""
    from ge_api.services.analyze_parts import SCORE
    from ge_api.services.analyze_rebuild import note_held_scores, request_rebuilds
    from ge_api.services.analyze_stats import mark_family_boards
    from ge_api.services.canonical_task_counts import refresh_canonical_task_counts
    from ge_api.services.leaderboard_totals import store_task_totals
    from ge_api.services.publication_ranking import refresh_publication_run_counts
    from ge_api.services.stored_dataset_rounds import ROUND_PROJECTED

    families = {family for family, _, _ in batch}
    await refresh_publication_run_counts(session, families=families)
    await refresh_canonical_task_counts(session, families=families)

    totals_held: dict[tuple[str, UUID], set[tuple[str, str]]] = {}
    scored_families: set[tuple[str, str]] = set()
    finished_owners: list[tuple[str, UUID]] = []
    other_owners: list[tuple[str, UUID]] = []
    all_causes: dict[tuple[str, UUID], set[str]] = {}
    # Coalesce plain family-wide marks (no ended run) into one read.
    plain_family: list[tuple[tuple[str, str], _Plan]] = []
    for (org, name), plan, projected in batch:
        if plan.marks:
            scored_families.add((org, name))
        if (
            len(batch) > 1
            and plan.marks_family
            and not plan.ended
            and (plan.holds or plan.closed)
        ):
            plain_family.append(((org, name), plan))
            continue
        settled = None
        if (
            projected
            and not projected.moved & ROUND_PROJECTED
            and all(
                row.drain_only and row.queued_at >= REREADS_FLAGGED_AT
                for row in plan.rows
            )
        ):
            settled = [t for t, row in projected.outcomes.items() if row["eligible"]]
        owners: Collection[tuple[str, UUID]] = []
        held: Collection[tuple[str, UUID]] = []
        if plan.holds and plan.going and not plan.marks_family:
            scored = sorted(projected.digests) if projected else []
            held = await mark_family_boards(
                session,
                {(org, name)},
                SCORE,
                [(org, name, scored)],
                jobs=plan.jobs,
                settled=settled,
            )
            note_held_scores(session, held)
        elif plan.holds or plan.closed:
            if plan.marks_family:
                changed_owners = await mark_family_boards(session, {(org, name)})
                ended_owners = await mark_family_boards(
                    session, plan.ended, jobs=plan.finished
                )
                owners = [*changed_owners, *ended_owners]
                for owner in changed_owners:
                    all_causes.setdefault(owner, set()).add(
                        "removal" if plan.removes else "score_data"
                    )
                for owner in ended_owners:
                    all_causes.setdefault(owner, set()).add("run_completion")
            else:
                owners = await mark_family_boards(
                    session,
                    plan.marks,
                    jobs=plan.jobs | plan.finished,
                    settled=settled,
                )
                for owner in owners:
                    all_causes.setdefault(owner, set()).add(
                        "run_completion" if plan.closed else "score_data"
                    )
        if plan.closed:
            finished_owners.extend(owners)
        else:
            other_owners.extend(owners)
        for owner in [*held, *owners]:
            totals_held.setdefault(owner, set()).add((org, name))

    if plain_family:
        plain_set = {family for family, _ in plain_family}
        removal_set = {family for family, plan in plain_family if plan.removes}
        score_set = plain_set - removal_set
        closed_set = {family for family, plan in plain_family if plan.closed}
        plain_owners = await mark_family_boards(session, plain_set)
        owner_items = (
            plain_owners.items()
            if isinstance(plain_owners, dict)
            else [(owner, plain_set) for owner in plain_owners]
        )
        for owner, owner_fams in owner_items:
            matched = set(owner_fams) & plain_set
            effective = matched or plain_set
            totals_held.setdefault(owner, set()).update(effective)
            if effective & closed_set:
                finished_owners.append(owner)
            else:
                other_owners.append(owner)
            if effective & removal_set:
                all_causes.setdefault(owner, set()).add("removal")
            if effective & score_set:
                all_causes.setdefault(owner, set()).add("score_data")

    with _lap(tally.laps, "totals"):
        await store_task_totals(session, totals_held, scored_families)
    if finished_owners:
        request_rebuilds(
            session,
            finished_owners,
            run_finished=True,
            causes={o: all_causes[o] for o in finished_owners if o in all_causes},
        )
    if other_owners:
        request_rebuilds(
            session,
            other_owners,
            run_finished=False,
            causes={o: all_causes[o] for o in other_owners if o in all_causes},
        )
    if not finished_owners and not other_owners:
        request_rebuilds(session, [], run_finished=False, causes=all_causes)
    ids = [row.queue_id for _, plan, _ in batch for row in plan.rows]
    await _dequeue(session, ids)


async def _project_and_mark(
    session: AsyncSession, org: str, name: str, plan: _Plan, tally: _Tally
) -> None:
    """Project one family, mark the boards its decision named, ask for their rebuild
    and dequeue its rows; every lock it needs is held already."""
    projected = await _project_only(session, org, name, plan, tally)
    await _mark_and_dequeue_batch(session, [((org, name), plan, projected)], tally)


async def _mark_skipped(
    session: AsyncSession, skipped: dict[tuple[str, str], list[int]]
) -> int:
    """Dequeue the families `skip_unscored` found with nothing to score and mark their
    boards and datasets once; a failure keeps their rows, returns the count."""
    from ge_api.services.analyze_rebuild import request_rebuilds
    from ge_api.services.analyze_stats import mark_family_boards
    from ge_api.services.canonical_task_counts import refresh_canonical_task_counts
    from ge_api.services.completed_rounds import mark_round_registry
    from ge_api.services.leaderboard_totals import store_task_totals
    from ge_api.services.publication_ranking import refresh_publication_run_counts

    ids = [queue_id for found in skipped.values() for queue_id in found]

    async def work() -> None:
        """Dequeue the rows, then mark the datasets and boards of their families."""
        await _dequeue(session, ids)
        await mark_round_registry(session, set(skipped))
        # Review (#1830, pass these rows' jobs) does not hold: `unscored_families` takes
        # only families whose rows are all job-less task changes and that hold no trial
        # or job, so no account's run is behind this family-wide mark.
        if owners := await mark_family_boards(session, set(skipped)):
            request_rebuilds(session, owners, cause="score_data")
        # A family whose last trial went keeps no totals; a fork's parent refills.
        await store_task_totals(session, owners, set(skipped))
        # Recount after owner locks are taken inside `mark_family_boards`.
        await refresh_publication_run_counts(session, families=set(skipped))
        await refresh_canonical_task_counts(session, families=set(skipped))

    error = await _isolated(session, work)
    if error is not None:
        await _fail(session, ids, "skipped", error)
    return len(skipped) if error is not None else 0


async def _drain(session: AsyncSession, queued: Sequence[Any], tally: _Tally) -> int:
    """`drain`'s work in lock order, each stage taken once for every family: families,
    run turns, owners, then marks and campaigns; returns the failures."""
    laps = tally.laps
    from ge_api.db.session import SETTLED_KEY
    from ge_api.services.analyze_stats import lock_family_owners
    from ge_api.services.campaign_cells import follow_queued_jobs

    # Lock canonical member rows in `"rows"` stage before `"families"` (`lock_families`)
    # so `tasks` statement triggers cannot deadlock with the drain.
    from ge_api.services.canonical_task_counts import lock_canonical_members
    from ge_api.services.comparison_verdicts import follow_comparisons
    from ge_api.services.publication_ranking import lock_publications
    from ge_api.services.run_ends import (
        ask_settled_now,
        run_families,
        settled_runs,
    )

    # Review (STA-1533, hold a settled ask's member rows with no row queued) does not
    # hold: an ask writes board marks and asks only. A commit with an ask alone never
    # comes here: `project_pending` returns, then `ask_settled_on_commit` asks.
    if queued:
        await lock_canonical_members(
            session,
            families={(row.task_org, row.task_name) for row in queued},
            follow_runs=False,
        )

    # A commit that projects here (a removal, or no drain) skips its unscored families
    # too; the drain's own sweep has already dropped them, so this query finds none.
    skipped: dict[tuple[str, str], list[int]] = {}
    with _lap(laps, "skip"):
        queued = await skip_unscored(session, queued, skipped)
    # The skip only try-locked its families, so a commit that skips all blocks on none.
    families = {(row.task_org, row.task_name) for row in queued}
    failed = 0
    # A lock that fails queues its rows for the next change, which this transaction's
    # commit leaves: it cannot lock a family once the marks have begun.
    with _lap(laps, "family_lock"):
        error = await _isolated(session, partial(lock_families, session, families))
    if error:
        ids = [row.queue_id for row in queued]
        await _fail(session, ids, "families", error)
        failed, queued = len(families), []
    else:
        # Lock unlocked surviving rows with SKIP LOCKED before reads so drains never
        # deadlock with writers (e.g. `set_role`) bumping a row before member locks.
        surviving: list[Any] = []

        async def _lock_surviving() -> None:
            """Lock surviving queue rows in `queue_id` order with `SKIP LOCKED`."""
            surviving[:] = await _still_queued(session, queued)

        if lock_error := await _isolated(session, _lock_surviving):
            ids = [row.queue_id for row in queued]
            await _fail(session, ids, "queue_rows", lock_error)
            failed, queued = len(families), []
        else:
            if len(surviving) < len(queued):
                # Re-ask drain in case a skipped row was held by a rolled-back writer.
                request_score_drain(session)
            queued = surviving
    tally.looping = time.monotonic()
    DRAIN_BOARD_TIMING.set(tally.board)
    by_family: dict[tuple[str, str], list[Any]] = {}
    for row in queued:
        by_family.setdefault((row.task_org, row.task_name), []).append(row)
    tally.families = len(by_family)
    plans = {
        family: _Plan(rows, {row.job_id for row in rows if row.job_id})
        for family, rows in sorted(by_family.items())
    }
    # A settled ask another path recorded joins this plan, so its turns and owners are
    # taken here and its marks (`ask_settled_now`) lock nothing new.
    asked = set(session.info.get(SETTLED_KEY) or ())
    asked_runs = await settled_runs(session, asked)
    own = {job for plan in plans.values() for job in plan.jobs}
    planned_runs = await settled_runs(session, own) | asked_runs
    with _lap(laps, "turn_lock"):
        await lock_runs(session, planned_runs)
    errors: dict[tuple[str, str], Exception] = {}
    for family, plan in plans.items():
        if error := await _isolated(
            session, partial(_decide, session, plan, laps, planned_runs)
        ):
            errors[family] = error
    boards = {
        *skipped,
        *(
            mark
            for family, plan in plans.items()
            if family not in errors
            for mark in plan.marks
        ),
        *(await run_families(session, asked_runs)),
    }
    # Review (#2492) does not hold: the owner lock stays outside `_isolated` as on main.
    # It restarts whole and sorted, so it cannot deadlock, and rows stamped here would
    # leave the skipped and asked marks below without their owner locks.
    await lock_family_owners(session, boards)
    # The loop recounts task by task, so two commits could each hold a publication the
    # other needs; after a failure here each recount locks again and stamps its own.
    recounted = session.info.get(PLAN_RECOUNTS, ())
    if len(planned := {*(plans.keys() - errors), *skipped, *recounted}) > 1:
        early = partial(lock_publications, session, planned)
        if error := await _isolated(session, early):
            logger.warning(
                "publication lock failed families=%d type=%s error=%s",
                len(planned),
                type(error).__name__,
                error,
            )
    unmarked = await _mark_skipped(session, skipped) if skipped else 0
    failed += unmarked
    projected = tally.projected
    # A family-wide row (a task change) names no job, so its carries follow by family.
    # Skipped families follow too: a returned fork's carried run sits under the fork.
    changed: set[tuple[str, str]] = set() if unmarked else set(skipped)
    if len(plans) <= 1:
        for (org, name), plan in plans.items():
            ids = [row.queue_id for row in plan.rows]
            error = errors.get((org, name)) or await _isolated(
                session, partial(_project_and_mark, session, org, name, plan, tally)
            )
            if error is None:
                projected |= plan.jobs
                if any(row.job_id is None for row in plan.rows):
                    changed.add((org, name))
                continue
            failed += 1
            await _fail(session, ids, f"{org}/{name}", error)
    else:
        batch: list[tuple[tuple[str, str], _Plan, FamilyProjection | None]] = []
        for (org, name), plan in plans.items():
            ids = [row.queue_id for row in plan.rows]
            if (error := errors.get((org, name))) is not None:
                failed += 1
                await _fail(session, ids, f"{org}/{name}", error)
                continue
            found: list[FamilyProjection | None] = []

            async def _run_proj(
                o: str = org,
                n: str = name,
                p: _Plan = plan,
                out: list[FamilyProjection | None] = found,
            ) -> None:
                """Project one family in its own savepoint before batch post-steps."""
                out[:] = [await _project_only(session, o, n, p, tally)]

            if proj_error := await _isolated(session, _run_proj):
                failed += 1
                await _fail(session, ids, f"{org}/{name}", proj_error)
                continue
            batch.append(((org, name), plan, found[0] if found else None))
        if batch:
            batch_error = await _isolated(
                session, partial(_mark_and_dequeue_batch, session, batch, tally)
            )
            if batch_error is None:
                for (org, name), plan, _ in batch:
                    projected |= plan.jobs
                    if any(row.job_id is None for row in plan.rows):
                        changed.add((org, name))
            else:
                for (org, name), plan, fam_proj in batch:
                    ids = [row.queue_id for row in plan.rows]
                    item_error = await _isolated(
                        session,
                        partial(
                            _mark_and_dequeue_batch,
                            session,
                            [((org, name), plan, fam_proj)],
                            tally,
                        ),
                    )
                    if item_error is None:
                        projected |= plan.jobs
                        if any(row.job_id is None for row in plan.rows):
                            changed.add((org, name))
                        continue
                    failed += 1
                    await _fail(session, ids, f"{org}/{name}", item_error)
    tally.looped = time.monotonic()
    DRAIN_BOARD_TIMING.set(None)
    await ask_settled_now(session)
    # Review finding shown invalid: `repoint_members` is the only caller that reads the
    # deferred pair, and mypy types `project_before_locks`'s tuple at every call site.
    if (held := session.info.get(DEFER_KEY)) is not None:
        held[0].update(projected)
        held[1].update(changed)
        return failed
    with _lap(laps, "campaign"):
        await follow_queued_jobs(session, projected, families=changed)
    with _lap(laps, "comparisons"):
        await follow_comparisons(session, projected)
    return failed


#: The queue row columns a drain reads.
QUEUE_COLUMNS = (
    ScoreRefreshQueue.queue_id,
    ScoreRefreshQueue.task_org,
    ScoreRefreshQueue.task_name,
    ScoreRefreshQueue.job_id,
    ScoreRefreshQueue.queued_by_insert,
    ScoreRefreshQueue.drain_only,
    ScoreRefreshQueue.queued_at,
)


#: Re-reads flag their own rows from here on. Migration e7b30c5d92f1 flagged older rows
#: by time alone, so one may be a changed judge, which shows in no projected row.
REREADS_FLAGGED_AT = datetime(2026, 12, 24, 7, 7, tzinfo=UTC)

#: A row that only re-reads a run's metrics: a trace re-read or first-token times. The
#: access triggers' drain-only rows name no job.
METRIC_REREAD = sa.and_(
    ScoreRefreshQueue.drain_only, ScoreRefreshQueue.job_id.is_not(None)
)


async def _queue_families(
    sessions: async_sessionmaker[AsyncSession], stale: Any
) -> int:
    """Queue each (org, name) family *stale* selects, one per commit, which projects it;
    returns how many."""
    async with sessions() as session:
        families = (await session.execute(stale)).all()
    return await _queue_each(sessions, families)


async def _queue_each(
    sessions: async_sessionmaker[AsyncSession], families: Sequence[Any]
) -> int:
    """Queue each (org, name) of *families*, one per commit; returns how many."""
    for org, name in families:
        # A whole-family row projects inside its commit (`_removes`): one family each.
        async with sessions() as session, session.begin():
            session.add(ScoreRefreshQueue(task_org=org, task_name=name))
    return len(families)


# Review finding (PR 1158, code-only changes leave scores stale) stands as designed: a
# code-version hash was withdrawn by the principal (2026-10-22); after a projector,
# TOOL_CLASSES or registry edit, run `ge-ingest score-projection-check --requeue`.
async def queue_stale_sentinels(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Queue each family whose counted, worked trial graded with a reward map sentinel
    is still stored ungraded, as projected before 2026-11-01; returns how many."""
    # Review (a migration's queue rows drained by the older release mid-deploy): only
    # the new code's start-up pass runs this, and a projected family no longer matches
    # (2 families, 16-83 ms on production, 2026-11-01).
    stale = (
        sa.select(TrialOutcome.task_org, TrialOutcome.task_name)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(TrialReward, TrialReward.trial_id == TrialOutcome.trial_id)
        .where(
            TrialOutcome.ungraded,
            TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
            TrialReward.status == RewardStatus.SCORED,
            TrialReward.value.in_(sorted(sentinel_scores())),
            counted_trial(Trial),
            agent_worked_sql(Trial),
        )
        .distinct()
    )
    return await _queue_families(sessions, stale)


async def queue_refusal_labels(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Queue families whose stored refusal trials still carry a false outcome bit."""
    # Review finding shown invalid: a refusal an older worker projects after this pass
    # keeps its false bit until the family next changes or a worker restarts; catching
    # it sooner needs a recurring scan, which Code rule 10 forbids.
    stale = (
        sa.select(TrialOutcome.task_org, TrialOutcome.task_name)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .where(
            TrialOutcome.refusal.is_(False),
            Trial.harbor_payload[SCORE_REASON_KEY].astext == REFUSAL,
        )
        .distinct()
    )
    return await _queue_families(sessions, stale)


async def queue_failure_classes(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Queue each family whose stored failure classes predate `class_of_failure`, so its
    projection corrects them and marks its boards; returns how many."""
    # Read-only on production (2026-12-22): 1,530 of 1,996 failures, 469 families; a
    # re-projected family no longer matches, so each is queued once.
    async with sessions() as session:
        families = await misclassed_families(session)
    return await _queue_each(sessions, families)


async def queue_unstarted_receipts(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Queue each family whose stored usage still lists an earlier execution that never
    started its agent, as projected before 2026-11-02; returns how many."""
    # Read-only on production (2026-11-02): 28 families, 59 receipts, 0.32-0.96 s; a
    # re-projected family no longer matches, so each is queued once.
    receipts = (
        sa.func.jsonb_array_elements(TrialOutcome.usage["usage_receipts"])
        .table_valued(sa.column("value", JSONB))
        .lateral("stored_usage_receipt")
    )
    receipt = sa.orm.aliased(Trial, name="stored_receipt_trial")
    stale = (
        sa.select(TrialOutcome.task_org, TrialOutcome.task_name)
        .select_from(TrialOutcome)
        .join(receipts, sa.true())
        .join(
            receipt,
            receipt.trial_id
            == receipts.c.value["receipt_trial_id"].astext.cast(sa.Uuid),
        )
        .where(receipt.trial_id != TrialOutcome.trial_id, ~agent_spent_sql(receipt))
        .distinct()
    )
    return await _queue_families(sessions, stale)


def counted_retained() -> Any:
    """Each outcome's retained columns as the projector stores them from its run's
    counted receipt alone (`retained_metric_columns`), read from the stored usage."""
    root = sa.orm.aliased(TrialOutcome, name="retained_root")
    receipt = (
        sa.func.jsonb_array_elements(root.usage["usage_receipts"])
        .table_valued(sa.column("value", JSONB))
        .lateral("retained_receipt")
    )
    counted = (
        sa.select(
            TrialOutcome.trial_id.label("outcome_id"),
            receipt.c.value["retained_metrics"].label("retained_metrics"),
            receipt.c.value["source_cost_usd"].astext.label("cost_usd"),
        )
        .select_from(TrialOutcome)
        .join(root, root.trial_id == TrialOutcome.root_trial_id)
        .join(receipt, sa.true())
        .where(
            sa.func.jsonb_typeof(root.usage["usage_receipts"]) == "array",
            receipt.c.value["receipt_trial_id"].astext
            == sa.cast(root.trial_id, sa.Text),
        )
        .cte("retained_counted_receipt")
    )
    return (
        sa.select(counted.c.outcome_id, *retained_metric_columns(counted))
        .group_by(counted.c.outcome_id)
        .subquery("retained_expected")
    )


def _lineage_retained_stale() -> Any:
    """Families with an outcome whose run has any other receipt (an earlier attempt, or
    a started launch with no trial) and whose stored retained columns differ."""
    expected = counted_retained()
    root = sa.orm.aliased(TrialOutcome, name="retained_lineage_root")
    receipt = (
        sa.func.jsonb_array_elements(root.usage["usage_receipts"])
        .table_valued(sa.column("value", JSONB))
        .lateral("retained_earlier_receipt")
    )
    earlier = (
        sa.select(sa.literal(1))
        .select_from(receipt)
        .where(
            receipt.c.value["receipt_trial_id"].astext.is_distinct_from(
                sa.cast(root.trial_id, sa.Text)
            )
        )
        .exists()
    )
    stored = [
        getattr(TrialOutcome, column.key)
        for column in expected.c
        if column.key != "outcome_id"
    ]
    return (
        sa.select(TrialOutcome.task_org, TrialOutcome.task_name)
        .join(expected, expected.c.outcome_id == TrialOutcome.trial_id)
        .join(root, root.trial_id == TrialOutcome.root_trial_id)
        .where(
            sa.func.num_nonnulls(*stored) > 0,
            earlier,
            sa.or_(
                *(column.is_distinct_from(expected.c[column.key]) for column in stored)
            ),
        )
        .distinct()
    )


async def queue_lineage_retained(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Queue each family whose stored retained usage still sums a run's earlier
    attempts, as projected before 2026-11-03; returns how many."""
    # Read-only on production (2026-11-03): 70 families, 0.7 s; no stored outcome whose
    # run has no other receipt differs, so a re-projected family no longer matches.
    return await _queue_families(sessions, _lineage_retained_stale())


async def queue_missing_ttft(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark families whose projected trials have unrecorded first-token values."""
    measured = sa.exists(
        sa.select(1).where(
            GatewayCallRecord.job_id == sa.cast(JobGatewayRoute.job_id, sa.Text),
            GatewayCallRecord.model.in_(
                (JobGatewayRoute.model, JobGatewayRoute.deployment_alias)
            ),
            sa.text(TTFT_CALL_PREDICATE),
            GatewayCallRecord.first_token_at >= GatewayCallRecord.started_at,
        )
    )
    metric_count = (
        sa.select(sa.func.count())
        .select_from(TrialMetricValue)
        .where(
            TrialMetricValue.trial_id == TrialOutcome.trial_id,
            TrialMetricValue.metric_key.in_(TTFT_METRIC_KEYS),
        )
        .scalar_subquery()
    )
    async with sessions() as session, session.begin():
        candidates = (
            await session.execute(
                sa.select(
                    TrialOutcome.trial_id,
                    TrialOutcome.job_id,
                    TrialOutcome.task_org,
                    TrialOutcome.task_name,
                )
                .join(JobGatewayRoute, JobGatewayRoute.job_id == TrialOutcome.job_id)
                .where(measured, metric_count < len(TTFT_METRIC_KEYS))
            )
        ).all()
        if not candidates:
            return 0
        placed = await trial_ttft(session, {r.job_id for r in candidates})
        scopes = {
            (r.task_org, r.task_name, r.job_id)
            for r in candidates
            if r.trial_id in placed
        }
        session.info[STARTUP_DEFER_KEY] = True
        session.add_all(
            ScoreRefreshQueue(
                task_org=org,
                task_name=name,
                job_id=job,
                queued_by_insert=True,
                drain_only=True,
            )
            for org, name, job in sorted(scopes)
        )
        return len(scopes)


def _nonpublic_published_benchmarks() -> sa.Select[tuple[UUID]]:
    """Live published benchmark ids whose stored rows still hold a non-public group,
    trial, or non-trial task (3b keeps direct-slot trial tasks)."""
    from ge_api.db.tables import (
        AnalyzeGroupStats,
        AnalyzeJudgeStats,
        AnalyzeModelStats,
        CustomBenchmark,
        LeaderboardTaskTotals,
        RunGroup,
        StoredBenchmarkRounds,
    )
    from ge_api.services.benchmark_access import (
        private_group,
        ran_a_draft,
        shared_job_exists,
        unapproved_group,
    )
    from ge_api.services.task_access import public_benchmark, public_task
    from ge_api.services.visibility import (
        public_task_trial_clause,
        trial_evidence_allowed,
    )

    live = (
        sa.select(CustomBenchmark.benchmark_id)
        .where(public_benchmark())
        .cte("live_pub_benchmarks")
    )
    page_tables = (AnalyzeGroupStats, AnalyzeModelStats, StoredBenchmarkRounds)
    stored_groups = sa.union(
        sa.select(
            LeaderboardTaskTotals.owner_id.label("benchmark_id"),
            LeaderboardTaskTotals.round_pool.label("gid"),
        )
        .join(live, live.c.benchmark_id == LeaderboardTaskTotals.owner_id)
        .where(
            LeaderboardTaskTotals.owner_kind == "benchmark",
            LeaderboardTaskTotals.creator == "",
        ),
        sa.select(
            AnalyzeJudgeStats.benchmark_id.label("benchmark_id"),
            sa.cast(sa.func.unnest(AnalyzeJudgeStats.run_group_ids), sa.Text).label(
                "gid"
            ),
        ).join(live, live.c.benchmark_id == AnalyzeJudgeStats.benchmark_id),
        *(
            sa.select(
                table.benchmark_id.label("benchmark_id"),
                sa.cast(
                    sa.func.unnest(
                        sa.func.array_cat(
                            table.run_group_ids,
                            sa.func.coalesce(table.named_run_group_ids, uuid_array(())),
                        )
                    ),
                    sa.Text,
                ).label("gid"),
            ).join(live, live.c.benchmark_id == table.benchmark_id)
            for table in page_tables
        ),
    ).cte("stored_pub_groups")
    group_id = sa.cast(RunGroup.group_id, sa.Text)
    bad_group_ids = (
        sa.select(group_id.label("gid"))
        .where(
            group_id.in_(sa.select(stored_groups.c.gid)),
            sa.or_(private_group(), unapproved_group()),
        )
        .subquery("bad_pub_groups")
    )
    bad_groups = sa.select(stored_groups.c.benchmark_id).join(
        bad_group_ids, bad_group_ids.c.gid == stored_groups.c.gid
    )
    stored_trials = sa.union(
        sa.select(
            LeaderboardTaskTotals.owner_id.label("benchmark_id"),
            sa.func.unnest(LeaderboardTaskTotals.trial_ids).label("tid"),
        )
        .join(live, live.c.benchmark_id == LeaderboardTaskTotals.owner_id)
        .where(
            LeaderboardTaskTotals.owner_kind == "benchmark",
            LeaderboardTaskTotals.creator == "",
        ),
        sa.select(
            LeaderboardTaskTotals.owner_id.label("benchmark_id"),
            sa.func.unnest(LeaderboardTaskTotals.root_trial_ids).label("tid"),
        )
        .join(live, live.c.benchmark_id == LeaderboardTaskTotals.owner_id)
        .where(
            LeaderboardTaskTotals.owner_kind == "benchmark",
            LeaderboardTaskTotals.creator == "",
        ),
        sa.select(
            AnalyzeJudgeStats.benchmark_id.label("benchmark_id"),
            sa.func.unnest(AnalyzeJudgeStats.trial_ids).label("tid"),
        ).join(live, live.c.benchmark_id == AnalyzeJudgeStats.benchmark_id),
        *(
            sa.select(
                table.benchmark_id.label("benchmark_id"),
                sa.func.unnest(
                    sa.func.array_cat(
                        table.trial_ids,
                        sa.func.coalesce(table.page_trial_ids, uuid_array(())),
                    )
                ).label("tid"),
            ).join(live, live.c.benchmark_id == table.benchmark_id)
            for table in page_tables
        ),
    ).cte("stored_pub_trials")
    cand = sa.orm.aliased(Trial, name="stored_pub_cand")
    candidates = (
        sa.select(cand.job_id)
        .where(
            cand.trial_id.in_(sa.select(stored_trials.c.tid)), cand.job_id.is_not(None)
        )
        .distinct()
    )
    readable = sa.and_(
        trial_evidence_allowed(None),
        ~ran_a_draft(Trial.job_id),
        sa.or_(
            public_task_trial_clause(),
            shared_job_exists(None, Trial.job_id, candidates, benchmark_id=sa.null()),
        ),
    )
    bad_trial_ids = (
        sa.select(Trial.trial_id)
        .where(Trial.trial_id.in_(sa.select(stored_trials.c.tid)), ~readable)
        .subquery("bad_pub_trials")
    )
    bad_trials = sa.select(stored_trials.c.benchmark_id).join(
        bad_trial_ids, bad_trial_ids.c.trial_id == stored_trials.c.tid
    )
    tr = sa.orm.aliased(Trial, name="kept_pub_trial")
    bad_tasks = [
        sa.select(table.benchmark_id)
        .join(live, live.c.benchmark_id == table.benchmark_id)
        .where(
            table.task_ids.is_not(None),
            sa.exists()
            .where(
                Task.task_id == sa.any_(table.task_ids),
                ~public_task(),
                ~sa.exists()
                .where(
                    tr.trial_id
                    == sa.any_(sa.func.coalesce(table.page_trial_ids, table.trial_ids)),
                    tr.task_id == Task.task_id,
                )
                .correlate(table, Task),
            )
            .correlate(table),
        )
        for table in page_tables
    ]
    stale = sa.union(bad_groups, bad_trials, *bad_tasks).subquery(
        "stale_pub_benchmarks"
    )
    return sa.select(stale.c.benchmark_id).order_by(stale.c.benchmark_id)


async def queue_published_nonpublic_benchmarks(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Queue and mark live published benchmarks whose stored rows still hold
    non-public evidence so they rebuild once in the signed-in stranger's scope."""
    from ge_api.services.analyze_stats import mark_publication_scope_boards
    from ge_api.services.canonical_task_counts import queue_benchmark_families

    async with sessions() as session:
        stale_ids = list(await session.scalars(_nonpublic_published_benchmarks()))
    queued = 0
    for benchmark_id in stale_ids:
        async with sessions() as session:
            try:
                async with session.begin():
                    session.info[STARTUP_DEFER_KEY] = True
                    await queue_benchmark_families(session, benchmark_id)
            finally:
                session.info.pop(STARTUP_DEFER_KEY, None)
        # Review (T49): page ids hash coverage; a changed id returns Building.
        # A rebuild clears only its seen digest (leaderboard_model_refresh.py:441-463).
        await _project_families(sessions, retry_failed=True)
        # Mark in a second commit so inline drain never takes `rows` after `marks`.
        async with sessions() as session, session.begin():
            await mark_publication_scope_boards(session, benchmark_id)
        queued += 1
    _drain_line.info("queued published non-public benchmarks benchmarks=%d", queued)
    return queued


async def project_queued(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Repair what is stored, then project the queue, whose hours outlast a release;
    a failed half is logged, retries alone and is raised once both ran."""
    done = 0
    failure: Exception | None = None
    try:
        await _repair_stored(sessions)
    except Exception as exc:
        # Logged here: a release may cancel the queue half before the raise below.
        logger.warning("%s failed type=%s", REPAIR_STORED, type(exc).__name__)
        # Review finding (local review, arm this once the queue half ends) does not
        # hold: a score drain already ran beside these repairs in 5 of 61 passes (20
        # to 24 December 2026), in one lock order, and that wait is what this avoids.
        retry_beside(partial(_repair_stored, sessions), REPAIR_STORED, REPAIR_STORED)
        failure = exc
    try:
        done = await _project_queued(sessions)
    except Exception as exc:
        logger.warning("%s failed type=%s", PROJECT_QUEUED, type(exc).__name__)
        retry_beside(partial(_project_queued, sessions), PROJECT_QUEUED, PROJECT_QUEUED)
        failure = failure or exc
    if failure is not None:
        raise failure
    return done


async def _project_queued(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Queue the families start-up checks find stale, then project the queue."""
    with startup_pass(_drain_line, "queue_stale_sentinels"):
        sentinels = await queue_stale_sentinels(sessions)
    logger.info("queued stale sentinel families families=%d", sentinels)
    with startup_pass(_drain_line, "queue_unstarted_receipts"):
        unstarted = await queue_unstarted_receipts(sessions)
    logger.info("queued unstarted receipt families families=%d", unstarted)
    with startup_pass(_drain_line, "queue_refusal_labels"):
        refusals = await queue_refusal_labels(sessions)
    logger.info("queued refusal label families families=%d", refusals)
    with startup_pass(_drain_line, "queue_failure_classes"):
        misclassed = await queue_failure_classes(sessions)
    logger.info("queued failure class families families=%d", misclassed)
    with startup_pass(_drain_line, "queue_lineage_retained"):
        retained = await queue_lineage_retained(sessions)
    logger.info("queued lineage retained families families=%d", retained)
    with startup_pass(_drain_line, "queue_missing_ttft"):
        await queue_missing_ttft(sessions)
    with startup_pass(_drain_line, "queue_published_nonpublic_benchmarks"):
        await queue_published_nonpublic_benchmarks(sessions)
    with startup_pass(_drain_line, "_project_families"):
        return await _project_families(sessions, retry_failed=True)


async def _repair_stored(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Store or mark once what older code left out of boards, counts and totals; the
    queue's drain corrects what these read of a family still waiting in it."""
    # Fill missing inputs from stored outcomes before a repair or queued score
    # requests a rebuild that reads them.
    with startup_pass(_drain_line, "backfill_stored_inputs"):
        await backfill_stored_inputs(sessions)
    # Every dataset with tasks is marked once for the round registry: a change an older
    # process wrote queued its family but marked no dataset, and this pass recovers it.
    # Review: "each restart re-registers every dataset" was shown invalid: marks of
    # workers starting together coalesce into one pass, replacing twelve passes an hour.
    from ge_api.services.canonical_task_counts import (
        refresh_all_canonical_task_counts,
    )
    from ge_api.services.completed_rounds import mark_every_round_registry
    from ge_api.services.publication_ranking import (
        reconcile_publication_current_flags,
        refresh_all_publication_run_counts,
    )

    with startup_pass(_drain_line, "mark_every_round_registry"):
        async with sessions() as session:
            await mark_every_round_registry(session)
            await session.commit()
    await refresh_all_publication_run_counts(sessions)
    await refresh_all_canonical_task_counts(sessions)
    await reconcile_publication_current_flags(sessions)
    # Boards stored before pages, pages stored before attempt times or roundless usage,
    # and setups saved before they were stored are each marked once, no score change.
    from ge_api.services.analyze_stats import (
        backfill_dataset_headers,
        backfill_stored_pages,
        mark_roundless_pages,
        mark_untimed_pages,
    )
    from ge_api.services.leaderboard_model_refresh import backfill_model_setups

    with startup_pass(_drain_line, "backfill_dataset_headers"):
        await backfill_dataset_headers(sessions)
    with startup_pass(_drain_line, "backfill_stored_pages"):
        backfilled = await backfill_stored_pages(sessions)
    with startup_pass(_drain_line, "mark_untimed_pages"):
        untimed = await mark_untimed_pages(sessions)
    with startup_pass(_drain_line, "mark_roundless_pages"):
        roundless = await mark_roundless_pages(sessions)
    with startup_pass(_drain_line, "backfill_model_setups"):
        setups = await backfill_model_setups(sessions)
    logger.info(
        "backfilled stored pages pages=%d untimed=%d roundless=%d setups=%d",
        backfilled,
        untimed,
        roundless,
        setups,
    )
    # Pages stored before a row field the build now writes are rebuilt with it, once.
    from ge_api.services.analyze_stats import mark_pages_missing_row_fields

    with startup_pass(_drain_line, "mark_pages_missing_row_fields"):
        rows = await mark_pages_missing_row_fields(sessions)
    logger.info("marked pages missing row fields pages=%d", rows)
    # Boards stored before a section the build now writes are rebuilt with it, once.
    from ge_api.services.analyze_stats import backfill_board_sections

    with startup_pass(_drain_line, "backfill_board_sections"):
        sections = await backfill_board_sections(sessions)
    logger.info("backfilled board sections marked=%d", sections)
    # Owners with boards and no totals (stored before totals kept each attempt, or not
    # drained since) are stored whole once, each under its owner lock (STA-136).
    from ge_api.services.leaderboard_totals import backfill_task_totals

    with startup_pass(_drain_line, "backfill_task_totals"):
        await backfill_task_totals(sessions)
    # Non-legacy benchmark pages stored before STA-1554 missing an owner regrade
    # task id are asked for a recount pass once after totals are in place.
    from ge_api.services.analyze_stats import ask_regrade_coverage_rebuilds

    with startup_pass(_drain_line, "ask_regrade_coverage_rebuilds"):
        await ask_regrade_coverage_rebuilds(sessions)
    # Each benchmark's readers' answer not covered is stored whole, after its owner.
    from ge_api.services.benchmark_reader_totals import backfill_reader_totals

    # Review finding (local review, start-pass tests reach this unpatched) does not
    # hold: every test that runs `project_queued` patches `backfill_reader_totals`.
    with startup_pass(_drain_line, "backfill_reader_totals"):
        await backfill_reader_totals(sessions)


async def drain_queued(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Project the changes waiting in the queue, leaving failed rows for their family's
    next change; returns families done."""
    return await _project_families(sessions, retry_failed=False)


async def queue_waits(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """Whether a change waits in the queue, its projection not yet tried."""
    async with sessions() as session:
        return bool(
            await session.scalar(
                sa.select(sa.exists().where(ScoreRefreshQueue.failed_at.is_(None)))
            )
        )


async def _waiting_families_page(
    session: AsyncSession,
    *,
    retry_failed: bool,
    after: tuple[str, str] | None,
    up_to: int,
) -> list[tuple[str, str]]:
    """Next `SWEEP_FAMILIES` distinct queued families after *after* with
    `queue_id <= up_to`, by keyset."""
    stmt = (
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
        .distinct()
        .where(ScoreRefreshQueue.queue_id <= up_to)
    )
    if not retry_failed:
        stmt = stmt.where(ScoreRefreshQueue.failed_at.is_(None))
    if after is not None:
        stmt = stmt.where(
            sa.tuple_(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name) > after
        )
    stmt = stmt.order_by(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name).limit(
        SWEEP_FAMILIES
    )
    return [(org, name) for org, name in (await session.execute(stmt)).all()]


async def _next_family(
    session: AsyncSession, *, retry_failed: bool, up_to: int, left: Sequence[int]
) -> tuple[str, str] | None:
    """The family of the oldest waiting change, else of the oldest `METRIC_REREAD` with
    `queue_id <= up_to`; rows in *left* had their turn in this pass."""
    # Review findings (each choice reads the whole queue; *left* grows with each failed
    # row) do not hold as a delay: with every row failing a choice went from 3 to 5 ms
    # at 3,300 rows and from 27 to 84 ms at 100,000 (2026-12-24, the array is hashed);
    # a family took 38 s at the median to project, and 42 ms to fail at its first read.
    stmt = (
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
        .where(
            # Review finding (new changes can keep a pass from its re-reads) does not
            # hold: the busiest hour's 247 families took 13 minutes, the busiest day's
            # 521 fill 78% of a day at a re-read's 129 s each (2026-12-13 to 24). With
            # *up_to* on every row, a new change would wait behind those re-reads.
            sa.or_(sa.not_(METRIC_REREAD), ScoreRefreshQueue.queue_id <= up_to),
            ScoreRefreshQueue.queue_id
            != sa.all_(sa.literal(list(left), sa.ARRAY(sa.BigInteger))),
        )
        .order_by(METRIC_REREAD, ScoreRefreshQueue.queue_id)
        .limit(1)
    )
    if not retry_failed:
        stmt = stmt.where(ScoreRefreshQueue.failed_at.is_(None))
    row = (await session.execute(stmt)).first()
    return None if row is None else (row.task_org, row.task_name)


async def _project_families(
    sessions: async_sessionmaker[AsyncSession], *, retry_failed: bool
) -> int:
    """Project queued families one per commit, people's changes before metric re-reads
    and oldest first, marking the boards each changes; returns families done."""
    # Bound the re-reads to the starting queue_id high-water mark so a long re-read
    # cannot keep one pass going.
    async with sessions() as session:
        high_water = await session.scalar(
            sa.select(sa.func.max(ScoreRefreshQueue.queue_id))
        )
    if high_water is None:
        return 0
    # Sweep unscored families in `SWEEP_FAMILIES` keyset pages so neither memory nor
    # per-commit advisory locks grow with total queue depth.
    cursor: tuple[str, str] | None = None
    while True:
        async with sessions() as session:
            page = await _waiting_families_page(
                session, retry_failed=retry_failed, after=cursor, up_to=high_water
            )
            if not page:
                break
            cursor = page[-1]
            held = (
                await session.execute(
                    sa.select(*QUEUE_COLUMNS).where(
                        in_arrays(
                            (ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name),
                            text_array(org for org, _ in page),
                            text_array(name for _, name in page),
                        )
                    )
                )
            ).all()
            if held and len(await skip_unscored(session, held)) < len(held):
                await session.commit()
        if len(page) < SWEEP_FAMILIES:
            break
    total = 0
    failed = 0
    # Rows that failed or that a writer held: the pass takes each row once.
    left: list[int] = []
    while True:
        # Chosen again after each family, so a change queued meanwhile is next.
        async with sessions() as session, session.begin():
            family = await _next_family(
                session, retry_failed=retry_failed, up_to=high_water, left=left
            )
            if family is None:
                break
            org, name = family
            queued = (
                await session.execute(
                    sa.select(*QUEUE_COLUMNS).where(
                        ScoreRefreshQueue.task_org == org,
                        ScoreRefreshQueue.task_name == name,
                    )
                )
            ).all()
            failed += await drain(session, queued)
            left += await session.scalars(
                sa.select(ScoreRefreshQueue.queue_id).where(
                    ScoreRefreshQueue.queue_id.in_([row.queue_id for row in queued])
                )
            )
        total += 1
    logger.info("projected queued scores families=%d failed=%d", total - failed, failed)
    return total - failed


# A queue row outlives its commit for the drain, a failed projection (stale, retried
# by the family's next change), or a migration or older release (`project_queued`).
def project_on_commit(sync_session: Session) -> None:
    """`before_commit` listener: project an async session's queued changes inside the
    transaction about to commit; a savepoint release fires it too and is skipped."""
    session = async_session(sync_session)
    if session is None or sync_session.in_nested_transaction():
        return
    await_only(project_pending(session))


def _compare(
    table: str,
    fields: Sequence[str],
    stored: dict[Any, dict[str, Any]],
    expected: dict[Any, dict[str, Any]],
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


async def harbor_run_families(session: AsyncSession) -> list[tuple[str, str]]:
    """Every family with a Harbor run job or trial, in name order."""
    by_job = sa.select(Task.org, Task.name).join(
        JobSubmission, JobSubmission.task_id == Task.task_id
    )
    by_trial = (
        sa.select(Task.org, Task.name)
        .join(Trial, Trial.task_id == Task.task_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
    )
    union = sa.union(
        by_job.where(JobSubmission.kind == HARBOR_RUN_KIND),
        by_trial.where(JobSubmission.kind == HARBOR_RUN_KIND),
    ).subquery()
    rows = await session.execute(sa.select(union).order_by(*union.c))
    return [(org, name) for org, name in rows.all()]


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
        families = await harbor_run_families(session)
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
                    TrialGrade.grade_trial_id
                    == sa.any_(uuid_array([*outcomes, *expected.outcomes]))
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
        value_rows = {
            f"{row.trial_id}:{row.metric_key}": {
                field: getattr(row, field) for field in VALUE_FIELDS
            }
            for row in await session.scalars(
                sa.select(TrialMetricValue).where(
                    TrialMetricValue.trial_id
                    == sa.any_(uuid_array([*outcomes, *expected.outcomes]))
                )
            )
        }
        differences += _compare(
            "trial_outcomes", OUTCOME_FIELDS, outcomes, expected.outcomes
        )
        differences += _compare(
            "trial_metric_values",
            VALUE_FIELDS,
            value_rows,
            {
                f"{trial_id}:{key}": row
                for (trial_id, key), row in expected.metric_values.items()
            },
        )
        differences += _compare(
            "trial_grades", GRADE_FIELDS, grade_rows, expected.grades
        )
        differences += _compare("job_outcomes", JOB_FIELDS, job_rows, expected.jobs)
    return differences, skipped


async def families_with_runs(
    session: AsyncSession, families: Sequence[tuple[str, str]] | None = None
) -> list[tuple[str, str]]:
    """The given families, or every family with a run when none are given."""
    tasks = sa.select(Task.org, Task.name).distinct()
    if families is not None:
        tasks = tasks.where(sa.tuple_(Task.org, Task.name).in_(families))
    else:
        tasks = tasks.where(
            Task.task_id.in_(sa.select(Trial.task_id))
            | Task.task_id.in_(
                sa.select(JobSubmission.task_id).where(
                    JobSubmission.kind == HARBOR_RUN_KIND
                )
            )
        )
    return [(org, name) for org, name in (await session.execute(tasks)).all()]


async def requeue_families(
    session: AsyncSession, families: Sequence[tuple[str, str]]
) -> int:
    """Queue whole *families* for re-projection after a `TOOL_CLASSES` or registry
    edit, which changes no source row; the commit projects them, one family a commit."""
    if families:
        await session.execute(
            sa.insert(ScoreRefreshQueue),
            [{"task_org": org, "task_name": name} for org, name in families],
        )
    return len(families)


async def unknown_tool_names(
    session: AsyncSession, families: Sequence[tuple[str, str]] | None = None
) -> list[tuple[str, str, int]]:
    """Tool names stored traces counted that no `TOOL_CLASSES` row names, as
    (harness, tool, trials), so a new harness shows up as a data gap."""
    tools = (
        "COALESCE(NULLIF(p.document->'inner_tools', '{}'::jsonb), p.document->'tools')"
    )
    rows = await session.execute(
        sa.text(
            f"""
SELECT tr.agent_name AS harness, k.name AS name, count(DISTINCT p.trial_id) AS trials
FROM trial_metric_projections p
JOIN trials tr ON tr.trial_id = p.trial_id
JOIN tasks t ON t.task_id = tr.task_id
CROSS JOIN LATERAL jsonb_object_keys(
 CASE WHEN jsonb_typeof({tools}) = 'object' THEN {tools} END) AS k(name)
WHERE CAST(:all AS boolean) OR (t.org, t.name) IN (
 SELECT * FROM unnest(CAST(:orgs AS text[]), CAST(:names AS text[])))
GROUP BY 1, 2 ORDER BY 1, 2
"""
        ),
        {
            "all": families is None,
            "orgs": [org for org, _name in families or ()],
            "names": [name for _org, name in families or ()],
        },
    )
    return [
        (row.harness, row.name, row.trials)
        for row in rows
        if (row.harness, row.name) not in TOOL_CLASSES
    ]
