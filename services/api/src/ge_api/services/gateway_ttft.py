"""Exact first-token percentiles from attributed gateway calls (ADR-0035)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobGatewayRoute, PluginRunGatewayRoute, Trial
from ge_api.db.tables.gateway_routes import TTFT_CALL_PREDICATE
from ge_core.harbor.step_agents import steps_with_agent
from ge_core.run_plugins import SEAT_ROLE_PREFIX

Window = tuple[datetime, datetime]
Ttft = tuple[float, float]
TTFT_PERCENTILES = (50, 90)
TTFT_METRIC_KEYS = tuple(f"ttft_p{p}_ms" for p in TTFT_PERCENTILES)
_FRACTIONS = ", ".join(str(percentile / 100) for percentile in TTFT_PERCENTILES)

# Keep the job/model pairs and static partial-index predicate together.
_TRIAL_TTFT = sa.text(f"""
    WITH spans AS MATERIALIZED (
        SELECT * FROM unnest(:span_jobs, :span_trials, :starts, :ends)
            AS s(job_id, trial_id, started_at, finished_at)
    ), named AS (
        SELECT DISTINCT job_id, trial_id FROM spans
    ), routed AS (
        SELECT job_id, trial_id, session, started_at,
            extract(epoch FROM first_token_at - started_at)::double precision * 1000
                AS delay_ms,
            bool_or(first_token_at >= started_at) OVER (PARTITION BY job_id, session)
                AS has_sample
        FROM gateway_call_records
        WHERE (job_id, model) IN (SELECT unnest(:job_ids), unnest(:models))
            AND {TTFT_CALL_PREDICATE}
    ), assigned AS MATERIALIZED (
        SELECT c.job_id, c.session, c.started_at, c.delay_ms,
            coalesce(n.trial_id, CASE WHEN w.first = w.last THEN w.first END)
                AS trial_id
        FROM routed c
        LEFT JOIN named n ON n.job_id = c.job_id AND n.trial_id = lower(c.trial_id)
        LEFT JOIN LATERAL (
            SELECT min(s.trial_id) AS first, max(s.trial_id) AS last
            FROM spans s
            WHERE n.trial_id IS NULL AND s.job_id = c.job_id
                AND c.started_at BETWEEN s.started_at AND s.finished_at
        ) w ON true
        WHERE c.has_sample
    ), owners AS (
        SELECT job_id, session, min(trial_id) AS trial_id
        FROM assigned
        WHERE session <> '' AND trial_id IS NOT NULL
        GROUP BY job_id, session
        HAVING min(trial_id) = max(trial_id)
    )
    SELECT a.job_id, cast(coalesce(a.trial_id, o.trial_id) AS uuid) AS trial_id,
        percentile_cont(ARRAY[{_FRACTIONS}]::double precision[])
            WITHIN GROUP (ORDER BY a.delay_ms) AS percentiles
    FROM assigned a
    LEFT JOIN owners o ON a.trial_id IS NULL
        AND o.job_id = a.job_id AND o.session = a.session
        AND EXISTS (
            SELECT 1 FROM spans s
            WHERE s.job_id = a.job_id AND s.trial_id = o.trial_id
                AND a.started_at BETWEEN s.started_at AND s.finished_at
        )
    WHERE a.delay_ms >= 0 AND coalesce(a.trial_id, o.trial_id) IS NOT NULL
    GROUP BY a.job_id, coalesce(a.trial_id, o.trial_id)
""").bindparams(
    sa.bindparam("job_ids", type_=sa.ARRAY(sa.Text)),
    sa.bindparam("models", type_=sa.ARRAY(sa.Text)),
    sa.bindparam("span_jobs", type_=sa.ARRAY(sa.Text)),
    sa.bindparam("span_trials", type_=sa.ARRAY(sa.Text)),
    sa.bindparam("starts", type_=sa.ARRAY(sa.DateTime(timezone=True))),
    sa.bindparam("ends", type_=sa.ARRAY(sa.DateTime(timezone=True))),
)


def _instant(value: Any) -> datetime | None:
    """An ISO timestamp from Harbor's payload, read as UTC when it names no zone."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _window(timing: Any) -> Window | None:
    """One Harbor `TimingInfo` as an ordered span; anything else is no window."""
    if not isinstance(timing, Mapping):
        return None
    start, end = _instant(timing.get("started_at")), _instant(timing.get("finished_at"))
    return (start, end) if start and end and start <= end else None


