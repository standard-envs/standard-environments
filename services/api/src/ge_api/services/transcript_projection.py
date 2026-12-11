"""SN-U7b: a finished trial's transcript re-fold (181), kept as one row: the live
stream's close stores it, and a trial nobody watched gets it on its first view."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import overload
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TrialTranscriptProjection
from ge_api.services.trial_artifacts import (
    ProjectedTranscriptRead,
    projection_eligible,
)
from ge_cli_core.scrubber import scrub_structure

logger = logging.getLogger(__name__)

#: The fold's shape. Raise it when the fold changes so stored rows are recomputed.
TRANSCRIPT_PROJECTION_VERSION = 2

#: Whole-transcript re-folds are CPU and memory heavy; two run at once per
#: process, the rest queue (PR 243, Codex security finding).
PROJECTION_SLOTS = asyncio.Semaphore(2)


async def run_in_projection_slot[T](work: Callable[[], T]) -> T:
    """Run blocking *work* in a thread under a projection slot; a cancelled caller
    keeps the slot until the thread ends, since a thread cannot be stopped."""
    async with PROJECTION_SLOTS:
        return await _finish_projection_operation(asyncio.to_thread(work))


async def run_read_in_projection_slot[T, R](
    read: Callable[[], Awaitable[T]], project: Callable[[T], R]
) -> R:
    """Hold one permit through the read and projection, draining in-flight work
    before releasing it on cancellation."""
    async with PROJECTION_SLOTS:
        data = await _finish_projection_operation(read())
        return await _finish_projection_operation(asyncio.to_thread(project, data))


async def _finish_projection_operation[T](operation: Awaitable[T]) -> T:
    """Drain an active storage read or worker before propagating cancellation."""
    worker = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        with suppress(Exception, asyncio.CancelledError):
            worker.result()
        raise


async def stored_projection(
    session: AsyncSession, trial_id: UUID
) -> tuple[bool, ProjectedTranscriptRead | None]:
    """(whether the trial has a row, its projection); a row with no document
    records that the trial was looked at and is not eligible."""
    row = await session.get(TrialTranscriptProjection, trial_id)
    if row is None or row.version != TRANSCRIPT_PROJECTION_VERSION:
        return False, None
    if row.document is None:
        return True, None
    return True, ProjectedTranscriptRead.model_validate(row.document)


async def stale_projection(
    session: AsyncSession, trial_id: UUID
) -> ProjectedTranscriptRead | None:
    """An older stored document, for a trial whose source files are gone."""
    row = await session.get(TrialTranscriptProjection, trial_id)
    if (
        row is None
        or row.version == TRANSCRIPT_PROJECTION_VERSION
        or row.document is None
    ):
        return None
    return ProjectedTranscriptRead.model_validate(row.document)


async def record_projection(
    session: AsyncSession, trial_id: UUID, projected: ProjectedTranscriptRead | None
) -> None:
    """Keep *projected* as the trial's row; a stored document stands, a document
    replaces a not-eligible row, and a trial not yet ingested gets none."""
    document = None if projected is None else projected.model_dump(mode="json")
    statement = pg_insert(TrialTranscriptProjection).values(
        trial_id=trial_id, document=document, version=TRANSCRIPT_PROJECTION_VERSION
    )
    if document is None:
        # A negative result refreshes a negative row, never a stored document.
        statement = statement.on_conflict_do_update(
            index_elements=["trial_id"],
            set_={"version": statement.excluded.version},
            where=sa.and_(
                TrialTranscriptProjection.version < statement.excluded.version,
                sa.func.coalesce(
                    sa.func.jsonb_typeof(TrialTranscriptProjection.document), "null"
                )
                == "null",
            ),
        )
    else:
        statement = statement.on_conflict_do_update(
            index_elements=["trial_id"],
            set_={
                "document": statement.excluded.document,
                "version": statement.excluded.version,
            },
            # Older rows refresh; a current row replaces only a not-eligible document.
            where=sa.or_(
                TrialTranscriptProjection.version < statement.excluded.version,
                sa.func.coalesce(
                    sa.func.jsonb_typeof(TrialTranscriptProjection.document), "null"
                )
                == "null",
            ),
        )
    try:
        async with session.begin_nested():
            await session.execute(statement)
    except IntegrityError:
        return  # no trial row yet: the live stream projects again at its close


async def projected_transcript(
    session: AsyncSession,
    trial_id: UUID | None,
    agent_name: str | None,
    compute: Callable[[], ProjectedTranscriptRead | None],
    scrubber: Callable[[str], str],
) -> ProjectedTranscriptRead | None:
    """The trial's stored projection; on a miss, *compute* (blocking) once under
    `PROJECTION_SLOTS`, masked with the run's *scrubber*, stored. The caller commits."""
    if not projection_eligible(agent_name):
        return None
    if trial_id is not None:
        known, projected = await stored_projection(session, trial_id)
        if known:
            # Masked on read too: a row an earlier view kept had only the shape scrub.
            return await masked_off_loop(projected, scrubber)
    projected = await run_in_projection_slot(
        lambda: masked_projection(compute(), scrubber)
    )
    if projected is None and trial_id is not None:
        stale = await stale_projection(session, trial_id)
        if stale is not None:
            return await masked_off_loop(stale, scrubber)
    if trial_id is not None:
        await record_projection(session, trial_id, projected)
    return projected


@overload
async def masked_off_loop(
    projected: ProjectedTranscriptRead, scrubber: Callable[[str], str]
) -> ProjectedTranscriptRead:
    """Mask a present projection in a worker thread."""
    ...


@overload
async def masked_off_loop(projected: None, scrubber: Callable[[str], str]) -> None:
    """Keep an absent projection absent."""
    ...


async def masked_off_loop(
    projected: ProjectedTranscriptRead | None, scrubber: Callable[[str], str]
) -> ProjectedTranscriptRead | None:
    """`masked_projection` in a worker thread under a projection slot: a 40 MiB
    projection's scrub would otherwise stall the event loop."""
    return await run_in_projection_slot(lambda: masked_projection(projected, scrubber))


def masked_projection(
    projected: ProjectedTranscriptRead | None, scrubber: Callable[[str], str]
) -> ProjectedTranscriptRead | None:
    """*projected* with the run's registered credentials masked, as a structure so a
    composite credential object matches whole; None stays None."""
    if projected is None:
        return None
    masked = scrub_structure(projected.model_dump(mode="json"), scrubber)
    return ProjectedTranscriptRead.model_validate(masked)
