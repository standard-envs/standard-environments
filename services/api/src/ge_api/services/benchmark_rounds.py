"""A custom benchmark's rounds side by side: each run group over it is a round, each
evaluation config a column, each task (by `org/name`) a row, best marked."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    RunGroupTask,
    Task,
    Trial,
    TrialReward,
)
from ge_api.schemas import (
    BenchmarkRoundCellRead,
    BenchmarkRoundColumnRead,
    BenchmarkRoundRead,
    BenchmarkRoundsRead,
    BenchmarkRoundTaskRead,
    JudgeSelectorsRead,
)
from ge_api.services.custom_benchmarks import load_owned
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_group_reruns import unsettled_groups
from ge_api.services.trial_policy import authoritative_trial
from ge_core.ports.identity import Principal

#: Rounds one read lines up, newest first.
MAX_ROUNDS = 20
#: Task rows one round returns, in run order; its column means still cover every task.
MAX_ROUND_TASKS = 200


async def benchmark_rounds(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    limit: int = MAX_ROUNDS,
) -> BenchmarkRoundsRead:
    """The newest *limit* run groups over the caller's benchmark that the caller may
    read, each config's cells and means aggregated in SQL, its task rows capped."""
    await load_owned(session, principal, benchmark_id)
    visible = (
        sa.true() if principal.is_admin else RunGroup.submitted_by == principal.user_id
    )
    groups = list(
        await session.scalars(
            sa.select(RunGroup)
            .where(RunGroup.custom_benchmark_id == benchmark_id, visible)
            .order_by(RunGroup.created_at.desc(), RunGroup.group_id)
            .limit(limit)
        )
    )
    group_ids = [group.group_id for group in groups]
    ranked = _ranked(group_ids)
    tasks: dict[UUID, list[BenchmarkRoundTaskRead]] = defaultdict(list)
    totals: dict[UUID, int] = {}
    for group_id, task_id, org, name, version, digest, total in await session.execute(
        sa.select(
            ranked.c.group_id,
            Task.task_id,
            Task.org,
            Task.name,
            Task.version,
            Task.digest,
            ranked.c.total,
        )
        .join(Task, Task.task_id == ranked.c.task_id)
        .where(ranked.c.position <= MAX_ROUND_TASKS)
        .order_by(ranked.c.group_id, ranked.c.position)
    ):
        totals[group_id] = total
        tasks[group_id].append(
            BenchmarkRoundTaskRead(
                key=f"{org}/{name}", task_id=task_id, version=version, digest=digest
            )
        )
    cells = _cells(group_ids)
    # Only each round's own listed tasks' cells leave the database.
    shown: dict[UUID, list[Any]] = defaultdict(list)
    for row in await session.execute(
        sa.select(cells)
        .join(
            ranked,
            sa.and_(
                ranked.c.group_id == cells.c.group_id,
                ranked.c.task_id == cells.c.task_id,
            ),
        )
        .where(ranked.c.position <= MAX_ROUND_TASKS)
    ):
        shown[row.group_id].append(row)
    # A column's mean and scored-task count span every task, summed where they live.
    summaries: dict[UUID, dict[str, tuple[float, int]]] = defaultdict(dict)
    for group_id, digest, mean, scored in await session.execute(
        sa.select(
            cells.c.group_id,
            cells.c.config_digest,
            sa.func.avg(cells.c.mean_reward),
            sa.func.count(cells.c.mean_reward),
        ).group_by(cells.c.group_id, cells.c.config_digest)
    ):
        if scored:
            summaries[group_id][digest] = (float(mean), scored)
    configs: dict[UUID, dict[str, list[dict[str, Any]]]] = defaultdict(dict)
    for group_id, digest, config in await session.execute(_configs(group_ids)):
        configs[group_id].setdefault(digest, []).append(config or {})
    running = await unsettled_groups(session, group_ids)
    return BenchmarkRoundsRead(
        benchmark_id=benchmark_id,
        rounds=[
            _round(
                group,
                group.group_id in running,
                tasks[group.group_id],
                totals.get(group.group_id, 0),
                configs[group.group_id],
                shown[group.group_id],
                summaries[group.group_id],
            )
            for group in groups
        ],
    )


