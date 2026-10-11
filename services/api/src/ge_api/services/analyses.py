"""Store and read published analyses of a round, a run group or chosen jobs; files
live in CAS only."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisTarget,
    CompletedRound,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    User,
)
from ge_api.services.authoring import MAX_FILE_BYTES, MAX_MANIFEST_BYTES
from ge_api.services.bundle_stream import (
    StreamedBundle,
    UploadRefused,
    store_streamed_bundle,
)
from ge_api.services.run_group_retries import automatic_retries_pending
from ge_api.services.run_groups import can_read_run_group
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.runs import viewer_owns
from ge_api.services.task_tree import (
    TaskFile,
    TaskFileNotFound,
    TaskFileUnsupported,
    TaskTreeEntry,
    project_entries,
    read_manifest,
    read_manifest_file,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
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
    "AnalysisFacts",
    "AnalysisRefused",
    "AnalysisTargetMissing",
    "AnalysisTargetSpec",
    "add_analysis",
    "analysis_facts",
    "list_analyses",
    "named_jobs",
    "read_analysis_file",
    "read_analysis_tree",
    "resolve_target",
    "store_analysis",
    "target_row",
    "target_spec",
]


_TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


class AnalysisRefused(ValueError):
    """The upload cannot be recorded against this target; the message says why."""


class AnalysisTargetMissing(LookupError):
    """The target does not exist, or the caller may not read it."""


# Review (CI, PR 814), shown invalid: every spec comes from `target_spec`, which
# refuses a contradictory or empty target, so no caller builds one by hand.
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
    session: AsyncSession,
    spec: AnalysisTargetSpec,
    principal: Principal,
    *,
    finished_only: bool = False,
) -> CompletedRound | RunGroup | list[JobSubmission]:
    """The target's rows, or `AnalysisTargetMissing` for one the caller cannot read; an
    upload passes *finished_only*: its runs must have ended, else `AnalysisRefused`."""
    if spec.kind is AnalysisTarget.ROUND:
        round_row = await session.get(CompletedRound, spec.round_id)
        if round_row is None:
            raise AnalysisTargetMissing(f"no round {spec.round_id}")
        return round_row
    if spec.kind is AnalysisTarget.RUN_GROUP:
        group = await session.get(RunGroup, spec.group_id)
        if not can_read_run_group(group, principal):
            raise AnalysisTargetMissing(f"no run group {spec.group_id}")
        if finished_only and await _group_in_flight(session, spec.group_id):
            raise AnalysisRefused(f"run group {spec.group_id} is still running")
        # A failed run the scheduler will still retry is not this group's last word.
        if (
            finished_only
            and group is not None
            and await automatic_retries_pending(session, group)
        ):
            raise AnalysisRefused(
                f"run group {spec.group_id} is still running: retries are pending"
            )
        return group
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.job_id.in_(spec.job_ids),
                JobSubmission.kind == HARBOR_RUN_KIND,
                # An upload reads finished runs; a read keeps finding what was recorded.
                *((JobSubmission.status.in_(_TERMINAL),) if finished_only else ()),
            )
        )
    )
    found = {job.job_id: job for job in jobs if viewer_owns(job, principal)}
    missing = next((j for j in spec.job_ids if j not in found), None)
    if missing is not None:
        raise AnalysisTargetMissing(f"no job {missing}")
    return [found[job_id] for job_id in spec.job_ids]


async def _group_in_flight(session: AsyncSession, group_id: UUID | None) -> bool:
    """Whether any current run of *group_id* has not ended yet."""
    found = await session.scalar(
        sa.select(
            sa.exists().where(
                RunGroupAttemptSlot.group_id == group_id,
                RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
                JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
                JobSubmission.status.not_in(_TERMINAL),
            )
        )
    )
    return bool(found)


def _fill(row: Analysis, streamed: StreamedBundle) -> None:
    """Point *row* at its stored report tree and mark it `ready`."""
    row.manifest_digest = streamed.manifest.digest
    row.file_count = sum(not entry.directory for entry in streamed.entries)
    row.unpacked_bytes = streamed.unpacked_bytes
    row.status = AnalysisStatus.READY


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
    launch: UUID | None = None,
) -> Analysis:
    """Stream a packed report into CAS and record it against its target, or fill the
    caller's queued *launch* of it; a round defaults to its current revision."""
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
    if launch is not None:
        row = await _queued_launch(session, launch, spec, principal)
        # The job fetched after queueing; the revision it names is the one it read.
        found = (
            await session.get(CompletedRound, row.round_id) if row.round_id else None
        )
        if found is not None and revision is not None:
            _read_revision(row, found, revision)
        _fill(row, streamed)
        await session.flush()
        return row
    try:
        target = await resolve_target(session, spec, principal, finished_only=True)
    except AnalysisTargetMissing as exc:
        raise AnalysisRefused(f"{exc} is gone") from exc
    row = target_row(spec, target, principal, producer=producer, model=model)
    if isinstance(target, CompletedRound) and revision is not None:
        _read_revision(row, target, revision)
    _fill(row, streamed)
    await add_analysis(session, row, spec)
    return row


