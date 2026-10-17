"""Recover explicit cost measurements from retained local ATIF trajectories."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CostAttribution, Trial
from ge_api.services.results import (
    atif_count,
    atif_number,
    collect_atif_final_metrics,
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


def _local_trial_dir(uri: str | None) -> Path | None:
    if not uri:
        return None
    parsed = urlsplit(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    return Path(unquote(parsed.path))


async def sync_cost_attribution(session: AsyncSession, trial: Trial) -> None:
    """Make the trial's cost attribution match its cost, token counts and measurement
    source, creating the row when the trial has none."""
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

    for trial in trials:
        trial_dir = _local_trial_dir(trial.trial_uri)
        if trial_dir is None:
            report.skipped_unreadable += 1
            continue
        metrics = collect_atif_final_metrics(trial_dir)
        if metrics is None:
            report.skipped_unreadable += 1
            continue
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