def _ranked(group_ids: list[UUID]) -> sa.Subquery:
    """Each group's tasks with their place in run order and the group's task total."""
    return (
        sa.select(
            RunGroupTask.group_id,
            RunGroupTask.task_id,
            sa.func.row_number()
            .over(partition_by=RunGroupTask.group_id, order_by=RunGroupTask.ordinal)
            .label("position"),
            sa.func.count().over(partition_by=RunGroupTask.group_id).label("total"),
        )
        .where(RunGroupTask.group_id.in_(group_ids))
        .subquery()
    )


def current_jobs(group_ids: list[UUID]) -> sa.Subquery:
    """Each group's current jobs, once each: one job runs every slot of its task, so
    trials joined to slots would multiply by the slots before any dedupe."""
    current = RunGroupAttemptCurrentExecution
    return (
        sa.select(RunGroupAttemptSlot.group_id, current.job_id)
        .join(current, current.slot_id == RunGroupAttemptSlot.slot_id)
        .where(RunGroupAttemptSlot.group_id.in_(group_ids))
        .distinct()
        .subquery("current_jobs")
    )


def _trials(group_ids: list[UUID]) -> sa.Subquery:
    """Each authoritative trial of a group's current executions, a regrade of one
    included, with its reward as `pick_reward` reads it: primary, else highest."""
    reward = (
        sa.select(
            TrialReward.trial_id,
            sa.func.coalesce(
                sa.func.max(TrialReward.value).filter(
                    TrialReward.dimension == PREFERRED_REWARD_DIMENSION
                ),
                sa.func.max(TrialReward.value),
            ).label("reward"),
        )
        .group_by(TrialReward.trial_id)
        .subquery()
    )
    jobs = current_jobs(group_ids)
    regrade, origin = sa.orm.aliased(JobSubmission), sa.orm.aliased(Trial)

    def ran(joined: sa.Select[Any]) -> sa.Select[Any]:
        """*joined*'s trials that count, limited to the tasks their group ran."""
        return (
            # Only the tasks the group ran, so a stray trial never makes a row.
            joined.join(
                RunGroupTask,
                sa.and_(
                    RunGroupTask.group_id == jobs.c.group_id,
                    RunGroupTask.task_id == Trial.task_id,
                ),
            )
            .outerjoin(reward, reward.c.trial_id == Trial.trial_id)
            .where(
                Trial.evaluation_config_digest.is_not(None),
                authoritative_trial(Trial),
            )
        )

    columns = (
        jobs.c.group_id,
        Trial.trial_id,
        Trial.task_id,
        Trial.evaluation_config_digest.label("config_digest"),
        reward.c.reward,
    )
    executed = sa.select(*columns).select_from(jobs)
    # A trial regraded on its own keeps its slot's job; its replacement's job is
    # reached through the trial it regrades, or the cell would lose its score.
    regraded = (
        executed.join(origin, origin.job_id == jobs.c.job_id)
        .join(regrade, regrade.retry_of_trial_id == origin.trial_id)
        .join(Trial, Trial.job_id == regrade.job_id)
    )
    return sa.union(
        ran(executed.join(Trial, Trial.job_id == jobs.c.job_id)), ran(regraded)
    ).subquery()


def _cells(group_ids: list[UUID]) -> sa.Subquery:
    """Per group, task version and config: the mean scored reward (null when nothing
    scored), the scored trials, and the trials that scored nothing."""
    trials = _trials(group_ids)
    return (
        sa.select(
            trials.c.group_id,
            trials.c.task_id,
            trials.c.config_digest,
            sa.func.avg(trials.c.reward).label("mean_reward"),
            sa.func.count(trials.c.reward).label("trial_count"),
            (sa.func.count() - sa.func.count(trials.c.reward)).label("error_count"),
        )
        .group_by(trials.c.group_id, trials.c.task_id, trials.c.config_digest)
        .subquery()
    )


