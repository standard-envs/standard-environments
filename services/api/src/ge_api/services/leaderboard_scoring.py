"""Shared leaderboard scoring over proven, eligible attempts, for custom leaderboards
and public dataset pools alike."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from math import fsum
from typing import Any
from uuid import UUID

import sqlalchemy as sa

# Harbor is commit-pinned; adapter tests exercise these estimators before upgrades.
from harbor.utils.pass_at_k import _eligible_k_values, _pass_at_k_for_task
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import BenchmarkLeaderboardEvidence, BenchmarkLeaderboardRow
from ge_api.services.effective_effort import logged_levels, observed_efforts
from ge_api.services.leaderboard_usage import aggregate_usage
from ge_api.services.leaderboard_workflows import initial_metadata
from ge_api.services.run_groups import canonical_run_group_digest


class BenchmarkRevisionNotFound(LookupError):
    """The requested revision has no proven full benchmark membership."""


def binary_pass_at_k(
    samples: list[list[bool]], *, include_pass_at_1: bool = False
) -> dict[str, float]:
    """Harbor's pass@k over each task's outcomes, as `_compute_pass_at_k_for_trials`; an
    untried task only holds k >= 2 back, and pass@n for the fewest attempts is added."""
    fewest = min(map(len, samples), default=0)
    tried = [task for task in samples if task]
    ks = sorted(
        {*([1] if include_pass_at_1 and tried else []), *_eligible_k_values(fewest)}
        | ({fewest} if fewest >= 2 else set())
    )
    return {
        str(k): fsum(_pass_at_k_for_task(len(task), sum(task), k) for task in tried)
        / len(tried)
        for k in ks
    }


@dataclass(frozen=True, slots=True)
class ScoredConfiguration:
    """One configuration's rounds as SQL counted them, each task's kept attempts and
    solved ones, and its kept samples in task and round order, each included or not."""

    rounds: int
    covered_tasks: int
    next_round_covered_tasks: int
    mean_score: float | None
    attempts: dict[str, int]
    successes: dict[str, int]
    judges: list[tuple[Any, int]]
    samples: list[dict[str, Any]]
    #: The levels its sampled digests ran at (for a default request), and per digest.
    levels: tuple[str, ...] = ()
    observed: dict[str, tuple[str, ...]] = field(default_factory=dict)


def ranked_samples(samples: sa.CTE, *configuration: Any, name: str) -> sa.CTE:
    """*samples* with `root_rank`, 1 on the sample kept per run root and *configuration*
    columns: its earliest by (sample_rank, match_order), as Harbor rounds it."""
    return sa.select(
        samples,
        sa.func.row_number()
        .over(
            partition_by=(*configuration, samples.c.root_trial_id),
            order_by=(samples.c.sample_rank, samples.c.match_order),
        )
        .label("root_rank"),
    ).cte(f"{name}_ranked_samples")


def kept_samples(samples: sa.CTE, *configuration: Any) -> sa.CTE:
    """The sample `ranked_samples` keeps for each run root and *configuration*."""
    ranked = ranked_samples(samples, *configuration, name="leaderboard")
    return sa.select(ranked).where(ranked.c.root_rank == 1).cte("leaderboard_kept")


async def score_samples(
    session: AsyncSession, samples: sa.CTE, task_keys: Sequence[str]
) -> dict[str, ScoredConfiguration]:
    """Balanced complete rounds per `config_key` over `samples` (config_key, task_key,
    sample_rank, match_order, root_trial_id, reward, judge, plus evidence columns)."""
    keys = sa.literal(list(task_keys), ARRAY(sa.Text))
    kept = kept_samples(samples, samples.c.config_key)
    indexed = sa.select(
        kept,
        sa.func.row_number()
        .over(
            partition_by=(kept.c.config_key, kept.c.task_key),
            order_by=(kept.c.sample_rank, kept.c.match_order),
        )
        .label("sample_round"),
        sa.func.count()
        .over(partition_by=(kept.c.config_key, kept.c.task_key))
        .label("task_samples"),
    ).cte("leaderboard_indexed")
    per_task = (
        sa.select(indexed.c.config_key, indexed.c.task_key, indexed.c.task_samples)
        .distinct()
        .cte("leaderboard_task_samples")
    )
    per_config = (
        sa.select(
            per_task.c.config_key,
            sa.case(
                (
                    sa.func.count() == len(task_keys),
                    sa.func.min(per_task.c.task_samples),
                ),
                else_=0,
            ).label("rounds"),
            sa.func.count().label("covered_tasks"),
        )
        .group_by(per_task.c.config_key)
        .cte("leaderboard_rounds")
    )
    next_round = (
        sa.select(
            per_task.c.config_key,
            sa.func.count()
            .filter(per_task.c.task_samples > per_config.c.rounds)
            .label("next_round_covered_tasks"),
        )
        .join(per_config, per_config.c.config_key == per_task.c.config_key)
        .group_by(per_task.c.config_key)
        .cte("leaderboard_next_round")
    )
    # The mean counts complete rounds; with none yet, each covered task's first attempt.
    included = indexed.c.sample_round <= sa.func.greatest(per_config.c.rounds, 1)
    full_marks = indexed.c.solved.is_(True)
    # Review finding (unbounded samples, PR 1140) stands as decided: no row, byte or
    # response cap without a recorded incident (PR body "Rules this sets for users").
    # Every sample feeds pass@k and evidence; each read holds a per-principal admission
    # slot.
    scored_rows = (
        sa.select(
            indexed,
            per_config.c.rounds,
            per_config.c.covered_tasks,
            next_round.c.next_round_covered_tasks,
            included.label("included"),
            sa.func.avg(sa.case((included, indexed.c.reward)))
            .over(partition_by=indexed.c.config_key)
            .label("mean_score"),
            sa.func.count()
            .filter(full_marks)
            .over(partition_by=(indexed.c.config_key, indexed.c.task_key))
            .label("task_successes"),
        )
        .join(per_config, per_config.c.config_key == indexed.c.config_key)
        .join(next_round, next_round.c.config_key == indexed.c.config_key)
        .order_by(
            indexed.c.config_key,
            sa.func.array_position(keys, indexed.c.task_key),
            indexed.c.sample_round,
        )
    ).subquery("leaderboard_scored")
    # Every kept sample feeds pass@k, so the row discloses each one's judge. Its windows
    # sit outside the scoring select, leaving the float mean's own sort as it was.
    by_judge = (scored_rows.c.config_key, scored_rows.c.judge)
    rows = (
        await session.execute(
            sa.select(
                scored_rows,
                sa.func.count().over(partition_by=by_judge).label("judge_count"),
                sa.func.row_number()
                .over(
                    partition_by=by_judge,
                    order_by=(scored_rows.c.sample_rank, scored_rows.c.match_order),
                )
                .label("judge_position"),
            ).order_by(
                scored_rows.c.config_key,
                sa.func.array_position(keys, scored_rows.c.task_key),
                scored_rows.c.sample_round,
            )
        )
    ).all()
    judges: dict[str, list[tuple[Any, int]]] = defaultdict(list)
    scored: dict[str, ScoredConfiguration] = {}
    for row in rows:
        data = dict(row._mapping)
        key = data["config_key"]
        # A judge group's earliest sample names it, so equal JSON reads back one way.
        if data.pop("judge_position") == 1:
            judges[key].append((data["judge"], int(data["judge_count"])))
        del data["judge_count"]
        if key not in scored:
            scored[key] = ScoredConfiguration(
                rounds=int(data["rounds"]),
                covered_tasks=int(data["covered_tasks"]),
                next_round_covered_tasks=int(data["next_round_covered_tasks"]),
                mean_score=data["mean_score"],
                attempts={},
                successes={},
                judges=judges[key],
                samples=[],
            )
        scored[key].attempts[data["task_key"]] = int(data["task_samples"])
        scored[key].successes[data["task_key"]] = int(data["task_successes"])
        scored[key].samples.append(data)
    return await _with_levels(session, scored)


async def _with_levels(
    session: AsyncSession, scored: dict[str, ScoredConfiguration]
) -> dict[str, ScoredConfiguration]:
    """Give each configuration the levels its sampled digests ran at, found under the
    digest its trials were stored with: one batched read, the union across a row's."""
    found: dict[str, dict[str, dict[str, Any]]] = {}
    for key, row in scored.items():
        for sample in row.samples:
            digest = sample["config_digest"]
            if digest:
                found.setdefault(key, {})[digest] = sample["config"]
    # A digest is one model, CLI version and default request, so its runs share a level;
    # a row takes its digest's levels because reading each row's own trials would scan
    # trial payloads on every board read.
    observed = await observed_efforts(
        session, {digest for documents in found.values() for digest in documents}
    )
    return {
        key: replace(
            row,
            levels=tuple(
                sorted(
                    {
                        level
                        for digest, document in found.get(key, {}).items()
                        for level in logged_levels(
                            document.get("harness"),
                            document.get("model_name"),
                            observed.get(digest, ()),
                        )
                    }
                )
            ),
            observed={d: observed[d] for d in found.get(key, {}) if d in observed},
        )
        for key, row in scored.items()
    }


