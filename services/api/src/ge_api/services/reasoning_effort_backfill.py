"""Store the level each default trial ran at: its session log's, else its route's."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    ConfigurationObservedEfforts,
    JobGatewayRoute,
    JobSubmission,
    Trial,
    TrialOutcome,
    TrialTeamMember,
)
from ge_api.services.effective_effort import (
    observed_team_levels,
    record_observed_efforts,
    team_seats_for,
)
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    PUBLIC_REASONING_EFFORTS,
    RETAINED_REASONING_EFFORTS_KEY,
    accepted_reasoning_efforts,
)
from ge_api.services.live_changes import notify_leaderboard_pages
from ge_api.services.payload_patch import patch_payload
from ge_api.services.retained_agent_metadata import _effort_scan, _EffortScan
from ge_api.services.trial_artifacts import (
    Resolve,
    ResolvedTrialArtifacts,
    open_run_file_download,
    run_file_pages,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.team_evidence import LEVEL_SEPARATOR

logger = logging.getLogger(__name__)

#: Trials read and committed together, and how many read at once: a backfill goes a few
#: at a time (a burst of copies took Cloud SQL past 87% memory, 2026-10-30).
PAGE_SIZE = 25
READ_CONCURRENCY = 2
#: A session log in a retained run folder: the main trial's, a step's, a subagent's.
SESSION_LOG = re.compile(r"(?:^|/)agent/sessions/.+\.jsonl")


@dataclass(frozen=True, slots=True)
class ReasoningEffortBackfillReport:
    """What one run read, found and left."""

    considered: int = 0
    #: A level was stored; their digests gained a row where one was new.
    found: list[UUID] = field(default_factory=list)
    #: The logs state no level; stored as an empty list, so no run reads them twice.
    none_stated: list[UUID] = field(default_factory=list)
    #: The trial keeps no readable session log (purged, or never shipped).
    unreadable: list[UUID] = field(default_factory=list)
    failed: list[UUID] = field(default_factory=list)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


def logging_harnesses() -> list[str]:
    """The harnesses whose registry row names session-log effort fields."""
    rows = [r for r in MODEL_PROVIDERS.values() if r.effort_log_fields]
    return sorted({r.harness for r in rows if r.harness})


def route_default() -> sa.ScalarSelect[Any]:
    """The default the agent's route froze with: the regrade's source job's, else the
    trial's own job's, by primary key."""
    source = (
        sa.select(JobSubmission.source_agent_job_id)
        .where(JobSubmission.job_id == Trial.job_id)
        .correlate(Trial)
        .scalar_subquery()
    )
    return (
        sa.select(JobGatewayRoute.model_default_reasoning_effort)
        .where(JobGatewayRoute.job_id == sa.func.coalesce(source, Trial.job_id))
        .correlate(Trial)
        .scalar_subquery()
    )


def source_trial_id(job_id: Any, *, root: bool = False) -> sa.ColumnElement[Any]:
    """A regrade's retry parent or its agent job's trial. A team takes the parent's
    projected root when available so a second grade still finds the run's seats."""
    parent = JobSubmission.retry_of_trial_id
    retry_query: sa.Select[Any] = sa.select(parent)
    if root:
        retry_query = sa.select(
            sa.func.coalesce(TrialOutcome.root_trial_id, parent)
        ).join_from(
            JobSubmission, TrialOutcome, TrialOutcome.trial_id == parent, isouter=True
        )
    retry = (
        retry_query.where(JobSubmission.job_id == job_id)
        .correlate(Trial)
        .scalar_subquery()
    )
    agent_job = (
        sa.select(JobSubmission.source_agent_job_id)
        .where(JobSubmission.job_id == job_id)
        .correlate(Trial)
        .scalar_subquery()
    )
    source = aliased(Trial)
    by_job = (
        sa.select(source.trial_id)
        .where(source.job_id == agent_job)
        .order_by(source.trial_id)
        .limit(1)
        .correlate(Trial)
        .scalar_subquery()
    )
    return sa.func.coalesce(retry, by_job)


def _of_source(
    pick: Callable[[Any], Any], *, root: bool = False
) -> sa.ScalarSelect[Any]:
    """A value `pick` takes from a trial's regrade source trial, by primary key."""
    source = aliased(Trial)
    return (
        sa.select(pick(source))
        .where(source.trial_id == source_trial_id(Trial.job_id, root=root))
        .correlate(Trial)
        .scalar_subquery()
    )


