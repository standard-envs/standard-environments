"""SN-U7b: a finished trial's transcript re-fold (181), kept as one row: ingest
writes it, and a trial ingested before the row existed gets it on its first view."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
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

#: Whole-transcript re-folds are CPU and memory heavy; two run at once per
#: process, the rest queue (PR 243, Codex security finding).
PROJECTION_SLOTS = asyncio.Semaphore(2)


async def run_in_projection_slot[T](work: Callable[[], T]) -> T:
    """Run blocking *work* in a thread under a projection slot; a cancelled caller
    keeps the slot until the thread ends, since a thread cannot be stopped."""
    async with PROJECTION_SLOTS:
        worker = asyncio.create_task(asyncio.to_thread(work))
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
            with suppress(Exception):
                worker.result()
            raise


async def stored_projection(
    session: AsyncSession, trial_id: UUID
) -> tuple[bool, ProjectedTranscriptRead | None]:
    """(whether the trial has a row, its projection); a row with no document
    records that the trial was looked at and is not eligible."""
    row = await session.get(TrialTranscriptProjection, trial_id)
    if row is None:
        return False, None
    if row.document is None:
        return True, None
    return True, ProjectedTranscriptRead.model_validate(row.document)


async def record_projection(
    session: AsyncSession, trial_id: UUID, projected: ProjectedTranscriptRead | None
) -> None:
    """Keep *projected* as the trial's row; a stored document stands, a document
    replaces a not-eligible row, and a trial not yet ingested gets none."""
    document = None if projected is None else projected.model_dump(mode="json")
    statement = pg_insert(TrialTranscriptProjection).values(
        trial_id=trial_id, document=document
    )
    statement = statement.on_conflict_do_update(
        index_elements=["trial_id"],
        set_={"document": statement.excluded.document},
        # `None` is stored as JSON null (JSONB's default), so test the JSON type.
        where=sa.func.coalesce(
            sa.func.jsonb_typeof(TrialTranscriptProjection.document), "null"
        )
        == "null",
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
) -> ProjectedTranscriptRead | None:
    """The trial's stored projection; on a miss, *compute* (blocking) once under
    `PROJECTION_SLOTS` and store what it returns. The caller commits."""
    if not projection_eligible(agent_name):
        return None
    if trial_id is not None:
        known, projected = await stored_projection(session, trial_id)
        if known:
            return projected
    projected = await run_in_projection_slot(compute)
    if trial_id is not None:
        await record_projection(session, trial_id, projected)
    return projected