def leaderboard_row(
    configuration_id: str,
    scored: ScoredConfiguration,
    task_keys: Sequence[str],
    *,
    include_pass_at_1: bool = False,
    round_group: UUID | None = None,
) -> BenchmarkLeaderboardRow:
    """Present SQL-counted rounds as one row, pass@k from Harbor's estimator over every
    attempt; an attempt's round group is its pool's run, or a shared `round_group`."""
    counts: Counter[str] = Counter()
    documents: dict[str, Any] = {}
    for judge, count in scored.judges:
        key = canonical_run_group_digest(judge)
        counts[key] += count
        documents[key] = judge
    rounds = scored.rounds
    included = [row for row in scored.samples if row["included"]]
    kind, team, _steps = initial_metadata(scored.samples[0]["config"])
    return BenchmarkLeaderboardRow(
        configuration_id=configuration_id,
        configuration=public_configuration(
            scored.samples[0]["config"],
            [
                {"judge": documents[key], "trial_count": count}
                for key, count in sorted(counts.items())
            ],
            levels=scored.levels,
        ),
        competitor_kind=kind,
        team=team,
        mean_score=scored.mean_score,
        completed_rounds=rounds,
        covered_tasks=scored.covered_tasks,
        task_count=len(task_keys),
        next_round_covered_tasks=scored.next_round_covered_tasks,
        pass_at_k=binary_pass_at_k(
            [
                [True] * scored.successes.get(task, 0)
                + [False]
                * (scored.attempts.get(task, 0) - scored.successes.get(task, 0))
                for task in task_keys
            ],
            include_pass_at_1=include_pass_at_1,
        ),
        unfinished=not rounds,
        evidence=[
            BenchmarkLeaderboardEvidence(
                task_id=row["executed_task_id"],
                task_digest=row["task_digest"],
                configuration_id=row.get("original_config_digest")
                or row["config_digest"],
                # A comparison reports the version each attempt ran; a private
                # leaderboard's scope numbers every version as one.
                task_version=row.get("executed_version", row.get("task_version"))
                or None,
                task_name=row["task_name"],
                task_key=row.get("task_key"),
                trial_id=row["trial_id"],
                job_id=row["job_id"],
                group_id=round_group or UUID(row["round_pool"]),
                round_number=row["sample_round"],
                score=float(row["reward"]),
                included=row["included"],
                completion_seconds=None,
            )
            for row in scored.samples
        ],
        # Page rows get stored usage in `populate_usage`; others carry the counts.
        usage=aggregate_usage([{} for _ in included], rounds),
    )


