"""SN-U7b: a finished trial's transcript re-fold (181), computed once and kept as
a row. Ingest writes it from the tree it holds; a trial ingested before this
row existed is projected on its first view and stored, so no later view parses."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID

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
    """Keep *projected* as the trial's row; a row already there stands, and a
    trial not yet ingested gets none. The caller commits."""
    document = None if projected is None else projected.model_dump(mode="json")
    statement = (
        pg_insert(TrialTranscriptProjection)
        .values(trial_id=trial_id, document=document)
        .on_conflict_do_nothing(index_elements=["trial_id"])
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
    async with PROJECTION_SLOTS:
        projected = await asyncio.to_thread(compute)
    if trial_id is not None:
        await record_projection(session, trial_id, projected)
    return projected
