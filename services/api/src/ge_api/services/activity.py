"""The owner's activity view: work in flight and plugin launches, read from rows the
platform already writes; it adds no table and writes nothing."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute
from sqlalchemy.sql.elements import ColumnElement

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, Skill2EnvGeneration, TaskQaSession
from ge_core.ports.runner import RunStatus

_ACTIVE_JOBS = (RunStatus.PENDING, RunStatus.RUNNING)
#: A mapped column or a SQL expression; a source row may name either.
_Expr = ColumnElement[Any] | QueryableAttribute[Any]


@dataclass(frozen=True)
class PluginUseSource:
    """One table that records a plugin launch: which plugin, who, when, and,
    when its own row says so, whether that launch is still running."""

    plugin: _Expr
    user: _Expr
    created: _Expr
    status: _Expr | None
    in_flight: ColumnElement[bool] | None
    launched: ColumnElement[bool] = sa.true()


#: Every table a plugin launch writes; the next one is a row here.
PLUGIN_USE_SOURCES: tuple[PluginUseSource, ...] = (
    # A run plugin's `producer` is `<plugin>@<version>`. An upload has no agent and
    # plugin_runs refuses a launch without one, so `agent` marks a launch.
    PluginUseSource(
        plugin=sa.func.split_part(Analysis.producer, "@", 1),
        user=Analysis.submitted_by,
        created=Analysis.created_at,
        status=Analysis.status,
        in_flight=Analysis.status == AnalysisStatus.QUEUED,
        launched=Analysis.agent.is_not(None),
    ),
    # Conversational plugins (task QA, benchmark builder): one session per chat.
    PluginUseSource(
        plugin=TaskQaSession.plugin,
        user=TaskQaSession.owner_id,
        created=TaskQaSession.created_at,
        status=TaskQaSession.status,
        in_flight=TaskQaSession.status.in_(("queued", "starting", "running")),
    ),
    # Skill2env ran as a job; since its 2026-11-21 removal it counts launches only.
    PluginUseSource(
        plugin=sa.literal("skill2env"),
        user=Skill2EnvGeneration.owner_id,
        created=Skill2EnvGeneration.created_at,
        status=None,
        in_flight=None,
    ),
)


@dataclass(frozen=True)
class InFlight:
    """A count of running work: a job kind or a plugin, in one status."""

    source: str
    name: str
    status: str
    count: int


@dataclass(frozen=True)
class PluginUse:
    """Launches of one plugin in the window, and how many accounts launched it."""

    plugin: str
    launches: int
    users: int


@dataclass(frozen=True)
class PluginUserUse:
    """Launches of one plugin by one account; None for an account deleted since."""

    plugin: str
    user_id: str | None
    launches: int


@dataclass(frozen=True)
class Activity:
    """The owner's activity view at one read."""

    in_flight: list[InFlight]
    plugin_use: list[PluginUse]
    plugin_use_by_user: list[PluginUserUse]


async def read_activity(session: AsyncSession, since: datetime) -> Activity:
    """Count work in flight now and plugin launches since `since`: one grouped query for
    jobs, and per source one for launches plus one for its in-flight status, if any."""
    count = sa.func.count().label("count")
    in_flight = [
        InFlight("jobs", kind, str(status), n)
        for kind, status, n in await session.execute(
            sa.select(JobSubmission.kind, JobSubmission.status, count)
            .where(JobSubmission.status.in_(_ACTIVE_JOBS))
            .group_by(JobSubmission.kind, JobSubmission.status)
        )
    ]
    by_user: defaultdict[tuple[str, str | None], int] = defaultdict(int)
    for source in PLUGIN_USE_SOURCES:
        plugin = source.plugin.label("plugin")
        if source.status is not None and source.in_flight is not None:
            status = source.status.label("status")
            rows = await session.execute(
                sa.select(plugin, status, count)
                .where(source.launched, source.in_flight)
                .group_by(plugin, status)
            )
            in_flight += [InFlight("plugins", p, str(s), n) for p, s, n in rows]
        user = source.user.label("user")
        for name, user_id, n in await session.execute(
            sa.select(plugin, user, count)
            .where(source.launched, source.created >= since)
            .group_by(plugin, user)
        ):
            by_user[(name, user_id)] += n
    launches: defaultdict[str, int] = defaultdict(int)
    users: defaultdict[str, int] = defaultdict(int)
    for (name, user_id), n in by_user.items():
        launches[name] += n
        users[name] += user_id is not None
    return Activity(
        in_flight=sorted(
            in_flight, key=lambda row: (row.source, -row.count, row.name, row.status)
        ),
        plugin_use=sorted(
            (PluginUse(name, n, users[name]) for name, n in launches.items()),
            key=lambda row: (-row.launches, row.plugin),
        ),
        plugin_use_by_user=sorted(
            (PluginUserUse(p, u, n) for (p, u), n in by_user.items()),
            key=lambda row: (row.plugin, -row.launches, row.user_id or ""),
        ),
    )