def sample_roots(scored: dict[str, ScoredConfiguration]) -> dict[UUID, UUID]:
    """Each scored sample's trial mapped to its run's root, for `populate_usage`."""
    return {
        row["trial_id"]: row["root_trial_id"]
        for configuration in scored.values()
        for row in configuration.samples
    }


def incomplete_rows(
    rows: Iterable[BenchmarkLeaderboardRow],
) -> list[BenchmarkLeaderboardRow]:
    """The rows `rank_rows` leaves out (no complete round), most covered tasks first."""
    return sorted(
        (row for row in rows if not row.completed_rounds),
        key=lambda row: (-row.covered_tasks, row.configuration_id),
    )


def rank_rows(rows: list[BenchmarkLeaderboardRow]) -> list[BenchmarkLeaderboardRow]:
    """Rank the fractional means of rows with a complete round, with shared precision
    and competition ties; an unfinished row's mean so far takes no rank."""
    ranked = sorted(
        (row for row in rows if row.completed_rounds),
        key=lambda row: (
            -round(row.mean_score if row.mean_score is not None else 0.0, 12),
            row.configuration_id,
        ),
    )
    previous = None
    rank = 0
    for index, row in enumerate(ranked, 1):
        mean_key = round(row.mean_score, 12) if row.mean_score is not None else None
        if mean_key != previous:
            rank = index
        row.rank = rank
        previous = mean_key
    return ranked
