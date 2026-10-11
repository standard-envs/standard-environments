"""Store and read published analyses of completed rounds; files live in CAS only."""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CompletedRound, RoundAnalysis, User
from ge_api.services.authoring import MAX_FILE_BYTES, MAX_MANIFEST_BYTES
from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.services.task_tree import (
    TaskFile,
    TaskFileUnsupported,
    TaskTreeEntry,
    project_entries,
    read_manifest,
    read_manifest_file,
)
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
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
    round_id: UUID,
    body: AsyncIterator[bytes],
    *,
    producer: str,
    model: str | None,
    revision: int | None,
    submitted_by: str,
    key_prefix: str,
) -> RoundAnalysis:
    """Stream a packed report into CAS, then record it against the round; the
    revision it read defaults to the round's current one."""
    # The body may take minutes to arrive; hold no pooled connection while it does.
    # Review (Codex, PR 783), shown edge-case: only an admin's run_purge deletes CAS
    # objects, and it would need to purge a blob equal to one this upload writes while
    # it streams. POST /bundles has that window too; neither has an in-flight marker.
    await session.rollback()
    streamed = await store_streamed_bundle(
        storage,
        body,
        max_unpacked=MAX_ANALYSIS_UNPACKED_BYTES,
        max_entries=MAX_ANALYSIS_ENTRIES,
        entry_file=ENTRY_FILE,
        member_scan=member_scan(key_prefix),
    )
    # A report is no task fixture, so it takes no `allow` globs.
    await check_upload_secrets(storage, streamed, key_prefix=key_prefix)
    too_large = next(
        (e.path for e in streamed.entries if (e.size or 0) > MAX_FILE_BYTES), None
    )
    if too_large is not None:
        raise UploadRefused(f"{too_large} is past the 2 MiB a reader can open")
    if streamed.manifest.size_bytes > MAX_MANIFEST_BYTES:
        raise UploadRefused(
            "the report's manifest is past the 16 MiB a reader can open"
        )
    try:
        await read_manifest_file(
            storage, streamed.entries, ENTRY_FILE, subject="analysis"
        )
    except TaskFileUnsupported as exc:
        raise UploadRefused(str(exc)) from exc
    round_row = await session.get(CompletedRound, round_id)
    if round_row is None:
        raise AnalysisRefused(f"round {round_id} is gone")
    revision = round_row.revision if revision is None else revision
    if not 1 <= revision <= round_row.revision:
        raise AnalysisRefused(f"round {round_id} has no revision {revision}")
    current = revision == round_row.revision
    row = RoundAnalysis(
        round_id=round_id,
        round_revision=revision,
        membership_digest=round_row.membership_digest if current else None,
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
    session: AsyncSession, round_id: UUID, *, limit: int
) -> list[tuple[RoundAnalysis, str | None]]:
    """The round's newest *limit* analyses, each with its publisher's display name."""
    rows = await session.execute(
        sa.select(RoundAnalysis, User.display_name)
        .outerjoin(User, User.user_id == RoundAnalysis.submitted_by)
        .where(RoundAnalysis.round_id == round_id)
        .order_by(RoundAnalysis.created_at.desc(), RoundAnalysis.analysis_id.desc())
        .limit(limit)
    )
    return [(row, name) for row, name in rows.all()]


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
