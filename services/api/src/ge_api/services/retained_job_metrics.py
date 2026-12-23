"""Reconcile retained Job currency and coverage after Trial ingestion."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, Trial
from ge_api.services.payload_patch import patched
from ge_api.services.retained_agent_metadata import atif_count, atif_number
from ge_api.services.retained_metrics import combine_trial_summaries
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.step_agents import steps_with_agent
from ge_core.harbor.team_evidence import result_team_seats
from ge_core.harbor.trajectory_metrics import (
    MISSING_INVENTORY,
    RETAINED_METRICS_KEY,
    combine_summaries,
    harness_estimate_total,
    metric_number,
    metric_sum,
    with_recorded_job_cost,
)
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayUsage

if TYPE_CHECKING:
    from ge_api.services.results import _TrialCandidate

# The agent VM streams under the source trial's name when ingest stores the grader's.
AGENT_TRIAL_NAME_KEY = "_ge_agent_trial_name"
PARTIAL_TRIAL_COST_KEY = "_ge_partial_trial_cost"


def _token_cost_totals(
    trial_result: dict[str, Any],
) -> tuple[int | None, int | None, int | None, float | None]:
    """Sum Harbor's per-agent contexts only when every expected step reports the field.
    Input includes cache; missing measurements never become measured zero."""
    steps = trial_result.get("step_results")
    if isinstance(steps, list) and steps:
        contexts = [
            step.get("agent_result") if isinstance(step, Mapping) else None
            for step in steps_with_agent(steps)
        ]
    else:
        contexts = [trial_result.get("agent_result")]
    totals = []
    for field in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"):
        read = atif_number if field == "cost_usd" else atif_count
        values = [
            read(context, field) if isinstance(context, Mapping) else None
            for context in contexts
        ]
        totals.append(
            metric_sum(
                [value for value in values if value is not None],
                count=field != "cost_usd",
            )
            if all(value is not None for value in values)
            else None
        )
    return (
        _int_or_none(totals[0]),
        _int_or_none(totals[1]),
        _int_or_none(totals[2]),
        totals[3],
    )


def harbor_inventory_matches(
    record: Mapping[str, Any], retained: Mapping[str, Any]
) -> bool:
    """A Harbor aggregate covers retained inventory only when context counts agree."""
    steps = record.get("step_results")
    if isinstance(steps, list) and steps:
        contexts = len(steps_with_agent(steps))
    else:
        contexts = 1
        info = record.get("agent_info")
        if (
            isinstance(info, Mapping)
            and info.get("name") == TEAM_HARNESS
            and (seats := result_team_seats(record))
        ):
            contexts = sum(bool(e.get("trajectory")) for e in seats.values()) or 1
    return contexts == retained.get("total_trajectories") and not retained.get(
        "missing_trajectory_inventory", False
    )


def copied_harness_estimate_cost(
    cost: float | None, candidates: Sequence[_TrialCandidate], expected: int
) -> bool:
    """Prove a reported total copies candidate costs containing explicit estimates."""
    if cost is None or any(
        candidate.evidence.agent_record is not None for candidate in candidates
    ):
        return False
    pairs = [
        (
            _token_cost_totals(candidate.result)[3],
            harness_estimate_total(candidate.evidence.retained_metrics)
            if candidate.evidence.retained_metrics is not None
            else None,
        )
        for candidate in candidates
        if isinstance(candidate.result, dict)
    ]
    return (
        len(pairs) == expected
        and any(
            value is not None
            and estimate is not None
            and math.isclose(value, estimate, rel_tol=1e-12, abs_tol=1e-12)
            for value, estimate in pairs
        )
        and all(value is not None for value, _ in pairs)
        and math.isclose(
            cost,
            sum(value for value, _ in pairs if value is not None),
            rel_tol=1e-12,
            abs_tol=1e-12,
        )
    )


def _harbor_cost_evidence(
    record: Mapping[str, Any], retained: Mapping[str, Any] | None
) -> tuple[float | None, bool]:
    """Identify copied Harbor subtotals with incomplete inventory or zero coverage."""
    steps = record.get("step_results")
    contexts = (
        [
            step.get("agent_result") if isinstance(step, Mapping) else None
            for step in steps_with_agent(steps)
        ]
        if isinstance(steps, list) and steps
        else [record.get("agent_result")]
    )
    costs = [
        atif_number(context, "cost_usd") if isinstance(context, Mapping) else None
        for context in contexts
    ]
    if any(value is None for value in costs):
        return None, False
    total = atif_number(
        {"cost": sum(value for value in costs if value is not None)}, "cost"
    )
    if retained is None:
        return total, False
    expected = retained.get("total_trajectories", 0)
    if expected <= 0 or retained.get("cost_usd_covered_trajectories", 0) >= expected:
        return total, False
    if not harbor_inventory_matches(record, retained):
        return total, True
    zeros = sum(value == 0 for value in costs)
    confirmed_zeros = sum(
        atif_number(trajectory.get("metrics", {}), "total_cost_usd") == 0
        for trajectory in retained.get("trajectories", [])
        if isinstance(trajectory, Mapping)
        and isinstance(trajectory.get("metrics"), Mapping)
    )
    return total, zeros > confirmed_zeros


def _int_or_none(value: float | None) -> int | None:
    """Preserve an absent integer total while converting a present measurement."""
    return None if value is None else int(value)


def summed_cost_source(
    sources: Iterable[CostMeasurementSource | None],
) -> CostMeasurementSource | None:
    """The one source of the trial costs a job sums; a mix counts as the harness's,
    since only a wholly gateway-metered cost holds a shared-key judge's calls."""
    distinct = set(sources)
    # Review finding shown invalid: a trial has a source exactly when it has a cost
    # (ck_trials_cost_measurement_source_shape), so None here means the sum has no cost
    # either, and the retry ceiling reads a source only beside a cost.
    if not distinct or None in distinct:
        return None
    if len(distinct) == 1:
        return distinct.pop()
    # Review finding shown invalid: a mix never meets a shared-key paid judge. A trial
    # gets a gateway cost only in a one-trial job or on a self-hosted route, whose
    # paid judge always has its own key (results.py `_per_trial_gateway_usage`).
    return CostMeasurementSource.HARBOR_CONTEXT


