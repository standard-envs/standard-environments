"""The sessions of refinement jobs, kept as runs of the one workflow that an admin
marked for them (ADR-0099). A job names no workflow, lane or run: its rows do."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, TraceRun
from ge_api.services.trace_ingest import (
    RunSource,
    SentSession,
    SessionBatch,
    end_run,
)
from ge_cli_core.workflow_names import LANE_MAX_BYTES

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


async def collected_in(
    session: AsyncSession, job_id: UUID, round_id: UUID, workflow_id: UUID
) -> CollectedIn | None:
    """Where the sessions of this job of *workflow_id* go; None when no workflow is
    marked, or when the job works on the marked one."""
    marked = await session.scalar(
        sa.select(TraceFolder.folder_id).where(TraceFolder.keeps_refinement)
    )
    if marked is None or marked == workflow_id:
        return None
    row = (
        await session.execute(
            sa.select(TraceFolder.name, TraceRun.workflow_id, TraceRun.lane)
            .select_from(TraceFolder)
            .outerjoin(TraceRun, TraceRun.source_job_id == job_id)
            .where(TraceFolder.folder_id == workflow_id)
        )
    ).one_or_none()
    # Another workflow was marked while the job ran: its run is not split over two.
    if row is None or row[1] not in (None, marked):
        return None
    return CollectedIn(
        workflow_id=marked,
        source=RunSource(workflow_id, job_id),
        run=f"{str(round_id)[:8]}-{str(job_id)[:8]}",
        source_name=row[0],
        lane=row[2],
    )


async def end_collected(session: AsyncSession, job_id: UUID) -> None:
    """End the run kept of this job, if there is one, which writes its files and tells
    the refinement service, as the end of any other run does."""
    row = (
        await session.execute(
            sa.select(TraceRun.workflow_id, TraceRun.name, TraceRun.lane).where(
                TraceRun.source_job_id == job_id
            )
        )
    ).one_or_none()
    if row is not None:
        await end_run(session, row[0], row[1], lane=row[2], event=True)