def source_levels(*, root: bool = False) -> sa.ScalarSelect[Any]:
    """A regrade's source trial's stored levels, by primary key."""
    return _of_source(
        lambda t: t.harbor_payload[RETAINED_REASONING_EFFORTS_KEY], root=root
    )


def unlogged_levels(
    source: object, route: str | None, source_read: object = None
) -> set[str]:
    """What ran when a trial's own logs name no level: its regrade source's stored or
    just-read logged levels, else its route's stated default."""
    if isinstance(source, list) and source:
        return {str(level) for level in source}
    if isinstance(source_read, set) and source_read:
        return source_read
    return {route} if route else set()


class _SourceRow(NamedTuple):
    """A regrade's source trial, read like a page row."""

    trial_id: UUID
    agent_name: str


def needs_no_log(retained: object, agent_name: str, harnesses: list[str]) -> bool:
    """Whether a routed trial takes its route's level unread: its logs were read and
    stated none, or its harness writes no level to read."""
    return retained == [] or (retained is None and agent_name not in harnesses)


def _accepted_seat_level(level: Any) -> sa.ColumnElement[bool]:
    """Match team_levels for the observed CLI or its planned fallback."""
    with local_litellm_model_cost_map():
        from harbor.agents.factory import AgentFactory

        harnesses = {name.value for name in AgentFactory._AGENT_MAP}
    harnesses.update(binding.name for binding in CUSTOM_AGENT_BINDINGS)
    cli = sa.func.coalesce(TrialTeamMember.observed_cli, TrialTeamMember.planned_cli)
    public = PUBLIC_REASONING_EFFORTS - {PROVIDER_DEFAULT}
    accepted = [level.in_(sorted(public))]
    for harness in sorted(harnesses):
        extra = accepted_reasoning_efforts(harness) - public - {PROVIDER_DEFAULT}
        if extra:
            accepted.append(sa.and_(cli == harness, level.in_(sorted(extra))))
    return sa.or_(*accepted)


def _default_trials(harnesses: list[str]) -> tuple[Any, ...]:
    """A default request with no level stored on a logging harness or where its route
    states one, or with stored levels its digest does not hold yet."""
    stored = Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY]
    efforts = ConfigurationObservedEfforts
    member = TrialTeamMember
    run = sa.func.coalesce(source_trial_id(Trial.job_id, root=True), Trial.trial_id)
    has_members = sa.exists().where(member.trial_id == run).correlate(Trial)
    sourced = source_levels()
    uncopied = sa.and_(
        stored != sa.text("'[]'::jsonb"),
        Trial.evaluation_config_digest.is_not(None),
        ~sa.exists().where(efforts.config_digest == Trial.evaluation_config_digest),
    )
    # A team's digest can hold some logs and still lack another seat's levels.
    owner = aliased(Trial)
    logged = owner.harbor_payload[RETAINED_REASONING_EFFORTS_KEY]
    recorded = sa.func.coalesce(efforts.efforts, sa.text("ARRAY[]::text[]"))
    observed = sa.func.string_to_array(member.observed_reasoning, LEVEL_SEPARATOR)
    level = sa.func.unnest(observed).column_valued("seat_level")
    missing_level = sa.exists(
        sa.select(1)
        .where(_accepted_seat_level(level), level != sa.all_(recorded))
        .correlate(member, efforts)
    )
    missing_seat = sa.exists(
        sa.select(1)
        .select_from(member)
        .join(owner, owner.trial_id == member.trial_id)
        .outerjoin(efforts, efforts.config_digest == Trial.evaluation_config_digest)
        .where(
            member.trial_id == run,
            sa.or_(
                missing_level,
                ~sa.func.to_jsonb(recorded).bool_op("@>")(logged - PROVIDER_DEFAULT),
            ),
        )
        .correlate(Trial)
    )
    unread = sa.and_(
        Trial.agent_name.in_(harnesses),
        ~Trial.harbor_payload.has_key(RETAINED_REASONING_EFFORTS_KEY),
    )
    routed = sa.and_(
        sa.or_(
            route_default().is_not(None),
            sa.and_(sourced.is_not(None), sourced != sa.text("'[]'::jsonb")),
        ),
        sa.or_(
            stored == sa.text("'[]'::jsonb"),
            ~Trial.harbor_payload.has_key(RETAINED_REASONING_EFFORTS_KEY),
        ),
    )
    return (
        Trial.evaluation_config["reasoning_effort"].astext == PROVIDER_DEFAULT,
        sa.or_(missing_seat, sa.and_(~has_members, sa.or_(unread, uncopied, routed))),
    )