def _known_trial_cost(
    summary: Any, cost: float | None, source: CostMeasurementSource | None
) -> tuple[float, CostMeasurementSource | None] | None:
    """Measured trial cost, falling back to a partial multi-trajectory subtotal."""
    if cost is not None:
        return (cost, source)
    if isinstance(summary, Mapping):
        known = metric_number(summary.get("known_cost_usd"))
        if known is not None and known > 0:
            return (known, CostMeasurementSource.HARBOR_CONTEXT)
    return None


def _no_lower(
    cost: float, source: CostMeasurementSource | None, at_least: float
) -> tuple[float, CostMeasurementSource | None]:
    """*cost* and its source, or Harbor's when *at_least*, already recorded, is more."""
    if at_least > cost:
        return at_least, CostMeasurementSource.HARBOR_CONTEXT
    return cost, source


def _partial_trial_cost_values(
    rows: Sequence[tuple[Any, float | None, CostMeasurementSource | None]],
    expected_trials: int,
    at_least: float = 0,
) -> dict[str, Any]:
    """Record a measured subtotal, no lower than *at_least*, while keeping the job's
    coverage partial."""
    measured = [
        measurement
        for summary, cost, source in rows
        if (measurement := _known_trial_cost(summary, cost, source)) is not None
    ]
    subtotal, subtotal_source = _no_lower(
        metric_sum([cost for cost, _ in measured]) or 0,
        summed_cost_source(source for _, source in measured),
        at_least,
    )
    if subtotal <= 0:
        return {}
    summary = combine_trial_summaries(
        [row[0] for row in rows], expected_trials
    ) or dict(MISSING_INVENTORY)
    summary.pop("recorded_cost_scope", None)
    summary["known_cost_usd"] = subtotal
    return {
        "cost_usd": subtotal,
        "cost_measurement_source": subtotal_source,
        "harbor_payload": patched(
            Job.harbor_payload,
            {PARTIAL_TRIAL_COST_KEY: True, RETAINED_METRICS_KEY: summary},
        ),
    }