def agent_windows(agent_execution: Any, step_results: Any) -> list[Window]:
    """The trial's agent phase, else each agent-running step's, as the agent time
    row reads them."""
    whole = _window(agent_execution)
    if whole or not isinstance(step_results, list):
        return [whole] if whole else []
    steps = steps_with_agent(step_results)
    spans = (_window(s.get("agent_execution")) for s in steps if isinstance(s, Mapping))
    return [span for span in spans if span]


async def trial_ttft(session: AsyncSession, jobs: Collection[UUID]) -> dict[UUID, Ttft]:
    """Read p50 and p90 for each trial with a placed stream to its job's own model."""
    # LiteLLM 1.109.0 resolves key aliases before routing and records the routed
    # model group, so team short names are already the model or deployment alias.
    routes = {
        (str(row.job_id), model)
        for row in await session.execute(
            sa.select(
                JobGatewayRoute.job_id,
                JobGatewayRoute.model,
                JobGatewayRoute.deployment_alias,
            ).where(JobGatewayRoute.job_id == sa.any_(uuid_array(jobs)))
        )
        for model in (row.model, row.deployment_alias)
        if model
    }
    by_job = {UUID(job): {job} for job, _ in routes}
    rows = await _routed_ttft(session, routes, by_job)
    return {row.trial_id: (row.percentiles[0], row.percentiles[1]) for row in rows}


async def seat_ttft(
    session: AsyncSession, jobs: Collection[UUID]
) -> dict[tuple[UUID, str], Ttft]:
    """Read first-token percentiles per trial and seat using each role's gateway ID."""
    route = PluginRunGatewayRoute
    seats: dict[str, str] = {}
    by_job: dict[UUID, set[str]] = defaultdict(set)
    routes: set[tuple[str, str]] = set()
    for row in await session.execute(
        sa.select(
            route.run_id,
            route.role,
            route.route_id,
            route.model,
            route.deployment_alias,
        ).where(
            route.run_id == sa.any_(uuid_array(jobs)),
            route.role.startswith(SEAT_ROLE_PREFIX),
        )
    ):
        key = str(row.route_id)
        seats[key] = row.role.removeprefix(SEAT_ROLE_PREFIX)
        by_job[row.run_id].add(key)
        routes.update((key, name) for name in (row.model, row.deployment_alias) if name)
    rows = await _routed_ttft(session, routes, by_job)
    return {
        (row.trial_id, seats[row.job_id]): (row.percentiles[0], row.percentiles[1])
        for row in rows
    }


async def _routed_ttft(
    session: AsyncSession, routes: set[tuple[str, str]], by_job: Mapping[UUID, set[str]]
) -> Iterable[sa.Row[Any]]:
    """Bind each trial window to the gateway IDs of its job's routes."""
    if not routes:
        return []

    job_ids, models = zip(*sorted(routes), strict=True)
    spans: list[tuple[str, str, datetime | None, datetime | None]] = []
    for row in await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            Trial.harbor_payload["agent_execution"].label("agent_execution"),
            Trial.harbor_payload["step_results"].label("step_results"),
        ).where(Trial.job_id == sa.any_(uuid_array(by_job)))
    ):
        windows = agent_windows(row.agent_execution, row.step_results)
        for job in by_job[row.job_id]:
            trial = str(row.trial_id)
            if windows:
                spans.extend((job, trial, start, end) for start, end in windows)
            else:
                spans.append((job, trial, None, None))
    if not spans:
        return []
    span_jobs, span_trials, starts, ends = zip(*spans, strict=True)
    return await session.execute(
        _TRIAL_TTFT,
        {
            "job_ids": list(job_ids),
            "models": list(models),
            "span_jobs": list(span_jobs),
            "span_trials": list(span_trials),
            "starts": list(starts),
            "ends": list(ends),
        },
    )
