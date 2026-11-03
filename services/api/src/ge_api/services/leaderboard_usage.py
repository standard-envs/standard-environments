"""Usage and duration summaries over exactly the attempts selected for scoring."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from math import fsum
from typing import Any, TypedDict, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import Trial, TrialOutcome
from ge_api.schemas import (
    BenchmarkLeaderboardRow,
    BenchmarkLeaderboardUsage,
    LeaderboardRoundUsage,
    RetainedMetricsRead,
)
from ge_api.services.agent_receipts import agent_receipt_lineage, split_receipts
from ge_api.services.retained_metrics import (
    combine_trial_summaries,
    retained_metrics_read,
)
from ge_core.harbor.trajectory_metrics import metric_number, metric_sum


class UsageRow(TypedDict, total=False):
    """One scored run's usage as `aggregate_usage` sums it: the root's own `source_*`
    measurements, the counted attempt's receipts and the earlier attempts' ids. Stored
    `usage_receipts` is not a key here; `counted_usage` is the only way in."""

    counted_receipts: list[dict[str, Any]]
    earlier_receipt_ids: list[str]
    source_input_tokens: Any
    source_output_tokens: Any
    source_cached_input_tokens: Any
    source_cost_usd: Any
    source_started_at: Any
    source_finished_at: Any
    source_agent_execution: Any
    source_step_count: Any
    source_step_executions: Any
    receipt_trial_id: Any
    retained_metrics: Any


def counted_usage(stored: dict[str, Any] | None, root_trial_id: UUID) -> UsageRow:
    """A run's stored usage reduced to its counted attempt (`split_receipts`), with the
    earlier attempts it leaves out named; no stored usage is an empty row."""
    if stored is None:
        return {}
    row: dict[str, Any] = {k: v for k, v in stored.items() if k != "usage_receipts"}
    if "usage_receipts" in stored:
        counted, earlier = split_receipts(stored["usage_receipts"], str(root_trial_id))
        row["counted_receipts"] = counted
        row["earlier_receipt_ids"] = sorted(earlier)
    return row  # type: ignore[return-value]


def root_metric_columns(root: Any) -> list[Any]:
    """Read original execution measurements when a later regrade supplies the score."""
    return [
        root.n_input_tokens.label("source_input_tokens"),
        root.n_output_tokens.label("source_output_tokens"),
        root.n_cache_tokens.label("source_cached_input_tokens"),
        root.cost_usd.label("source_cost_usd"),
        root.started_at.label("source_started_at"),
        root.finished_at.label("source_finished_at"),
        root.harbor_payload["agent_execution"].label("source_agent_execution"),
        sa.func.jsonb_array_length(
            sa.case(
                (
                    sa.func.jsonb_typeof(root.harbor_payload["step_results"])
                    == "array",
                    root.harbor_payload["step_results"],
                ),
                else_=sa.literal([], type_=JSONB),
            )
        ).label("source_step_count"),
        sa.func.jsonb_path_query_array(
            root.harbor_payload, sa.cast("$.step_results[*].agent_execution", JSONPATH)
        ).label("source_step_executions"),
    ]


def elapsed(start: Any, end: Any) -> float | None:
    """Accept only complete, ordered timestamps with compatible timezone offsets."""
    try:
        first = datetime.fromisoformat(start) if isinstance(start, str) else start
        last = datetime.fromisoformat(end) if isinstance(end, str) else end
        if not isinstance(first, datetime) or not isinstance(last, datetime):
            return None
        value = metric_number((last - first).total_seconds())
        return float(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def agent_seconds(row: Mapping[str, Any]) -> float | None:
    """Prefer the parent agent window, otherwise require every multistep window."""
    execution = row.get("source_agent_execution")
    if isinstance(execution, dict):
        duration = elapsed(execution.get("started_at"), execution.get("finished_at"))
        if duration is not None:
            return duration
    steps = row.get("source_step_executions")
    if (
        not isinstance(steps, list)
        or not steps
        or len(steps) != row.get("source_step_count", len(steps))
    ):
        return None
    durations = [
        elapsed(step.get("started_at"), step.get("finished_at"))
        if isinstance(step, dict)
        else None
        for step in steps
    ]
    return (
        fsum(d for d in durations if d is not None) if None not in durations else None
    )


def _complete(summary: Mapping[str, Any], category: str) -> bool:
    """Keep partial trajectory inventory from claiming complete attempt coverage."""
    total = summary.get("total_trajectories") or 0
    return bool(
        total
        and summary.get(f"{category}_covered_trajectories") == total
        and not summary.get("missing_trajectory_inventory")
    )


def _source_tokens(
    source: Mapping[str, Any], kind: str, category: str
) -> tuple[int | float | None, bool]:
    """Prefer retained subtotals without promoting incomplete trajectory coverage."""
    retained = source.get("retained_metrics")
    summary = (
        retained
        if isinstance(retained, dict) and retained.get("total_trajectories")
        else None
    )
    value = metric_number(
        summary.get(f"known_{category}")
        if summary
        else source.get(f"source_{kind}_tokens"),
        count=True,
    )
    return value, value is not None and (
        _complete(summary, category) if summary else True
    )


def _source_cost(source: Mapping[str, Any]) -> tuple[int | float | None, bool, bool]:
    """Keep recorded and estimated receipt costs distinct with their own coverage."""
    retained = source.get("retained_metrics")
    summary = (
        retained
        if isinstance(retained, dict) and retained.get("total_trajectories")
        else None
    )
    if summary is None:
        cost = metric_number(source.get("source_cost_usd"))
        return cost, cost is not None, False
    raw = metric_number(source.get("source_cost_usd"))
    if summary.get("recorded_cost_scope") == "job" and raw is not None:
        return raw, True, False
    known = metric_number(summary.get("known_cost_usd"))
    if known is not None and _complete(summary, "cost_usd"):
        return known, True, False
    estimated = metric_number(summary.get("estimated_cost_usd"))
    if estimated is not None:
        complete = summary.get("estimated_trajectories") == summary[
            "total_trajectories"
        ] and not summary.get("missing_trajectory_inventory")
        return estimated, bool(complete), True
    return known, False, False


def aggregate_usage(
    rows: Sequence[UsageRow], rounds: int = 0
) -> BenchmarkLeaderboardUsage:
    """Sum each scored run's counted attempt and completion duration; its earlier
    retried attempts are counted in `retried_attempts` and add nothing."""
    result = BenchmarkLeaderboardUsage(scored_attempts=len(rows), rounds=rounds)
    summaries = []
    tokens: dict[str, list[int | float]] = {
        kind: [] for kind in ("input", "output", "cached_input")
    }
    totals: list[int | float] = []
    costs: list[int | float] = []
    agent_durations = []
    completion_durations = []
    seen: set[UUID] = set()
    earlier: set[str] = set()
    for row in rows:
        earlier.update(row.get("earlier_receipt_ids", ()))
        counted = row.get("counted_receipts")
        sources: Sequence[Mapping[str, Any]] = (
            cast(Sequence[Mapping[str, Any]], [row]) if counted is None else counted
        )
        complete = {kind: bool(sources) for kind in tokens}
        total_complete = bool(sources)
        cost_complete = bool(sources)
        cost_observed = False
        for source in sources:
            identity = source.get("receipt_trial_id")
            count_once = identity is None or identity not in seen
            if identity is not None:
                seen.add(identity)
            summary = source.get("retained_metrics")
            if count_once:
                summaries.append(
                    summary
                    if isinstance(summary, dict) and summary.get("total_trajectories")
                    else None
                )
            counts = {}
            for kind, category in (
                ("input", "prompt_tokens"),
                ("output", "completion_tokens"),
                ("cached_input", "cached_tokens"),
            ):
                value, covered = _source_tokens(source, kind, category)
                counts[kind] = value
                complete[kind] &= covered
                if value is not None and count_once:
                    tokens[kind].append(value)
            if count_once:
                totals.extend(
                    value
                    for kind in ("input", "output")
                    if (value := counts[kind]) is not None
                )
            total_complete &= complete["input"] and complete["output"]
            cost, covered, estimated = _source_cost(source)
            cost_complete &= covered
            if cost is not None:
                if count_once:
                    costs.append(cost)
                cost_observed = True
                result.cost_is_estimated |= estimated
        for kind, covered in complete.items():
            field = f"{kind}_covered_attempts"
            setattr(result, field, getattr(result, field) + int(covered))
        result.total_tokens_covered_attempts += int(total_complete)
        result.cost_covered_attempts += int(cost_observed)
        result.cost_complete_attempts += int(cost_complete)
        agent = agent_seconds(row)
        if agent is not None:
            agent_durations.append(agent)
        completion = elapsed(
            row.get("source_started_at"), row.get("source_finished_at")
        )
        if completion is not None:
            completion_durations.append(completion)
    for kind, values in tokens.items():
        subtotal = metric_sum(values, count=True)
        setattr(result, f"{kind}_tokens", subtotal)
        if subtotal is None:
            setattr(result, f"{kind}_covered_attempts", 0)
    total_tokens = metric_sum(totals, count=True)
    result.total_tokens = int(total_tokens) if total_tokens is not None else None
    if total_tokens is None:
        result.total_tokens_covered_attempts = 0
    result.retried_attempts = len(earlier)
    result.cost_usd = metric_sum(costs)
    if result.cost_usd is None:
        result.cost_covered_attempts = result.cost_complete_attempts = 0
        result.cost_is_estimated = False
    result.retained_metrics = retained_metrics_read(
        combine_trial_summaries(summaries, len(summaries))
    )
    result.agent_duration_covered_attempts = len(agent_durations)
    result.completion_duration_covered_attempts = len(completion_durations)
    result.average_agent_seconds = (
        fsum(agent_durations) / len(agent_durations) if agent_durations else None
    )
    result.total_completion_seconds = metric_sum(completion_durations)
    result.average_completion_seconds = (
        fsum(completion_durations) / len(completion_durations)
        if completion_durations
        else None
    )
    # With no complete round yet, a row's attempts so far count as its one round.
    if rows:
        result.per_round = LeaderboardRoundUsage(
            **{
                field: value / (rounds or 1) if value is not None else None
                for field, value in (
                    ("input_tokens", result.input_tokens),
                    ("output_tokens", result.output_tokens),
                    ("cached_input_tokens", result.cached_input_tokens),
                    ("total_tokens", result.total_tokens),
                    ("cost_usd", result.cost_usd),
                    ("completion_seconds", result.total_completion_seconds),
                )
            }
        )
    return result


#: The per-round usage fields, as `LeaderboardRoundUsage` names them.
ROUND_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "total_tokens",
    "cost_usd",
    "completion_seconds",
)


def covered_usage(
    by_task: dict[str, list[UsageRow]],
) -> BenchmarkLeaderboardUsage:
    """Usage of a row with no complete round: totals over every scored attempt, and as
    `per_round` the sum of each covered task's mean."""
    result = aggregate_usage([a for attempts in by_task.values() for a in attempts])
    means: dict[str, list[float]] = {field: [] for field in ROUND_FIELDS}
    for attempts in by_task.values():
        task = aggregate_usage(attempts, 1).per_round
        for field in ROUND_FIELDS:
            # A task divides its recorded sum by all its attempts, as a complete row
            # divides by rounds: an unrecorded value adds nothing, and the cell's title
            # (covered attempts out of scored ones) names that gap.
            if task is not None and (value := getattr(task, field)) is not None:
                means[field].append(value / len(attempts))
    result.per_round = LeaderboardRoundUsage(
        **{field: fsum(values) if values else None for field, values in means.items()}
    )
    return result