def _read_revision(row: Analysis, target: CompletedRound, revision: int) -> None:
    """Record that *row* read *revision* of *target*, refused when the round never had
    it; the membership digest is kept only for the current revision."""
    if not 1 <= revision <= target.revision:
        raise AnalysisRefused(f"round {target.round_id} has no revision {revision}")
    row.round_revision = revision
    row.membership_digest = (
        target.membership_digest if revision == target.revision else None
    )


def target_row(
    spec: AnalysisTargetSpec,
    target: CompletedRound | RunGroup | list[JobSubmission],
    principal: Principal,
    *,
    producer: str,
    model: str | None,
) -> Analysis:
    """A new, unsaved analysis of *target* by *principal*; a round's is of its current
    revision, and the caller adds the tree or leaves it queued."""
    row = Analysis(
        target_kind=spec.kind,
        group_id=spec.group_id,
        producer=producer,
        model=model,
        submitted_by=principal.user_id,
    )
    if isinstance(target, CompletedRound):
        row.round_id = target.round_id
        row.round_revision = target.revision
        row.membership_digest = target.membership_digest
    return row


async def add_analysis(
    session: AsyncSession, row: Analysis, spec: AnalysisTargetSpec
) -> None:
    """Insert *row* and, for a jobs target, the jobs it names."""
    session.add(row)
    await session.flush()
    session.add_all(
        AnalysisJob(analysis_id=row.analysis_id, job_id=job_id)
        for job_id in spec.job_ids
    )
    await session.flush()


async def _queued_launch(
    session: AsyncSession, launch: UUID, spec: AnalysisTargetSpec, principal: Principal
) -> Analysis:
    """The caller's queued analysis *launch* of exactly *spec*, locked; refused when
    it is another user's, already filled, of a different target, or its job ended."""
    row = await session.get(Analysis, launch, with_for_update=True)
    named = set(await named_jobs(session, launch)) if row is not None else set()
    job = await session.get(JobSubmission, row.job_id) if row and row.job_id else None
    if (
        row is None
        or row.submitted_by != principal.user_id
        or row.status != AnalysisStatus.QUEUED
        or job is None
        or job.status not in (RunStatus.PENDING, RunStatus.RUNNING)
        or row.target_kind != spec.kind
        or row.round_id != spec.round_id
        or row.group_id != spec.group_id
        or named != set(spec.job_ids)
    ):
        raise AnalysisRefused(f"no queued analysis {launch} of this target is yours")
    return row


async def named_jobs(session: AsyncSession, analysis_id: UUID) -> list[UUID]:
    """The jobs a jobs analysis names."""
    found = await session.scalars(
        sa.select(AnalysisJob.job_id).where(AnalysisJob.analysis_id == analysis_id)
    )
    return list(found)


@dataclass(frozen=True)
class AnalysisFacts:
    """What the reads of a page of analyses need, each fetched once for the page."""

    job_ids: dict[UUID, list[UUID]]
    current_revisions: dict[UUID, int]
    readable: frozenset[UUID]
    #: Queued analyses whose job already ended, by id, with that job's error.
    ended: dict[UUID, str | None] = field(default_factory=dict)
    #: Analyses whose job error the caller may read: their own launches, any for admins.
    own_errors: frozenset[UUID] = frozenset()