def _json_lines(chunks: Iterable[str | bytes]) -> Iterator[dict[str, Any]]:
    """Each whole line of a stream that is a JSON object; any other is skipped."""
    buffer = ""
    for chunk in chunks:
        buffer += chunk if isinstance(chunk, str) else chunk.decode("utf-8", "replace")
        *lines, buffer = buffer.split("\n")
        for line in lines:
            yield from _event(line)
    yield from _event(buffer)


def _event(line: str) -> Iterator[dict[str, Any]]:
    """The JSON object a line holds, if it holds one."""
    try:
        event = json.loads(line)
    except ValueError:
        return
    if isinstance(event, dict):
        yield event


def logged_levels(resolved: ResolvedTrialArtifacts, harness: str) -> set[str] | None:
    """The levels this trial's session logs state, read as the files route serves them
    (streamed and scrubbed); None when it keeps no session log. Blocking."""
    blank = _effort_scan(harness)
    if blank is None:
        return None
    # No directory lists the whole run folder, nested `agent/sessions/` logs included.
    # Of the 452 trials this reads, 6 pass the 5,000-file cap and none keeps a log past
    # it (production, 2026-11-09). The set is closed: new launches must name a level or
    # store it at ingest. `test_the_backfill_stores_levels_only_on_default_trials`.
    logs = [
        f.path
        for f in run_file_pages(resolved)(None).files
        if f.downloadable and SESSION_LOG.search(f.path)
    ]
    # Each agent folder decides for itself, as at ingest.
    scans = defaultdict[str, _EffortScan](
        lambda: _EffortScan(blank.harness, blank.fields)
    )
    for path in logs:
        download = open_run_file_download(resolved, path)
        if download is None:
            continue
        scan = scans[path.partition("agent/sessions/")[0]]
        for event in _json_lines(download.chunks):
            scan.read(event)
    levels = {level for scan in scans.values() for level in scan.decided()}
    return levels if scans else None


async def _levels_of(resolve: Resolve, trial_id: UUID, harness: str) -> set[str] | None:
    """One trial's logged levels, read on a worker thread; None when it has no logs."""
    resolved = await resolve(trial_id)
    if resolved is None:
        return None
    try:
        return await asyncio.to_thread(logged_levels, resolved, harness)
    finally:
        await resolved.aclose()


async def _read_page(
    resolve: Resolve, rows: Sequence[Any], concurrency: int
) -> list[set[str] | None | BaseException]:
    """Each trial's levels, `concurrency` at a time; a failed read is its exception."""
    gate = asyncio.Semaphore(concurrency)

    async def one(row: Any) -> set[str] | None:
        """Read one trial inside the gate."""
        async with gate:
            return await _levels_of(resolve, row.trial_id, row.agent_name)

    return await asyncio.gather(*(one(row) for row in rows), return_exceptions=True)