def _jsonable(value: Any) -> Any:
    """`value` with timestamps and ids as strings, so it can be stored as JSON."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if isinstance(value, UUID) else value


async def usage_by_root(
    session: AsyncSession, root_ids: Iterable[UUID]
) -> dict[UUID, dict[str, Any]]:
    """Each root trial's own measurements and its agent receipts across retries, as
    the projector stores them for usage; roots with no receipt are left out."""
    roots = (
        sa.select(
            Trial.trial_id.label("root_trial_id"), Trial.job_id.label("root_job_id")
        )
        .where(Trial.trial_id == sa.any_(uuid_array(root_ids)))
        .cte("leaderboard_root_jobs")
    )
    receipts, _ = agent_receipt_lineage(roots)
    root = sa.orm.aliased(Trial, name="leaderboard_usage_root")
    fields = RetainedMetricsRead.model_fields
    summary = sa.func.jsonb_build_object(
        *[
            item
            for name in fields
            for item in (name, receipts.c.retained_metrics[name])
        ],
        type_=JSONB,
    )
    statement = sa.select(
        receipts.c.root_trial_id,
        receipts.c.receipt_trial_id,
        receipts.c.cost_usd.label("receipt_cost_usd"),
        receipts.c.n_input_tokens.label("receipt_input_tokens"),
        receipts.c.n_output_tokens.label("receipt_output_tokens"),
        receipts.c.n_cache_tokens.label("receipt_cached_input_tokens"),
        summary.label("retained_metrics"),
        *root_metric_columns(root),
    ).join(root, root.trial_id == receipts.c.root_trial_id)
    # Stored as a JSON list the drift check compares, so order must not follow plans.
    statement = statement.order_by(
        receipts.c.root_trial_id, receipts.c.receipt_trial_id
    )
    by_root: dict[UUID, list[dict[str, Any]]] = {}
    for record in await session.execute(statement):
        data = {key: _jsonable(value) for key, value in record._mapping.items()}
        by_root.setdefault(record.root_trial_id, []).append(data)
    usage: dict[UUID, dict[str, Any]] = {}
    for root_id, values in by_root.items():
        data = {
            key: value for key, value in values[0].items() if key.startswith("source_")
        }
        data["usage_receipts"] = [
            {
                "receipt_trial_id": value["receipt_trial_id"],
                "retained_metrics": value["retained_metrics"],
                **{
                    f"source_{kind}": value[f"receipt_{kind}"]
                    for kind in (
                        "input_tokens",
                        "output_tokens",
                        "cached_input_tokens",
                        "cost_usd",
                    )
                },
            }
            for value in values
        ]
        usage[root_id] = data
    return usage


async def populate_usage(
    session: AsyncSession,
    rows: list[BenchmarkLeaderboardRow],
    roots: dict[UUID, UUID],
) -> None:
    """Sum the stored usage of this page's included scored roots and time every attempt
    (`roots` maps each evidence trial to its run's root trial)."""
    root_ids = {roots[e.trial_id] for row in rows for e in row.evidence}
    if not root_ids:
        return
    stored = {
        root_id: usage
        for root_id, usage in await session.execute(
            sa.select(TrialOutcome.trial_id, TrialOutcome.usage).where(
                TrialOutcome.trial_id == sa.any_(uuid_array(root_ids)),
                TrialOutcome.usage.is_not(None),
            )
        )
    }
    for row in rows:
        selected: list[UsageRow] = []
        by_task: dict[str, list[UsageRow]] = {}
        for evidence in row.evidence:
            root_id = roots[evidence.trial_id]
            data = stored.get(root_id)
            if data is not None:
                evidence.completion_seconds = elapsed(
                    data["source_started_at"], data["source_finished_at"]
                )
            counted = counted_usage(data, root_id)
            if evidence.included:
                selected.append(counted)
            # By the selected task `covered_tasks` counts: versions of one combine.
            key = evidence.task_key or str(evidence.task_id)
            by_task.setdefault(key, []).append(counted)
        # With no complete round, the covered tasks' means stand in for one.
        row.usage = (
            aggregate_usage(selected, row.completed_rounds)
            if row.completed_rounds or not by_task
            else covered_usage(by_task)
        )
