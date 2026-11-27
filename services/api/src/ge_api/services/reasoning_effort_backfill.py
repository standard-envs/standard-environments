"""Store the level each default trial's own session log states."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ConfigurationObservedEfforts, Trial
from ge_api.services.effective_effort import record_observed_efforts
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    RETAINED_REASONING_EFFORTS_KEY,
)
from ge_api.services.live_changes import notify_leaderboard_pages
from ge_api.services.payload_patch import patch_payload
from ge_api.services.retained_agent_metadata import _effort_scan
from ge_api.services.trial_artifacts import (
    Resolve,
    ResolvedTrialArtifacts,
    open_run_file_download,
    run_file_pages,
)
from ge_core.models.model_providers import MODEL_PROVIDERS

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


def _default_trials(harnesses: list[str]) -> tuple[Any, ...]:
    """A default request with no level stored on a logging harness (an empty list means
    the logs were read), or with stored levels its digest does not hold yet."""
    stored = Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY]
    # A digest row ends the copy: one default trial retains a level (2026-11-09) and
    # ingest records the rest, so no digest has a second level left to merge.
    uncopied = sa.and_(
        stored != sa.text("'[]'::jsonb"),
        Trial.evaluation_config_digest.is_not(None),
        ~sa.exists().where(
            ConfigurationObservedEfforts.config_digest == Trial.evaluation_config_digest
        ),
    )
    unread = sa.and_(
        Trial.agent_name.in_(harnesses),
        ~Trial.harbor_payload.has_key(RETAINED_REASONING_EFFORTS_KEY),
    )
    return (
        Trial.evaluation_config["reasoning_effort"].astext == PROVIDER_DEFAULT,
        sa.or_(unread, uncopied),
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
    scan = _effort_scan(harness)
    if scan is None:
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
    read = 0
    for path in logs:
        download = open_run_file_download(resolved, path)
        if download is None:
            continue
        read += 1
        for event in _json_lines(download.chunks):
            scan.read(event)
    return scan.decided() if read else None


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
    """Read each default trial's session logs a page at a time and store the levels
    they state on the trial and its digest; `dry_run` reads and reports only."""
    where = _default_trials(logging_harnesses())
    found: list[UUID] = []
    none_stated: list[UUID] = []
    unreadable: list[UUID] = []
    failed: list[UUID] = []
    done = 0
    cursor = after
    labelled: set[str] = set()
    while limit is None or done < limit:
        take = PAGE_SIZE if limit is None else min(PAGE_SIZE, limit - done)
        query = sa.select(
            Trial.trial_id,
            Trial.agent_name,
            Trial.evaluation_config_digest,
            Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY].label("retained"),
        ).where(*where)
        if cursor is not None:
            query = query.where(Trial.trial_id > cursor)
        rows = (await session.execute(query.order_by(Trial.trial_id).limit(take))).all()
        if not rows:
            break
        # A slow artifact read must not hold the page's transaction open.
        await session.commit()
        to_read = [row for row in rows if not row.retained]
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
            if row.retained:
                found.append(row.trial_id)
                if not dry_run:
                    if await record_observed_efforts(
                        session, row.evaluation_config_digest, row.retained
                    ):
                        labelled.add(row.evaluation_config_digest)
                    await session.commit()
                continue
            levels = read[row.trial_id]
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
                    if await _store(session, row, sorted(levels)):
                        labelled.add(row.evaluation_config_digest)
                    await session.commit()
        done += len(rows)
        cursor = rows[-1].trial_id
    # One wake per call, after the rows' own commits, even if reads failed. A call that
    # raises before the next commit sends none; its levels show at a page's next read.
    await notify_leaderboard_pages(session, configs=labelled)
    await session.commit()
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