async def backfill_reasoning_efforts(
    session: AsyncSession,
    resolve: Resolve,
    *,
    limit: int | None = None,
    after: UUID | None = None,
    dry_run: bool = False,
    concurrency: int = READ_CONCURRENCY,
) -> ReasoningEffortBackfillReport:
    """Store each default trial's levels a page at a time, on the trial and its digest:
    its logs', else its route's stated default; `dry_run` reads and reports only."""
    harnesses = logging_harnesses()
    where = _default_trials(harnesses)
    found: list[UUID] = []
    none_stated: list[UUID] = []
    unreadable: list[UUID] = []
    failed: list[UUID] = []
    done = 0
    cursor = after
    while limit is None or done < limit:
        take = PAGE_SIZE if limit is None else min(PAGE_SIZE, limit - done)
        query = sa.select(
            Trial.trial_id,
            Trial.agent_name,
            Trial.evaluation_config_digest,
            Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY].label("retained"),
            route_default().label("route"),
            source_levels().label("source"),
            source_levels(root=True).label("run_logs"),
            source_trial_id(Trial.job_id).label("source_trial"),
            _of_source(lambda t: t.agent_name).label("source_harness"),
            team_seats_for(
                sa.func.coalesce(
                    source_trial_id(Trial.job_id, root=True), Trial.trial_id
                )
            ).label("seats"),
        ).where(*where)
        if cursor is not None:
            query = query.where(Trial.trial_id > cursor)
        rows = (await session.execute(query.order_by(Trial.trial_id).limit(take))).all()
        if not rows:
            break
        # A slow artifact read must not hold the page's transaction open.
        await session.commit()
        teams = {
            row.trial_id: observed_team_levels(
                row.seats, (row.run_logs if row.source_trial else row.retained) or ()
            )
            for row in rows
            if row.seats
        }
        # A source not backfilled yet is read now, so its regrade never stores the route
        # default where the source's own logs name a level.
        pending = [
            r
            for r in rows
            if r.trial_id not in teams
            and not r.retained
            and r.source is None
            and r.source_trial is not None
        ]
        sources = dict(
            zip(
                (row.trial_id for row in pending),
                await _read_page(
                    resolve,
                    [_SourceRow(r.source_trial, r.source_harness) for r in pending],
                    concurrency,
                ),
                strict=True,
            )
        )
        fallbacks = {
            row.trial_id: unlogged_levels(
                row.source, row.route, sources.get(row.trial_id)
            )
            for row in rows
        }
        unread = {
            row.trial_id
            for row in rows
            if fallbacks[row.trial_id]
            and needs_no_log(row.retained, row.agent_name, harnesses)
        }
        to_read = [
            r
            for r in rows
            if not r.retained and r.trial_id not in unread and r.trial_id not in teams
        ]
        read = dict(
            zip(
                (row.trial_id for row in to_read),
                await _read_page(resolve, to_read, concurrency),
                strict=True,
            )
        )
        # Each row commits alone, so a digest row is never held while a later trial's
        # lock is awaited, which a writer holding that trial could deadlock with.
        for row in rows:
            if row.retained or row.trial_id in teams:
                known = teams.get(row.trial_id, row.retained)
                (found if known else none_stated).append(row.trial_id)
                if not dry_run and known:
                    added = await record_observed_efforts(
                        session, row.evaluation_config_digest, known
                    )
                    await _commit_row(session, row.evaluation_config_digest, added)
                continue
            # The source run's log or the route says what ran when no log names a level.
            fallback = fallbacks[row.trial_id]
            source_read = sources.get(row.trial_id)
            levels: set[str] | None | BaseException
            if isinstance(source_read, BaseException):
                levels = source_read
            elif row.trial_id in unread:
                levels = fallback
            else:
                levels = read[row.trial_id]
            if fallback and not isinstance(levels, BaseException) and not levels:
                levels = fallback
            if isinstance(levels, BaseException):
                logger.error(
                    "effort backfill read failed for %s: %s", row.trial_id, levels
                )
                failed.append(row.trial_id)
            elif levels is None:
                unreadable.append(row.trial_id)
            else:
                (found if levels else none_stated).append(row.trial_id)
                if not dry_run:
                    added = await _store(session, row, sorted(levels))
                    await _commit_row(session, row.evaluation_config_digest, added)
        done += len(rows)
        cursor = rows[-1].trial_id
    more = await session.scalar(
        sa.select(sa.exists().where(*where, Trial.trial_id > (cursor or UUID(int=0))))
    )
    return ReasoningEffortBackfillReport(
        considered=done,
        found=found,
        none_stated=none_stated,
        unreadable=unreadable,
        failed=failed,
        last_trial_id=cursor,
        page_exhausted=not more,
    )


async def _commit_row(session: AsyncSession, digest: str, added: bool) -> None:
    """Commit a row's write, with its digest's page wake when it added a level."""
    if added:
        await notify_leaderboard_pages(session, configs={digest})
    await session.commit()


async def _store(session: AsyncSession, row: Any, levels: list[str]) -> bool:
    """Put the levels under the trial's digest, when it has any, and on the trial;
    True when the digest gained a level."""
    trial = await session.get(Trial, row.trial_id)
    if trial is None:
        return False
    # Trial row first, as ingest and receipt replay write them, so none lock oppositely.
    await patch_payload(session, trial, {RETAINED_REASONING_EFFORTS_KEY: levels})
    if levels and row.evaluation_config_digest:
        return await record_observed_efforts(
            session, row.evaluation_config_digest, levels
        )
    return False
