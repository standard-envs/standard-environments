"""The owner's activity view and maintenance for its Zero projection tables."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute
from sqlalchemy.sql.elements import ColumnElement

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    ActivityInFlightCount,
    ActivityInFlightDelta,
    ActivityLaunchBucket,
    Analysis,
    JobSubmission,
    Skill2EnvGeneration,
    TaskQaSession,
)
from ge_api.db.tables.activity import OWNER_AUDIENCE_KEY
from ge_core.ports.runner import RunStatus

# Review note (2026-12-02, STA-220): `ACTIVITY_WINDOW_DAYS = 30` is the widest UI
# window (`WINDOWS = [7, 30]`), not an incident-driven Code rule 12 rate/size cap;
# pruning past 30 days keeps 1-ms launch buckets bounded to supported windows.
ACTIVITY_WINDOW_DAYS = 30
_FOLD_DELTAS_SQL = sa.text("""
WITH taken AS (
    DELETE FROM activity_in_flight_deltas
    RETURNING source_table, source, name, status, delta
),
summed AS (
    SELECT source_table, source, name, status, sum(delta)::integer AS delta
    FROM taken
    GROUP BY source_table, source, name, status
),
upserted AS (
    INSERT INTO activity_in_flight_counts (
        source_table, source, name, status, count, owner_key
    )
    SELECT source_table, source, name, status, delta, :owner_key
    FROM summed
    WHERE delta <> 0
    ON CONFLICT (source_table, source, name, status)
    DO UPDATE SET count = activity_in_flight_counts.count + EXCLUDED.count
)
SELECT COALESCE((SELECT count(*) FROM taken), 0)::integer
""").bindparams(owner_key=OWNER_AUDIENCE_KEY)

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
    oldest_launch_at: datetime | None = None


async def read_activity(session: AsyncSession, since: datetime) -> Activity:
    """Count work in flight now and plugin launches since `since`: one grouped query for
    jobs, and per source one for launches plus one for its in-flight status, if any."""
    count = sa.func.count().label("count")
    by_in_flight: defaultdict[tuple[str, str, str], int] = defaultdict(int)
    for kind, status, n in await session.execute(
        sa.select(JobSubmission.kind, JobSubmission.status, count)
        .where(JobSubmission.status.in_(_ACTIVE_JOBS))
        .group_by(JobSubmission.kind, JobSubmission.status)
    ):
        by_in_flight[("jobs", kind, str(status))] += n
    by_user: defaultdict[tuple[str, str | None], int] = defaultdict(int)
    oldest_launch_at: datetime | None = None
    for source in PLUGIN_USE_SOURCES:
        plugin = source.plugin.label("plugin")
        if source.status is not None and source.in_flight is not None:
            status = source.status.label("status")
            rows = await session.execute(
                sa.select(plugin, status, count)
                .where(source.launched, source.in_flight)
                .group_by(plugin, status)
            )
            for p, s, n in rows:
                by_in_flight[("plugins", p, str(s))] += n
        user = source.user.label("user")
        oldest_expr = sa.func.min(source.created).label("oldest")
        for name, user_id, n, oldest in await session.execute(
            sa.select(plugin, user, count, oldest_expr)
            .where(source.launched, source.created >= since)
            .group_by(plugin, user)
        ):
            by_user[(name, user_id)] += n
            if oldest is not None and (
                oldest_launch_at is None or oldest < oldest_launch_at
            ):
                oldest_launch_at = oldest
    launches: defaultdict[str, int] = defaultdict(int)
    users: defaultdict[str, int] = defaultdict(int)
    for (name, user_id), n in by_user.items():
        launches[name] += n
        users[name] += user_id is not None
    in_flight = [
        InFlight(src, name, st, n) for (src, name, st), n in by_in_flight.items()
    ]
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
        oldest_launch_at=oldest_launch_at,
    )


async def maintain_activity_counts(
    session: AsyncSession, *, now: datetime | None = None
) -> int:
    """Fold pending in-flight deltas and prune 1ms launch buckets past 30 days."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=ACTIVITY_WINDOW_DAYS)
    has_work = await session.scalar(
        sa.select(sa.literal(1)).where(
            sa.or_(
                sa.exists(sa.select(ActivityInFlightDelta.delta_id)),
                sa.exists(
                    sa.select(ActivityLaunchBucket.bucket_at).where(
                        ActivityLaunchBucket.bucket_at < cutoff
                    )
                ),
            )
        )
    )
    if not has_work:
        return 0
    folded = int((await session.scalar(_FOLD_DELTAS_SQL)) or 0)
    if folded:
        await session.execute(
            sa.delete(ActivityInFlightCount).where(ActivityInFlightCount.count <= 0)
        )
    pruned = await session.execute(
        sa.delete(ActivityLaunchBucket).where(ActivityLaunchBucket.bucket_at < cutoff)
    )
    return folded + int(getattr(pruned, "rowcount", 0) or 0)
