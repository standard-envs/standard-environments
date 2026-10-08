"""Store and read published analyses of completed rounds; files live in CAS only."""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CompletedRound, RoundAnalysis
from ge_api.services.bundle_stream import store_streamed_bundle
from ge_api.services.task_tree import (
    TaskFile,
    TaskTreeEntry,
    project_entries,
    read_manifest,
    read_manifest_file,
)
from ge_core.ports.storage import ObjectStorage

#: The file every analysis opens on, at the root of its tree.
ENTRY_FILE = "SUMMARY.md"
#: A report is prose and tables; the run files it read stay on the analyst's machine.
MAX_ANALYSIS_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_ANALYSIS_ENTRIES = 5_000

__all__ = [
    "ENTRY_FILE",
    "AnalysisRefused",
    "list_round_analyses",
    "read_analysis_file",
    "read_analysis_tree",
    "store_round_analysis",
]


class AnalysisRefused(ValueError):
    """The upload cannot be recorded against this round; the message says why."""


async def store_round_analysis(
    session: AsyncSession,
    storage: ObjectStorage,
    round_row: CompletedRound,
    body: AsyncIterator[bytes],
    *,
    producer: str,
    model: str | None,
    revision: int | None,
    membership_digest: str | None,
    submitted_by: str,
) -> RoundAnalysis:
    """Stream a packed report into CAS and record it against *round_row*; the
    revision it read defaults to the round's current one."""
    if revision is None:
        revision, membership_digest = round_row.revision, round_row.membership_digest
    elif not 1 <= revision <= round_row.revision:
        raise AnalysisRefused(f"round {round_row.round_id} has no revision {revision}")
    elif revision == round_row.revision:
        membership_digest = round_row.membership_digest
    elif membership_digest is None:
        raise AnalysisRefused("an earlier revision needs its membership digest")
    streamed = await store_streamed_bundle(
        storage,
        body,
        max_unpacked=MAX_ANALYSIS_UNPACKED_BYTES,
        max_entries=MAX_ANALYSIS_ENTRIES,
        entry_file=ENTRY_FILE,
    )
    row = RoundAnalysis(
        round_id=round_row.round_id,
        round_revision=revision,
        membership_digest=membership_digest,
        manifest_digest=streamed.manifest.digest,
        file_count=sum(not entry.directory for entry in streamed.entries),
        unpacked_bytes=streamed.unpacked_bytes,
        producer=producer,
        model=model,
        submitted_by=submitted_by,
    )
    session.add(row)
    await session.flush()
    return row


async def list_round_analyses(
    session: AsyncSession, round_id: UUID
) -> list[RoundAnalysis]:
    """Every analysis of the round, newest first."""
    return list(
        await session.scalars(
            sa.select(RoundAnalysis)
            .where(RoundAnalysis.round_id == round_id)
            .order_by(RoundAnalysis.created_at.desc(), RoundAnalysis.analysis_id.desc())
        )
    )


async def read_analysis_tree(
    storage: ObjectStorage, analysis: RoundAnalysis
) -> tuple[TaskTreeEntry, ...]:
    """The analysis's files, sorted by path."""
    return project_entries(
        await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    )


async def read_analysis_file(
    storage: ObjectStorage, analysis: RoundAnalysis, path: str
) -> TaskFile:
    """One bounded UTF-8 file of the analysis."""
    entries = await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    return await read_manifest_file(storage, entries, path, subject="analysis")
