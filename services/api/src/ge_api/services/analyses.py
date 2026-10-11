"""Store and read published analyses of a round, a run group or chosen jobs; files
live in CAS only."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisTarget,
    CompletedRound,
    JobSubmission,
    RunGroup,
    User,
)
from ge_api.services.authoring import MAX_FILE_BYTES, MAX_MANIFEST_BYTES
from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.services.run_groups import can_read_run_group
from ge_api.services.runs import viewer_owns
from ge_api.services.task_tree import (
    TaskFile,
    TaskFileUnsupported,
    TaskTreeEntry,
    project_entries,
    read_manifest,
    read_manifest_file,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

#: The file every analysis opens on, at the root of its tree.
ENTRY_FILE = "SUMMARY.md"
#: A report is prose and tables; the run files it read stay on the analyst's machine.
MAX_ANALYSIS_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_ANALYSIS_ENTRIES = 5_000
#: The most jobs one `jobs` analysis may name, as many as a page of My tasks selects.
MAX_ANALYSIS_JOBS = 200

__all__ = [
    "ENTRY_FILE",
    "MAX_ANALYSIS_JOBS",
    "AnalysisRefused",
    "AnalysisTargetMissing",
    "AnalysisTargetSpec",
    "analysis_job_ids",
    "can_read_analysis",
    "list_analyses",
    "read_analysis_file",
    "read_analysis_tree",
    "resolve_target",
    "store_analysis",
    "target_spec",
]


class AnalysisRefused(ValueError):
    """The upload cannot be recorded against this target; the message says why."""


class AnalysisTargetMissing(LookupError):
    """The target does not exist, or the caller may not read it."""


@dataclass(frozen=True)
class AnalysisTargetSpec:
    """Exactly one of a round, a run group, or a set of jobs."""

    kind: AnalysisTarget
    round_id: UUID | None = None
    group_id: UUID | None = None
    job_ids: tuple[UUID, ...] = ()


def target_spec(
    *, round_id: UUID | None, group_id: UUID | None, job_ids: Sequence[UUID]
) -> AnalysisTargetSpec:
    """The one target the arguments name; refused when they name none or several."""
    named = [
        kind
        for kind, given in (
            (AnalysisTarget.ROUND, round_id is not None),
            (AnalysisTarget.RUN_GROUP, group_id is not None),
            (AnalysisTarget.JOBS, bool(job_ids)),
        )
        if given
    ]
    if len(named) != 1:
        raise AnalysisRefused("name exactly one of round_id, group_id or job_id")
    unique = tuple(dict.fromkeys(job_ids))
    if len(unique) > MAX_ANALYSIS_JOBS:
        raise AnalysisRefused(f"an analysis names at most {MAX_ANALYSIS_JOBS} jobs")
    return AnalysisTargetSpec(
        kind=named[0], round_id=round_id, group_id=group_id, job_ids=unique
    )


async def resolve_target(
    session: AsyncSession, spec: AnalysisTargetSpec, principal: Principal
) -> CompletedRound | RunGroup | list[JobSubmission]:
    """The target's rows, or `AnalysisTargetMissing` for one the caller cannot read.

    A round is readable by anyone signed in, as its leaderboard is; a run group or
    job only by its submitter or an admin."""
    if spec.kind is AnalysisTarget.ROUND:
        round_row = await session.get(CompletedRound, spec.round_id)
        if round_row is None:
            raise AnalysisTargetMissing(f"no round {spec.round_id}")
        return round_row
    if spec.kind is AnalysisTarget.RUN_GROUP:
        group = await session.get(RunGroup, spec.group_id)
        if not can_read_run_group(group, principal):
            raise AnalysisTargetMissing(f"no run group {spec.group_id}")
        return group
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.job_id.in_(spec.job_ids))
        )
    )
    found = {job.job_id: job for job in jobs if viewer_owns(job, principal)}
    missing = next((j for j in spec.job_ids if j not in found), None)
    if missing is not None:
        raise AnalysisTargetMissing(f"no job {missing}")
    return [found[job_id] for job_id in spec.job_ids]


async def store_analysis(
    session: AsyncSession,
    storage: ObjectStorage,
    spec: AnalysisTargetSpec,
    body: AsyncIterator[bytes],
    *,
    principal: Principal,
    producer: str,
    model: str | None,
    revision: int | None,
) -> Analysis:
    """Stream a packed report into CAS, then record it against its target; a round
    analysis's revision defaults to the round's current one."""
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
    )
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
    try:
        target = await resolve_target(session, spec, principal)
    except AnalysisTargetMissing as exc:
        raise AnalysisRefused(f"{exc} is gone") from exc
    row = Analysis(
        target_kind=spec.kind.value,
        group_id=spec.group_id,
        manifest_digest=streamed.manifest.digest,
        file_count=sum(not entry.directory for entry in streamed.entries),
        unpacked_bytes=streamed.unpacked_bytes,
        producer=producer,
        model=model,
        submitted_by=principal.user_id,
    )
    if isinstance(target, CompletedRound):
        revision = target.revision if revision is None else revision
        if not 1 <= revision <= target.revision:
            raise AnalysisRefused(f"round {target.round_id} has no revision {revision}")
        row.round_id = target.round_id
        row.round_revision = revision
        row.membership_digest = (
            target.membership_digest if revision == target.revision else None
        )
    session.add(row)
    await session.flush()
    session.add_all(
        AnalysisJob(analysis_id=row.analysis_id, job_id=job_id)
        for job_id in spec.job_ids
    )
    await session.flush()
    return row


async def analysis_job_ids(session: AsyncSession, analysis_id: UUID) -> list[UUID]:
    """The jobs a `jobs` analysis read, in a stable order; empty for other targets."""
    return list(
        await session.scalars(
            sa.select(AnalysisJob.job_id)
            .where(AnalysisJob.analysis_id == analysis_id)
            .order_by(AnalysisJob.job_id)
        )
    )


async def can_read_analysis(
    session: AsyncSession, row: Analysis, principal: Principal
) -> bool:
    """Reads follow the target: a round analysis is open to anyone signed in; a
    run-group or jobs analysis to whoever may read every run it names."""
    if row.target_kind == AnalysisTarget.ROUND:
        return True
    if row.target_kind == AnalysisTarget.RUN_GROUP:
        return can_read_run_group(await session.get(RunGroup, row.group_id), principal)
    job_ids = await analysis_job_ids(session, row.analysis_id)
    if not job_ids:
        return principal.is_admin
    jobs = await session.scalars(
        sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
    )
    return all(viewer_owns(job, principal) for job in jobs)


async def list_analyses(
    session: AsyncSession, spec: AnalysisTargetSpec, *, limit: int
) -> list[tuple[Analysis, str | None]]:
    """The target's newest *limit* analyses, each with its publisher's display name.

    A job lists every `jobs` analysis that read it."""
    query = sa.select(Analysis, User.display_name).outerjoin(
        User, User.user_id == Analysis.submitted_by
    )
    if spec.kind is AnalysisTarget.ROUND:
        query = query.where(Analysis.round_id == spec.round_id)
    elif spec.kind is AnalysisTarget.RUN_GROUP:
        query = query.where(Analysis.group_id == spec.group_id)
    else:
        query = query.where(
            Analysis.analysis_id.in_(
                sa.select(AnalysisJob.analysis_id).where(
                    AnalysisJob.job_id.in_(spec.job_ids)
                )
            )
        )
    rows = await session.execute(
        query.order_by(Analysis.created_at.desc(), Analysis.analysis_id.desc()).limit(
            limit
        )
    )
    return [(row, name) for row, name in rows.all()]


async def read_analysis_tree(
    storage: ObjectStorage, analysis: Analysis
) -> tuple[TaskTreeEntry, ...]:
    """The analysis's files, sorted by path."""
    return project_entries(
        await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    )


async def read_analysis_file(
    storage: ObjectStorage, analysis: Analysis, path: str
) -> TaskFile:
    """One bounded UTF-8 file of the analysis."""
    entries = await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    return await read_manifest_file(storage, entries, path, subject="analysis")
