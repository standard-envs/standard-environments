"""Recover explicit cost measurements from retained local ATIF trajectories."""

from __future__ import annotations

import asyncio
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
from ge_api.services.retained_job_metrics import settled_cost
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_evidence import parse_team_evidence
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    checked_cache_writes,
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
    non_harness = [t.trial_id for t in trials if t.agent_name != TEAM_HARNESS]
    with_members = (
        set(
            await session.scalars(
                sa.select(TrialTeamMember.trial_id)
                .where(TrialTeamMember.trial_id.in_(non_harness))
                .distinct()
            )
        )
        if non_harness
        else set()
    )

    for trial in trials:
        trial_dir = _local_trial_dir(trial.trial_uri)
        if trial_dir is None:
            report.skipped_unreadable += 1
            continue
        is_team = trial.agent_name == TEAM_HARNESS or trial.trial_id in with_members
        metrics = collect_atif_final_metrics(trial_dir, team=is_team)
        if metrics is None:
            report.skipped_unreadable += 1
            continue
        cost = atif_number(metrics, "total_cost_usd")
        if is_team:
            # A seat that worked and left no trace is missing from the traces' sum.
            usage = parse_team_evidence(trial_dir, trial.harbor_payload).usage
            retained = trial.harbor_payload.get(RETAINED_METRICS_KEY) or {}
            cost, _, whole = settled_cost(
                (cost, None, usage is None or not usage.untraced_seats),
                (usage.cost_usd if usage else None, None, False),
                (atif_number(retained, "known_cost_usd"), None, False),
            )
            cost = cost if whole else None
            # Ingest compares every source of a team's tokens, so those stay as stored.
            metrics = {}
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