async def project_retained_job_metrics(
    session: AsyncSession,
    job_id: UUID,
    *,
    n_trials: int,
    expected_trials: int,
    n_unreadable: int,
    quarantined: Sequence[Any],
    trial_candidates: Sequence[_TrialCandidate],
    reported_cost: float | None,
    previous_cost: float | None,
    previous_reported_cost: float | None,
    previous_gateway_cost: float | None,
    # Review finding shown invalid: the previous_* values stay separate parameters, as
    # they were; one snapshot type would change the results.py caller, which STA-180
    # also edits, for a shape this change does not need.
    previous_source: CostMeasurementSource | None,
    gateway_usage: GatewayUsage | None,
    harbor_replay_costs: Mapping[UUID, tuple[float, bool] | None],
    previous_partial_trial_cost: bool = False,
    team_costs: Mapping[UUID, float | None] | None = None,
) -> None:
    """Reconcile retained Job projections while preserving recorded currency.
    `team_costs` is what each team trial recorded, which may leave seats out."""
    previous_metered_zero = (
        previous_cost == 0
        and previous_source is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    )
    reconcile_metered_zero = previous_metered_zero or (
        previous_partial_trial_cost and not team_costs
    )
    gateway_cost = (
        atif_number({"cost": gateway_usage.spend_usd}, "cost")
        if gateway_usage is not None
        else None
    )
    if (
        n_trials == expected_trials
        and n_trials
        and not n_unreadable
        and not quarantined
    ):
        retained_trials = (
            await session.execute(
                sa.select(
                    Trial.harbor_payload[RETAINED_METRICS_KEY],
                    Trial.n_input_tokens,
                    Trial.n_cache_tokens,
                    Trial.n_output_tokens,
                    Trial.cost_usd,
                    Trial.cost_measurement_source,
                ).where(Trial.job_id == job_id)
            )
        ).all()
        retained_rows = [row[0] for row in retained_trials]
        if len(retained_rows) == n_trials and all(
            isinstance(row, Mapping) for row in retained_rows
        ):
            summary = combine_summaries(retained_rows)
            if summary is not None:
                # Review finding shown invalid: `ingest_job_result` upserts this row in
                # the same transaction just before, so its lock holds to the commit.
                recorded = (
                    await session.execute(
                        sa.select(Job.cost_usd, Job.cost_measurement_source).where(
                            Job.job_id == job_id
                        )
                    )
                ).one()
                recorded_cost = atif_number({"cost": recorded.cost_usd}, "cost")
                recorded_source = recorded.cost_measurement_source
                copied_costs = [
                    _token_cost_totals(
                        dict(candidate.evidence.agent_record)
                        if candidate.evidence.agent_record is not None
                        else candidate.result
                    )[3]
                    for candidate in trial_candidates
                    if isinstance(candidate.result, dict)
                ]
                copied_estimate = (
                    recorded_cost is not None
                    and copied_harness_estimate_cost(
                        reported_cost, trial_candidates, n_trials
                    )
                )
                placeholder_contexts = [
                    _harbor_cost_evidence(
                        candidate.result, candidate.evidence.retained_metrics
                    )[1]
                    for candidate in trial_candidates
                    if isinstance(candidate.result, dict)
                ]
                copied_partial = (
                    reported_cost is not None
                    and len(copied_costs) == n_trials
                    and not any(
                        candidate.evidence.agent_record is not None
                        for candidate in trial_candidates
                    )
                    and any(placeholder_contexts)
                    and all(value is not None for value in copied_costs)
                    and math.isclose(
                        reported_cost,
                        sum(value for value in copied_costs if value is not None),
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                )
                previous_partial_copy = (
                    previous_cost is not None
                    and previous_reported_cost is not None
                    and previous_gateway_cost is None
                    and len(harbor_replay_costs) == n_trials
                    and all(value is not None for value in harbor_replay_costs.values())
                    and any(
                        value[1]
                        for value in harbor_replay_costs.values()
                        if value is not None
                    )
                    and math.isclose(
                        previous_cost,
                        previous_reported_cost,
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                    and math.isclose(
                        previous_cost,
                        sum(
                            value[0]
                            for value in harbor_replay_costs.values()
                            if value is not None
                        ),
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                )
                if copied_partial or (previous_partial_copy and not reported_cost):
                    recorded_source = previous_source
                    recorded_cost = (
                        previous_cost
                        if previous_cost is not None
                        and (previous_cost > 0 or previous_metered_zero)
                        and not previous_partial_copy
                        and not previous_partial_trial_cost
                        else None
                    )
                if copied_estimate and reported_cost is not None:
                    recorded_source = previous_source
                    recorded_cost = (
                        previous_cost
                        if previous_cost is not None
                        and (previous_cost > 0 or previous_metered_zero)
                        and not previous_partial_trial_cost
                        and (
                            # A metered row supplies the same stored float twice.
                            # Legacy rows need an exact match to gateway payload spend.
                            previous_cost == previous_gateway_cost
                            or not math.isclose(
                                previous_cost,
                                reported_cost,
                                rel_tol=1e-12,
                                abs_tol=1e-12,
                            )
                        )
                        else None
                    )
                at_least = 0.0
                if team_costs and (
                    recorded_cost is None
                    or recorded_source
                    is not CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                ):
                    # A team's recorded cost may miss seats: a floor, never the total.
                    at_least = recorded_cost or 0
                    if previous_partial_trial_cost:
                        at_least = max(at_least, previous_cost or 0)
                    recorded_cost = None
                if (
                    gateway_cost is not None
                    and gateway_cost > 0
                    and gateway_cost >= at_least
                    and (
                        recorded_cost is None
                        or recorded_cost == 0
                        or (
                            recorded_cost == previous_gateway_cost
                            and recorded_cost < gateway_cost
                        )
                    )
                    and not any(
                        candidate.evidence.agent_record is not None
                        for candidate in trial_candidates
                    )
                ):
                    recorded_cost = gateway_cost
                    recorded_source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                if reconcile_metered_zero and (
                    recorded_cost is None or recorded_cost == 0
                ):
                    positive_trial_cost = any(
                        (measurement := _known_trial_cost(row[0], row[4], row[5]))
                        is not None
                        and measurement[0] > 0
                        for row in retained_trials
                    )
                    recorded_cost = None if positive_trial_cost else 0.0
                    recorded_source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                if recorded_cost is not None and (
                    recorded_cost > 0
                    or (
                        recorded_cost == 0
                        and recorded_source
                        is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                    )
                ):
                    summary = with_recorded_job_cost(summary, recorded_cost)
                    assert summary is not None
                aggregate_values: dict[str, Any] = {
                    "harbor_payload": patched(
                        Job.harbor_payload, {RETAINED_METRICS_KEY: summary}
                    )
                }
                for index, harbor_field in enumerate(
                    ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"),
                    start=1,
                ):
                    measurements = [row[index] for row in retained_trials]
                    aggregate_values[harbor_field] = (
                        metric_sum(measurements, count=harbor_field != "cost_usd")
                        if all(value is not None for value in measurements)
                        else None
                    )
                aggregate_values["cost_measurement_source"] = summed_cost_source(
                    row[5] for row in retained_trials
                )
                # A job-scope summary with no surviving job receipt keeps the trials'
                # summed cost instead of clearing it.
                if (
                    summary.get("recorded_cost_scope") == "job"
                    and recorded_cost is not None
                ):
                    aggregate_values["cost_usd"] = recorded_cost
                    aggregate_values["cost_measurement_source"] = recorded_source
                if (total := aggregate_values["cost_usd"]) is not None:
                    (
                        aggregate_values["cost_usd"],
                        aggregate_values["cost_measurement_source"],
                    ) = _no_lower(
                        total, aggregate_values["cost_measurement_source"], at_least
                    )
                # Review finding shown invalid: a team run with a trial that recorded
                # nothing stores no cost. Pages show the known part from the summary
                # above, and the retry limit counts the retry's estimate, which a
                # smaller known part would replace.
                elif (
                    reconcile_metered_zero
                    or at_least
                    or (team_costs and None not in team_costs.values())
                ):
                    aggregate_values.update(
                        _partial_trial_cost_values(
                            [(row[0], row[4], row[5]) for row in retained_trials],
                            expected_trials,
                            at_least,
                        )
                    )
                await session.execute(
                    sa.update(Job)
                    .where(Job.job_id == job_id)
                    .values(**aggregate_values)
                )
                return

    # Review finding (a failed-only snapshot replaces the cost) shown invalid: every
    # spend path counts failed rows as metered (`record_job_spend_without_result`,
    # `_merge_gateway_usage`) because LiteLLM logs what it charged on them; answered
    # requests (`_successful_gateway_requests`) decide only the run outcome.
    if (
        (
            previous_source is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
            or previous_partial_trial_cost
        )
        and previous_cost is not None
        and (reported_cost is None or reported_cost <= previous_cost)
        and gateway_usage is not None
        and gateway_usage.requests > 0
        and gateway_cost is not None
        and gateway_cost > previous_cost
        and not any(
            candidate.evidence.agent_record is not None
            for candidate in trial_candidates
        )
    ):
        gateway_inputs = (
            await session.execute(
                sa.select(
                    Trial.harbor_payload[RETAINED_METRICS_KEY],
                    Trial.harbor_payload[AGENT_TRIAL_NAME_KEY].as_string(),
                ).where(Trial.job_id == job_id)
            )
        ).all()
        if not any(agent_trial_name for _, agent_trial_name in gateway_inputs):
            summary = with_recorded_job_cost(
                combine_trial_summaries(
                    [summary for summary, _ in gateway_inputs], expected_trials
                ),
                gateway_cost,
            )
            values: dict[str, Any] = {
                "cost_usd": gateway_cost,
                "cost_measurement_source": CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
            }
            if summary is not None:
                values["harbor_payload"] = patched(
                    Job.harbor_payload, {RETAINED_METRICS_KEY: summary}
                )
            await session.execute(
                sa.update(Job).where(Job.job_id == job_id).values(**values)
            )
            return
    # The upsert keeps a whole gateway cost over an equal amount, rounding aside.
    metered = (
        previous_source is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
        and not previous_partial_trial_cost
        and (previous_cost or 0) > 0
        and (previous_cost or 0) * (1 + 1e-12) >= (reported_cost or 0)
    )
    # Review finding shown invalid: with no cost on the job, pages add up the trials'
    # own summaries, and the retry limit counts a retry's estimate, as said above.
    recorded_team = (
        bool(team_costs)
        and not metered
        and (reported_cost is not None or previous_cost is not None)
    )
    if recorded_team or (
        reconcile_metered_zero and (reported_cost is None or reported_cost == 0)
    ):
        rows = (
            await session.execute(
                sa.select(
                    Trial.harbor_payload[RETAINED_METRICS_KEY],
                    Trial.cost_usd,
                    Trial.cost_measurement_source,
                ).where(Trial.job_id == job_id)
            )
        ).all()
        # Review finding shown invalid: the upsert in `ingest_job_result` keeps the
        # higher cost too, and a lower one here would loosen the retry limit.
        at_least = max(reported_cost or 0, previous_cost or 0) if recorded_team else 0
        costs = [cost for _, cost, _ in rows]
        if recorded_team and len(rows) == expected_trials and None not in costs:
            total, total_source = _no_lower(
                metric_sum(costs) or 0,
                summed_cost_source(source for _, _, source in rows),
                at_least,
            )
            values = {"cost_usd": total, "cost_measurement_source": total_source}
        else:
            values = _partial_trial_cost_values(
                [(summary, cost, source) for summary, cost, source in rows],
                expected_trials,
                at_least,
            )
        # Review finding shown invalid: Harbor writes $0.00 for a team it saw no cost
        # from, so that zero is cleared and the retry limit counts the estimate.
        if not values:
            values = {
                "cost_usd": 0.0 if reconcile_metered_zero else None,
                "cost_measurement_source": CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                if reconcile_metered_zero
                else None,
            }
        await session.execute(
            sa.update(Job).where(Job.job_id == job_id).values(**values)
        )