def _configs(group_ids: list[UUID]) -> sa.Select[Any]:
    """Per group and config digest, one recorded evaluation config for each judge its
    trials ran under: the digest leaves the judge out, so tasks may differ on it."""
    judge = Trial.evaluation_config["judge"]
    jobs = current_jobs(group_ids)
    return (
        sa.select(
            jobs.c.group_id, Trial.evaluation_config_digest, Trial.evaluation_config
        )
        .join(Trial, Trial.job_id == jobs.c.job_id)
        .where(Trial.evaluation_config_digest.is_not(None))
        .distinct(jobs.c.group_id, Trial.evaluation_config_digest, judge)
        .order_by(jobs.c.group_id, Trial.evaluation_config_digest, judge)
    )


def _round(
    group: RunGroup,
    running: bool,
    tasks: list[BenchmarkRoundTaskRead],
    task_total: int,
    configs: dict[str, list[dict[str, Any]]],
    shown: list[Any],
    summaries: dict[str, tuple[float, int]],
) -> BenchmarkRoundRead:
    """One group's columns and its *shown* tasks' cells, the best of each marked;
    *summaries* is each config's mean and scored-task count over every task."""
    means = {digest: mean for digest, (mean, _) in summaries.items()}
    counts = {digest: scored for digest, (_, scored) in summaries.items()}
    most = max(counts.values(), default=0)
    # A config that scored fewer tasks cannot be best: its mean skips the ones it lost.
    best_mean = max(
        (mean for digest, mean in means.items() if counts[digest] == most),
        default=None,
    )
    best_cells: dict[UUID, float] = {}
    for row in shown:
        if row.trial_count:
            best_cells[row.task_id] = max(
                best_cells.get(row.task_id, float(row.mean_reward)),
                float(row.mean_reward),
            )
    return BenchmarkRoundRead(
        group_id=group.group_id,
        created_at=group.created_at,
        running=running,
        task_count=task_total,
        tasks=tasks,
        columns=[
            _column(digest, config).model_copy(
                update={
                    "mean_reward": means.get(digest),
                    "scored_task_count": counts.get(digest, 0),
                    "best": best_mean is not None
                    and counts.get(digest) == most
                    and means.get(digest) == best_mean,
                }
            )
            for digest, config in sorted(
                configs.items(), key=lambda item: _column_order(_column(*item))
            )
        ],
        cells=[
            BenchmarkRoundCellRead(
                task_id=row.task_id,
                config_digest=row.config_digest,
                mean_reward=float(row.mean_reward) if row.trial_count else None,
                trial_count=row.trial_count,
                error_count=row.error_count,
                best=bool(row.trial_count)
                and float(row.mean_reward) == best_cells[row.task_id],
            )
            for row in sorted(
                shown, key=lambda row: (str(row.task_id), row.config_digest)
            )
        ],
    )


def _judge(config: dict[str, Any]) -> JudgeSelectorsRead | None:
    """The judge a recorded evaluation config names, or None for the task's default."""
    judge = config.get("judge")
    if not isinstance(judge, dict) or not judge.get("backend"):
        return None
    return JudgeSelectorsRead(
        backend=str(judge.get("backend")),
        model=judge.get("model"),
        effort=judge.get("effort"),
    )


def _column(digest: str, configs: list[dict[str, Any]]) -> BenchmarkRoundColumnRead:
    """A column's label fields from the evaluation configs its trials recorded, which
    agree on everything but the judge."""
    config = configs[0]
    judges = [_judge(each) for each in configs]
    return BenchmarkRoundColumnRead(
        config_digest=digest,
        harness=str(config.get("harness") or "unknown"),
        harness_version=config.get("harness_version"),
        model_name=config.get("model_name"),
        reasoning_effort=config.get("reasoning_effort"),
        judges=[judge for judge in judges if judge is not None],
        task_default_judge=any(judge is None for judge in judges),
    )


def _column_order(column: BenchmarkRoundColumnRead) -> tuple[str, str, str]:
    """Columns by harness, then model, then effort, so rounds line up the same way."""
    return (
        column.harness,
        column.model_name or "",
        column.reasoning_effort or "",
    )
