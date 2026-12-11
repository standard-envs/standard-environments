"""Time to first token per trial: a gateway-routed job's calls to its own model, each
placed in the one trial whose agent window holds it (ADR-0033)."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import GatewayCallRecord, JobGatewayRoute, Trial
from ge_cli_core.models.model_shapes import serves_model
from ge_core.harbor.step_agents import steps_with_agent

Window = tuple[datetime, datetime]


@dataclass(frozen=True)
class GatewayCall:
    """One job-key call to the job's own model, as its call record stores it."""

    started_at: datetime
    first_token_at: datetime | None
    session: str | None = None
    trial_id: str | None = None


@dataclass(frozen=True)
class TrialTtft:
    """A trial's placed calls: each streamed call's first-token delay, and how many."""

    delays_ms: tuple[float, ...]
    calls: int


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


def place_calls(
    windows: Mapping[UUID, Sequence[Window]], calls: Iterable[GatewayCall]
) -> dict[UUID, list[GatewayCall]]:
    """Each call in the trial it names, else the one whose agent window holds it, else
    the one that holds its session's other calls; any other call is no trial's."""
    named = {str(trial_id): trial_id for trial_id in windows}
    edges = sorted(
        (moment, side, trial_id)
        for trial_id, spans in windows.items()
        for start, end in spans
        for moment, side in ((start, 0), (end, 2))
    )
    active: Counter[UUID] = Counter()
    placed: dict[UUID, list[GatewayCall]] = defaultdict(list)
    sessions: dict[str, set[UUID]] = defaultdict(set)
    shared: list[tuple[GatewayCall, set[UUID]]] = []
    edge = 0
    # A sweep in time: at one instant starts come before calls and ends after them.
    for call in sorted(calls, key=lambda c: c.started_at):
        while edge < len(edges) and edges[edge][:2] < (call.started_at, 1):
            _, side, trial_id = edges[edge]
            active[trial_id] += 1 if side == 0 else -1
            if not active[trial_id]:
                del active[trial_id]
            edge += 1
        given = named.get((call.trial_id or "").lower())
        holders = {given} if given else set(active)
        if len(holders) > 1:
            shared.append((call, holders))
        elif holders:
            (trial_id,) = holders
            placed[trial_id].append(call)
            if call.session:
                sessions[call.session].add(trial_id)
    for call, holders in shared:
        owners = sessions.get(call.session or "", set())
        if len(owners) == 1 and owners <= holders:
            placed[next(iter(owners))].append(call)
    return dict(placed)


def _ttft(calls: Sequence[GatewayCall]) -> TrialTtft:
    """First-token delays of the calls that streamed one after they started."""
    delays = tuple(
        (call.first_token_at - call.started_at).total_seconds() * 1000
        for call in calls
        if call.first_token_at is not None and call.first_token_at >= call.started_at
    )
    return TrialTtft(delays, len(calls))


async def trial_ttft(
    session: AsyncSession, jobs: Collection[UUID]
) -> dict[UUID, TrialTtft]:
    """Each trial's placed calls for the gateway-routed jobs among *jobs*; a job with no
    gateway route reads no call record."""
    routes = {
        str(row.job_id): row.model
        for row in await session.execute(
            sa.select(JobGatewayRoute.job_id, JobGatewayRoute.model).where(
                JobGatewayRoute.job_id == sa.any_(uuid_array(jobs))
            )
        )
    }
    if not routes:
        return {}
    by_job: dict[str, list[GatewayCall]] = defaultdict(list)
    for row in await session.execute(
        sa.select(
            GatewayCallRecord.job_id,
            GatewayCallRecord.model,
            GatewayCallRecord.started_at,
            GatewayCallRecord.first_token_at,
            GatewayCallRecord.session,
            GatewayCallRecord.trial_id,
        ).where(
            GatewayCallRecord.key_kind == "job",
            GatewayCallRecord.job_id == sa.any_(text_array(routes)),
            GatewayCallRecord.started_at.is_not(None),
        )
    ):
        if row.model and serves_model(row.model, routes[row.job_id]):
            by_job[row.job_id].append(
                GatewayCall(
                    row.started_at, row.first_token_at, row.session, row.trial_id
                )
            )
    if not by_job:
        return {}
    windows: dict[str, dict[UUID, list[Window]]] = defaultdict(dict)
    for row in await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            Trial.harbor_payload["agent_execution"].label("agent_execution"),
            Trial.harbor_payload["step_results"].label("step_results"),
        ).where(Trial.job_id == sa.any_(uuid_array(UUID(job) for job in by_job)))
    ):
        windows[str(row.job_id)][row.trial_id] = agent_windows(
            row.agent_execution, row.step_results
        )
    return {
        trial_id: _ttft(calls)
        for job, job_calls in by_job.items()
        for trial_id, calls in place_calls(windows[job], job_calls).items()
    }
