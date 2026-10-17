"""Shared private leaderboard scoring over proven, eligible attempts."""

from collections import Counter
from math import fsum
from typing import Any
from uuid import UUID

# Harbor is commit-pinned; adapter tests exercise these estimators before upgrades.
from harbor.utils.pass_at_k import _eligible_k_values, _pass_at_k_for_task

from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import BenchmarkLeaderboardEvidence, BenchmarkLeaderboardRow
from ge_api.services.leaderboard_usage import aggregate_usage, elapsed
from ge_api.services.run_groups import canonical_run_group_digest


class BenchmarkRevisionNotFound(LookupError):
    """The requested revision has no proven full benchmark membership."""


def binary_pass_at_k(
    samples: list[list[bool]], *, include_pass_at_1: bool = False
) -> dict[str, float]:
    """Adapt balanced binary outcomes to the pinned Harbor pass@k implementation.

    Harbor's k ladder skips counts such as 3, so pass@n for n rounds is added."""
    rounds = min(map(len, samples), default=0)
    ks = sorted(
        {*([1] if include_pass_at_1 and rounds else []), *_eligible_k_values(rounds)}
        | ({rounds} if rounds >= 2 else set())
    )
    return {
        str(k): fsum(
            _pass_at_k_for_task(rounds, sum(task[:rounds]), k) for task in samples
        )
        / len(samples)
        for k in ks
    }


def aggregate_configuration(
    rows: list[dict[str, Any]],
    members: dict[str, str],
    *,
    include_pass_at_1: bool = False,
) -> BenchmarkLeaderboardRow:
    """Select balanced complete rounds and delegate binary pass@k to Harbor."""
    samples: dict[str, list[dict[str, Any]]] = {task: [] for task in members}
    ordered = sorted(rows, key=lambda row: row["sample_rank"])
    seen: set[UUID] = set()
    for row in ordered:
        if row["root_trial_id"] not in seen:
            samples[str(row["task_id"])].append(row)
            seen.add(row["root_trial_id"])
    rounds = min((len(task) for task in samples.values()), default=0)
    selected = [r for task in samples.values() for r in task[:rounds]]
    judges = Counter(
        canonical_run_group_digest(r["judge"]) for r in selected or ordered
    )
    documents = {
        canonical_run_group_digest(r["judge"]): r["judge"] for r in selected or ordered
    }
    configuration = public_configuration(
        rows[0]["config"],
        [
            {"judge": documents[key], "trial_count": count}
            for key, count in sorted(judges.items())
        ],
    )
    evidence = [
        BenchmarkLeaderboardEvidence(
            task_id=row.get("executed_task_id", UUID(task_id)),
            task_digest=row["task_digest"],
            configuration_id=row.get("original_config_digest", row["config_digest"]),
            task_version=row.get("task_version") or None,
            task_name=row["task_name"],
            trial_id=row["trial_id"],
            job_id=row["job_id"],
            group_id=UUID(row["round_pool"]),
            round_number=index + 1,
            score=float(row["reward"]),
            included=index < rounds,
            completion_seconds=elapsed(
                row.get("source_started_at"), row.get("source_finished_at")
            ),
        )
        for task_id, task in samples.items()
        for index, row in enumerate(task)
    ]
    return BenchmarkLeaderboardRow(
        configuration_id=rows[0]["config_digest"],
        configuration=configuration,
        mean_score=fsum(float(row["reward"]) for row in selected) / len(selected)
        if selected
        else None,
        completed_rounds=rounds,
        covered_tasks=sum(bool(task) for task in samples.values()),
        task_count=len(members),
        next_round_covered_tasks=sum(len(task) > rounds for task in samples.values()),
        pass_at_k=binary_pass_at_k(
            [
                [float(r["reward"]) >= 1 for r in task[:rounds]]
                for task in samples.values()
            ],
            include_pass_at_1=include_pass_at_1,
        ),
        evidence=evidence,
        usage=aggregate_usage(selected, rounds),
    )


def rank_rows(rows: list[BenchmarkLeaderboardRow]) -> list[BenchmarkLeaderboardRow]:
    """Rank fractional means with shared precision and competition ties."""
    ranked = sorted(
        (row for row in rows if row.mean_score is not None),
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
