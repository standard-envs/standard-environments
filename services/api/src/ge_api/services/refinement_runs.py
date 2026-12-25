"""The traced run a refinement job reads: its sessions, and where their steps are
(ADR-0092). Who may read it is `refinement_jobs`' to say."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, TraceRun, TraceSession
from ge_core.gcp_batch.objects import FolderToken
from ge_core.live_relay import workflow_run_prefix


class RunSession(BaseModel):
    """One CLI session or subagent of the run, and how many batches it has stored."""

    model_config = ConfigDict(from_attributes=True)

    session_id: UUID
    cli: str
    cli_session_id: str
    #: As the sender named it: the parent may be missing, or the session itself.
    parent_cli_session_id: str | None
    seat: str | None
    model_name: str | None
    step_count: int
    last_batch: int
    ended_at: datetime | None


class RunStorage(BaseModel):
    """Where the steps are. Batch N of a session is the object
    `<folder><session_id>/batches/<N in 8 digits>.jsonl`, for N from 1 to its last."""

    # Review, shown invalid: "name the `.restart.jsonl` objects too". A trial's machine
    # writes those in its job's folder; `trace_ingest` writes a run only as batches.

    bucket: str
    folder: str
    #: Reads the objects in *folder* by name; it lists, writes and deletes nothing.
    token: str = Field(repr=False)
    expires_at: datetime


class JobRun(BaseModel):
    """What a job is told of its run."""

    lane: str
    folder: str
    started_at: datetime
    #: Null when the run went on again after the job was admitted.
    ended_at: datetime | None
    sessions: list[RunSession]
    storage: RunStorage


@dataclass(frozen=True)
class StoredRun:
    """A run and its sessions as stored now."""

    owner_id: str
    run: TraceRun
    sessions: list[TraceSession]

    @property
    def steps(self) -> str:
        """The folder of the bucket that holds this run's batches and nothing else."""
        run = self.run
        prefix = workflow_run_prefix(
            self.owner_id, run.workflow_id, run.lane, run.folder
        )
        return f"{prefix}live/"

    def lent(self, token: FolderToken) -> JobRun:
        """The answer for the job, with the *token* that opens the run's steps."""
        return JobRun(
            lane=self.run.lane,
            folder=self.run.folder,
            started_at=self.run.started_at,
            ended_at=self.run.ended_at,
            sessions=[RunSession.model_validate(row) for row in self.sessions],
            storage=RunStorage(
                bucket=token.bucket,
                folder=token.folder,
                token=token.token,
                expires_at=token.expires_at,
            ),
        )


async def stored_run(session: AsyncSession, run_id: UUID) -> StoredRun | None:
    """The run *run_id* with its sessions; None once its workflow was deleted."""
    row = (
        await session.execute(
            sa.select(TraceFolder.owner_id, TraceRun)
            .join(TraceRun, TraceRun.workflow_id == TraceFolder.folder_id)
            .where(TraceRun.run_id == run_id, TraceFolder.owner_id.is_not(None))
        )
    ).one_or_none()
    if row is None:
        return None
    sessions = await session.scalars(
        sa.select(TraceSession)
        .where(TraceSession.run_id == run_id)
        .order_by(TraceSession.started_at, TraceSession.session_id)
    )
    return StoredRun(row[0], row[1], list(sessions))
