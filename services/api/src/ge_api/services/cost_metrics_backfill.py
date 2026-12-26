"""Recover explicit cost measurements from retained local ATIF trajectories."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CostAttribution, JobModelRoute, Trial, TrialTeamMember
from ge_api.services.results import (
    atif_count,
    atif_number,
    collect_atif_final_metrics,
)
from ge_api.services.retained_agent_metadata import (
    TeamTraceCoverage,
    collect_team_trace_coverage,
)
from ge_api.services.retained_job_metrics import settled_cost
from ge_api.services.trial_artifacts import team_member_inventory
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_evidence import (
    is_unstarted_exit,
    parse_team_evidence,
    seat_may_have_worked,
    team_inventory_signals,
)
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    checked_cache_writes,
    metric_number,
)
from ge_core.models.trial import CostMeasurementSource


@dataclass(slots=True)
class CostMetricsBackfillReport:
    scanned: int = 0
    would_update: int = 0
    updated: int = 0
    already_current: int = 0
    preserved_existing: int = 0
    skipped_no_cost: int = 0
    skipped_unreadable: int = 0


@dataclass(slots=True)
class CacheWriteBackfillReport:
    """How many null cache-write counts a paced backfill saw and filled."""

    scanned: int = 0
    would_update: int = 0
    updated: int = 0
    left_unknown: int = 0


def _local_trial_dir(uri: str | None) -> Path | None:
    if not uri:
        return None
    parsed = urlsplit(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    return Path(unquote(parsed.path))


async def sync_cost_attribution(session: AsyncSession, trial: Trial) -> None:
    """Make the trial's cost attribution match its cost, token counts and measurement
    source, copying a known cache-write total, and creating the row when none exists."""
    attribution = await session.get(CostAttribution, trial.trial_id)
    if attribution is None:
        attribution = CostAttribution(
            trial_id=trial.trial_id,
            job_id=trial.job_id,
            user_id=trial.submitted_by,
            model_name=trial.model_name,
            credential_source=trial.credential_source,
        )
        session.add(attribution)
    attribution.cost_usd = trial.cost_usd
    attribution.n_input_tokens = trial.n_input_tokens
    attribution.n_cache_tokens = trial.n_cache_tokens
    attribution.n_output_tokens = trial.n_output_tokens
    attribution.cost_measurement_source = trial.cost_measurement_source
    written = checked_cache_writes(
        trial.retained_metrics,
        n_input=trial.n_input_tokens,
        n_cache=trial.n_cache_tokens,
    )
    if written is not None:
        attribution.n_cache_write_tokens = written


async def backfill_cache_write_tokens(
    session: AsyncSession,
    *,
    batch_size: int = 200,
    sleep_seconds: float = 0.5,
    dry_run: bool = False,
) -> CacheWriteBackfillReport:
    """Fill null cache-write counts from retained metrics, one batch per commit.
    A null total stays null, and a stored value is never rewritten."""
    report = CacheWriteBackfillReport()
    after: UUID | None = None
    summary = Trial.harbor_payload[RETAINED_METRICS_KEY]
    while True:
        statement = (
            sa.select(CostAttribution, Trial)
            .join(Trial, Trial.trial_id == CostAttribution.trial_id)
            .where(
                CostAttribution.n_cache_write_tokens.is_(None),
                sa.or_(
                    CostAttribution.cost_measurement_source.is_distinct_from(
                        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                    ),
                    ~sa.exists(
                        sa.select(JobModelRoute.job_id).where(
                            JobModelRoute.job_id == Trial.job_id
                        )
                    ),
                ),
                sa.func.jsonb_typeof(summary) == "object",
            )
            .order_by(CostAttribution.trial_id)
            .limit(batch_size)
        )
        if after is not None:
            statement = statement.where(CostAttribution.trial_id > after)
        rows = (await session.execute(statement)).all()
        if not rows:
            break
        pending: list[tuple[UUID, int]] = []
        for attribution, trial in rows:
            report.scanned += 1
            written = checked_cache_writes(
                trial.retained_metrics,
                n_input=trial.n_input_tokens,
                n_cache=trial.n_cache_tokens,
            )
            if written is None:
                report.left_unknown += 1
                continue
            if dry_run:
                report.would_update += 1
                continue
            pending.append((attribution.trial_id, written))
            session.expire(attribution, ["n_cache_write_tokens"])
        if pending:
            writes = sa.values(
                sa.column("trial_id", sa.Uuid),
                sa.column("written", sa.BigInteger),
                name="cache_writes",
            ).data(pending)
            result = await session.execute(
                sa.update(CostAttribution)
                .where(
                    CostAttribution.trial_id == writes.c.trial_id,
                    CostAttribution.n_cache_write_tokens.is_(None),
                )
                .values(n_cache_write_tokens=writes.c.written)
            )
            report.updated += cast(CursorResult[Any], result).rowcount or 0
        after = rows[-1][0].trial_id
        await session.commit()
        if len(rows) < batch_size:
            break
        # polling-allowed: blocking backfill_cache_write_tokens paces committed batches
        await asyncio.sleep(sleep_seconds)
    return report


def _seat_raw_exit(raw_exits: Mapping[str, tuple[object, ...]], seat: str) -> object:
    """Return unstarted exit only when every raw exit for *seat* was unstarted."""
    values = raw_exits.get(seat)
    if values and all(is_unstarted_exit(value) for value in values):
        return values[0]
    return None


def _persisted_seat_expects_trace(
    row: TrialTeamMember, *, raw_exit: object = None
) -> bool:
    """Whether a persisted seat row requires a priced seat trace on disk."""
    if row.trajectory_path is not None or row.trace_digest is not None:
        return True
    if any(
        v is not None and v > 0
        for v in (
            row.n_input_tokens,
            row.n_cache_tokens,
            row.n_output_tokens,
            row.cost_usd,
            row.unpriced_requests,
        )
    ):
        return True
    has_observed = (
        row.lifecycle_status in ("completed", "errored", "timed_out")
        or row.assigned is True
        or (row.assignment_count is not None and row.assignment_count > 0)
        or (row.n_steps is not None and row.n_steps > 0)
        or any(
            v is not None
            for v in (
                row.observed_cli,
                row.observed_model,
                row.observed_version,
                row.observed_reasoning,
                row.cost_usd,
                row.n_input_tokens,
                row.n_output_tokens,
            )
        )
    )
    if not has_observed:
        return False
    return seat_may_have_worked(
        cli=row.observed_cli or row.planned_cli,
        status=row.lifecycle_status,
        assigned=row.assigned,
        raw_exit=raw_exit,
    )


def _team_traces_cover_trial(
    trial_dir: Path,
    payload: Mapping[str, Any],
    members: Sequence[TrialTeamMember],
    coverage: TeamTraceCoverage,
) -> tuple[bool, float | None, Mapping[str, Any]]:
    """Check disk seat traces against persisted members, hub, and retained summary."""
    usage = parse_team_evidence(trial_dir, payload).usage
    signals = team_inventory_signals(trial_dir, payload)
    raw_retained = payload.get(RETAINED_METRICS_KEY)
    retained: Mapping[str, Any] = (
        raw_retained if isinstance(raw_retained, Mapping) else {}
    )
    expected_seats = {
        row.seat_name
        for row in members
        if _persisted_seat_expects_trace(
            row, raw_exit=_seat_raw_exit(signals.raw_exits, row.seat_name)
        )
    }
    expected_paths = {
        row.trajectory_path for row in members if row.trajectory_path is not None
    }
    retained_trajs = retained.get("trajectories")
    retained_names = (
        {
            entry["name"]
            for entry in retained_trajs
            if isinstance(entry, Mapping)
            and isinstance(entry.get("name"), str)
            and entry["name"]
        }
        if isinstance(retained_trajs, list)
        else set()
    )
    retained_traj_len = len(retained_trajs) if isinstance(retained_trajs, list) else 0
    retained_total = metric_number(retained.get("total_trajectories"), count=True)
    missing_inventory = bool(retained.get("missing_trajectory_inventory"))
    has_inventory = not missing_inventory or (
        (bool(members) or signals.has_explicit_roster)
        and (
            retained_total is None
            or retained_total == 0
            or bool(expected_seats)
            or signals.has_explicit_roster
        )
    )
    whole_traces = (
        coverage.all_seat_traces
        and coverage.priced_count > 0
        and (usage is None or not usage.untraced_seats)
        and expected_seats <= coverage.priced_seats
        and expected_paths <= coverage.priced_paths
        and retained_names <= coverage.priced_origins
        and (retained_total is None or coverage.priced_count >= retained_total)
        and coverage.priced_count >= retained_traj_len
        and has_inventory
    )
    return whole_traces, usage.cost_usd if usage else None, retained


async def backfill_cost_metrics(
    session: AsyncSession,
    *,
    agent_name: str,
    dry_run: bool = False,
    limit: int | None = None,
) -> CostMetricsBackfillReport:
    """Backfill one agent's rows only when ATIF retained an explicit cost."""
    statement = (
        sa.select(Trial)
        .where(Trial.agent_name == agent_name)
        .order_by(Trial.ingested_at, Trial.trial_id)
    )
    if limit is not None:
        statement = statement.limit(limit)
    trials = list(await session.scalars(statement))
    report = CostMetricsBackfillReport(scanned=len(trials))
    members_by_trial = await team_member_inventory(
        session, [t.trial_id for t in trials]
    )

    for trial in trials:
        trial_dir = _local_trial_dir(trial.trial_uri)
        if trial_dir is None:
            report.skipped_unreadable += 1
            continue
        members = members_by_trial.get(trial.trial_id, ())
        is_team = trial.agent_name == TEAM_HARNESS or bool(members)
        if is_team:
            coverage = collect_team_trace_coverage(trial_dir, team=True)
            if coverage is None or coverage.metrics is None:
                report.skipped_unreadable += 1
                continue
            cost = atif_number(coverage.metrics, "total_cost_usd")
            whole_traces, usage_cost, retained = _team_traces_cover_trial(
                trial_dir, trial.harbor_payload, members, coverage
            )
            cost, _, whole = settled_cost(
                (cost, None, whole_traces),
                (usage_cost, None, False),
                (atif_number(retained, "known_cost_usd"), None, False),
            )
            cost = cost if whole else None
            # Ingest compares every source of a team's tokens, so those stay as stored.
            metrics: dict[str, Any] = {}
        else:
            collected = collect_atif_final_metrics(trial_dir, team=False)
            if collected is None:
                report.skipped_unreadable += 1
                continue
            metrics = collected
            cost = atif_number(metrics, "total_cost_usd")
        if cost is None:
            report.skipped_no_cost += 1
            continue

        values = (
            trial.n_input_tokens
            if trial.n_input_tokens is not None
            else atif_count(metrics, "total_prompt_tokens"),
            trial.n_cache_tokens
            if trial.n_cache_tokens is not None
            else atif_count(metrics, "total_cached_tokens"),
            trial.n_output_tokens
            if trial.n_output_tokens is not None
            else atif_count(metrics, "total_completion_tokens"),
        )
        replaceable_false_zero = (
            trial.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
            and trial.cost_usd == 0
        )
        if (
            trial.cost_measurement_source
            not in (
                None,
                CostMeasurementSource.ATIF_FINAL_METRICS,
            )
            and not replaceable_false_zero
        ):
            report.preserved_existing += 1
            continue
        current = (
            trial.cost_usd,
            trial.n_input_tokens,
            trial.n_cache_tokens,
            trial.n_output_tokens,
            trial.cost_measurement_source,
        )
        desired = (
            cost,
            *values,
            CostMeasurementSource.ATIF_FINAL_METRICS,
        )
        attribution = await session.get(CostAttribution, trial.trial_id)
        attribution_current = (
            attribution is not None
            and (
                attribution.cost_usd,
                attribution.n_input_tokens,
                attribution.n_cache_tokens,
                attribution.n_output_tokens,
                attribution.cost_measurement_source,
            )
            == desired
        )
        if current == desired and attribution_current:
            report.already_current += 1
            continue
        if dry_run:
            report.would_update += 1
            continue

        (
            trial.cost_usd,
            trial.n_input_tokens,
            trial.n_cache_tokens,
            trial.n_output_tokens,
            trial.cost_measurement_source,
        ) = desired
        await sync_cost_attribution(session, trial)
        report.updated += 1

    return report
