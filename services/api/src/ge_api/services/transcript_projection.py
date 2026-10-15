"""SN-U7b: a finished trial's transcript re-fold (181), kept as one row: the live
stream's close stores it, and a trial nobody watched gets it on its first view."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, TrialTranscriptProjection
from ge_api.services.job_logs import credential_scrubber
from ge_api.services.trial_artifacts import (
    ProjectedTranscriptRead,
    projection_eligible,
)
from ge_core.ports.secrets import SecretStore
from ge_core.scrubber import Scrubber, scrub_structure

logger = logging.getLogger(__name__)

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
    if trial_id is not None:
        await record_projection(session, trial_id, projected)
    return projected


async def run_scrubber(
    session: AsyncSession, secrets: SecretStore, job_id: UUID | None
) -> Callable[[str], str] | None:
    """The run's exact credential scrubber; an empty one for a trial no job ran
    (it has no registered credentials), None when the job's cannot be built."""
    if job_id is None:
        return Scrubber()
    # Reloaded whole: the scrubber walks the row's eager relationships.
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    if job is None:
        return None
    try:
        scrubber, _fingerprint = await credential_scrubber(session, secrets, job)
    except Exception:  # noqa: BLE001 -- no exact scrub, no projection
        logger.warning("projection withheld for job %s: no exact scrubber", job_id)
        return None
    return scrubber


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