async def analysis_facts(
    session: AsyncSession, rows: Sequence[Analysis], principal: Principal
) -> AnalysisFacts:
    """Each row's jobs, its round's current revision and whether the caller may read
    it; reads follow the target, and a round analysis is open to anyone signed in."""
    ids = [row.analysis_id for row in rows]
    job_ids: dict[UUID, list[UUID]] = {}
    if ids:
        pairs = await session.execute(
            sa.select(AnalysisJob.analysis_id, AnalysisJob.job_id)
            .where(AnalysisJob.analysis_id.in_(ids))
            .order_by(AnalysisJob.job_id)
        )
        for analysis_id, job_id in pairs.all():
            job_ids.setdefault(analysis_id, []).append(job_id)
    round_ids = {row.round_id for row in rows if row.round_id is not None}
    revisions: dict[UUID, int] = {}
    if round_ids:
        found = await session.execute(
            sa.select(CompletedRound.round_id, CompletedRound.revision).where(
                CompletedRound.round_id.in_(round_ids)
            )
        )
        revisions = {round_id: revision for round_id, revision in found.all()}
    group_ids = {row.group_id for row in rows if row.group_id is not None}
    groups = (
        {
            group.group_id: group
            for group in await session.scalars(
                sa.select(RunGroup).where(RunGroup.group_id.in_(group_ids))
            )
        }
        if group_ids
        else {}
    )
    every_job = {job_id for named in job_ids.values() for job_id in named}
    owners: dict[UUID, str | None] = {}
    if every_job:
        found_owners = await session.execute(
            sa.select(JobSubmission.job_id, JobSubmission.submitted_by).where(
                JobSubmission.job_id.in_(every_job)
            )
        )
        owners = {job_id: owner for job_id, owner in found_owners.all()}

    def readable(row: Analysis) -> bool:
        """Whether the caller may read *row*: `viewer_owns` over every job it names."""
        if row.target_kind == AnalysisTarget.ROUND:
            return True
        if row.target_kind == AnalysisTarget.RUN_GROUP:
            group = groups.get(row.group_id) if row.group_id else None
            return can_read_run_group(group, principal)
        named = job_ids.get(row.analysis_id, [])
        # Review (Devin, PR 814), shown harmless: a purge deletes a run's files, not the
        # analysis its owner published; readers stay that owner and admins, the same
        # people who could read the run, so purging widens nothing.
        if principal.is_admin:
            return True
        return bool(named) and all(owners.get(j) == principal.user_id for j in named)

    launched = {
        row.job_id: row.analysis_id
        for row in rows
        if row.status == AnalysisStatus.QUEUED and row.job_id is not None
    }
    # Review (Codex, PR 817), shown invalid: a key is minted just before launch, and
    # every terminal path after it (ack, fail_pending, fail_unstarted_launch, a spent
    # nack) revokes it in store._job_ended; the two that skip it end a job pre-launch.
    ended: dict[UUID, str | None] = {}
    if launched:
        finished = await session.execute(
            sa.select(JobSubmission.job_id, JobSubmission.last_error).where(
                JobSubmission.job_id.in_(launched),
                JobSubmission.status.in_(_TERMINAL),
            )
        )
        ended = {launched[job_id]: error for job_id, error in finished.all()}
    return AnalysisFacts(
        job_ids=job_ids,
        current_revisions=revisions,
        readable=frozenset(row.analysis_id for row in rows if readable(row)),
        ended=ended,
        own_errors=frozenset(
            row.analysis_id
            for row in rows
            if principal.is_admin or row.submitted_by == principal.user_id
        ),
    )


async def list_analyses(
    session: AsyncSession,
    spec: AnalysisTargetSpec,
    principal: Principal,
    *,
    limit: int,
    ready_only: bool = False,
) -> list[tuple[Analysis, str | None]]:
    """The target's newest *limit* analyses with publishers' names; for a job, only
    `jobs` analyses naming the caller's jobs alone (any, for an admin)."""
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
        if not principal.is_admin:
            # Filtered before the limit so an unreadable row cannot shorten a page;
            # correlated, so it reads only each candidate's own jobs.
            foreign = (
                sa.select(sa.literal(1))
                .select_from(AnalysisJob)
                .join(JobSubmission, JobSubmission.job_id == AnalysisJob.job_id)
                .where(
                    AnalysisJob.analysis_id == Analysis.analysis_id,
                    JobSubmission.submitted_by.is_distinct_from(principal.user_id),
                )
                .exists()
            )
            query = query.where(~foreign)
    if ready_only:
        query = query.where(Analysis.status == AnalysisStatus.READY)
    rows = await session.execute(
        query.order_by(Analysis.created_at.desc(), Analysis.analysis_id.desc()).limit(
            limit
        )
    )
    return [(row, name) for row, name in rows.all()]


async def read_analysis_tree(
    storage: ObjectStorage, analysis: Analysis
) -> tuple[TaskTreeEntry, ...]:
    """The analysis's files, sorted by path; none while it is queued or failed."""
    if analysis.manifest_digest is None:
        return ()
    return project_entries(
        await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    )


async def read_analysis_file(
    storage: ObjectStorage, analysis: Analysis, path: str
) -> TaskFile:
    """One bounded UTF-8 file of the analysis; `TaskFileNotFound` before it has one."""
    if analysis.manifest_digest is None:
        raise TaskFileNotFound(f"analysis {analysis.analysis_id} has no files yet")
    entries = await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    return await read_manifest_file(storage, entries, path, subject="analysis")
