"""The sessions of refinement jobs, kept as runs of one workflow that is the app's own
while an admin has collecting on (ADR-0099). A job names no lane or run: its rows do."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, TraceRun
from ge_api.services.live_changes import notify_trace_folder
from ge_api.services.trace_ingest import (
    RunSource,
    SentSession,
    SessionBatch,
    end_run,
)
from ge_cli_core.workflow_names import LANE_MAX_BYTES
from ge_core.live_relay import workflow_run_prefix

Work = Literal["refinement", "eval"]


class JobSession(SentSession):
    """One batch of a session that a job's agents ran."""

    #: Picks the lane, so it is the same in every batch of a job.
    work: Work


@dataclass(frozen=True, slots=True)
class CollectedIn:
    """Where one job's sessions are kept."""

    workflow_id: UUID
    source: RunSource
    run: str
    #: The name of the workflow the job works on.
    source_name: str
    #: The lane of the job's run, once a batch has made it.
    lane: str | None

    def batch(self, sent: JobSession) -> SessionBatch:
        """What the job sent, as a batch of its own run."""
        fields = {name: value for name, value in sent if name != "work"}
        return SessionBatch(
            **fields, run=self.run, lane=self.lane or self._new_lane(sent.work)
        )

    def _new_lane(self, work: Work) -> str:
        """The workflow's name cut to fit, with a part of its id, so that two workflows
        of one name share no lane."""
        end = f" {str(self.source.workflow_id)[:8]}" + " evals" * (work == "eval")
        name = "".join(
            one if one.isprintable() and one not in "/\\" else "-"
            for one in self.source_name
        )
        room = LANE_MAX_BYTES - len(end.encode())
        return name.encode()[:room].decode(errors="ignore") + end


async def collection(session: AsyncSession) -> TraceFolder | None:
    """Where they are kept; None until an admin first turned collecting on."""
    found: TraceFolder | None = await session.scalar(
        sa.select(TraceFolder).where(TraceFolder.keeps_refinement)
    )
    return found


async def turn_collecting(session: AsyncSession, *, on: bool) -> TraceFolder | None:
    """Collect the sessions of the jobs that run from now on, or stop, which leaves what
    is there. The first time on makes the place, which belongs to nobody."""
    its_own = TraceFolder.keeps_refinement
    if on:
        await session.execute(
            pg_insert(TraceFolder)
            .values(name="Refinement sessions", keeps_refinement=True)
            .on_conflict_do_nothing(
                index_elements=[its_own], index_where=sa.text("keeps_refinement")
            )
        )
    folder: TraceFolder | None = await session.scalar(
        sa.select(TraceFolder)
        .where(its_own)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if folder is not None:
        folder.collecting = on
        await session.flush()
        await notify_trace_folder(session, folder.folder_id)
    return folder


async def collected_run_prefix(session: AsyncSession, run_id: UUID) -> str | None:
    """Where the files of one collected run are; None for any other run."""
    row = (
        await session.execute(
            sa.select(TraceFolder, TraceRun)
            .join(TraceRun, TraceRun.workflow_id == TraceFolder.folder_id)
            .where(TraceRun.run_id == run_id, TraceFolder.keeps_refinement)
        )
    ).one_or_none()
    if row is None:
        return None
    folder, run = row
    return workflow_run_prefix(
        folder.files_owner, folder.folder_id, run.lane, run.folder
    )


async def collected_in(
    session: AsyncSession, job_id: UUID, round_id: UUID, workflow_id: UUID
) -> CollectedIn | None:
    """Where the sessions of this job of *workflow_id* go; None while no admin has
    collecting on."""
    kept_in = await session.scalar(
        sa.select(TraceFolder.folder_id).where(
            TraceFolder.keeps_refinement, TraceFolder.collecting
        )
    )
    if kept_in is None:
        return None
    row = (
        await session.execute(
            sa.select(TraceFolder.name, TraceRun.lane)
            .select_from(TraceFolder)
            .outerjoin(TraceRun, TraceRun.source_job_id == job_id)
            .where(TraceFolder.folder_id == workflow_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return CollectedIn(
        workflow_id=kept_in,
        source=RunSource(workflow_id, job_id),
        run=f"{str(round_id)[:8]}-{str(job_id)[:8]}",
        source_name=row[0],
        lane=row[1],
    )


async def end_collected(session: AsyncSession, job_id: UUID) -> None:
    """End the run kept of this job, if there is one, which writes its files. The
    refinement service is not told, since nothing collected is refined."""
    row = (
        await session.execute(
            sa.select(TraceRun.workflow_id, TraceRun.name, TraceRun.lane).where(
                TraceRun.source_job_id == job_id
            )
        )
    ).one_or_none()
    if row is not None:
        await end_run(session, row[0], row[1], lane=row[2])
