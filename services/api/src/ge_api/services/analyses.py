"""Store and read published analyses of a round, a run group or chosen jobs; files
live in CAS only."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisFile,
    AnalysisJob,
    AnalysisSource,
    AnalysisTarget,
    AnalysisTrial,
    CompletedRound,
    JobSubmission,
    RunGroup,
    Trial,
    User,
)
from ge_api.services.authoring import MAX_MANIFEST_BYTES
from ge_api.services.benchmark_access import (
    may_read_shared_group,
    shared_job,
)
from ge_api.services.bundle_stream import (
    MemberScan,
    UploadRefused,
    store_streamed_bundle,
)
from ge_api.services.run_group_membership import credited_membership
from ge_api.services.run_group_visibility import (
    group_holds_private_evidence,
    group_trial_data_readable_to,
    group_trial_evidence_readable_to,
    shared_analysis,
)
from ge_api.services.run_groups import can_read_run_group
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.runs import viewer_owns
from ge_api.services.task_tree import (
    TaskFile,
    TaskFileNotFound,
    TaskFileUnsupported,
    TaskTreeError,
    read_manifest,
    read_manifest_file,
    requested_manifest_path,
)
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
from ge_core.layer_manifest import REGULAR_MODE, LayerEntry
from ge_core.plugin_exec import (
    report_file_limit,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import REPORT_ENTRY

#: The in-app analyst's name, as refusals tell the user to run it.
ANALYZE_NAME = "SE Analyze"

#: The file every analysis opens on, at the root of its tree.
ENTRY_FILE = REPORT_ENTRY
#: A report is prose and tables; an in-app run applies the same caps before upload.
#: The most jobs one `jobs` analysis may name, as many as a page of My tasks selects.
MAX_ANALYSIS_JOBS = 200

__all__ = [
    "ENTRY_FILE",
    "MAX_ANALYSIS_JOBS",
    "AnalysisFacts",
    "AnalysisRefused",
    "AnalysisTargetMissing",
    "AnalysisTargetSpec",
    "analysis_facts",
    "analysis_file_page",
    "find_analysis_file",
    "index_analysis_files",
    "iter_analysis_files",
    "list_analyses",
    "read_analysis_file",
    "record_analysis_files",
    "resolve_target",
    "store_analysis",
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
    #: A jobs target's trials when it reads only some of them (one model's row).
    trial_ids: tuple[UUID, ...] = ()
    analysis_ids: tuple[UUID, ...] = ()
    baseline_analysis_id: UUID | None = None
    refinement_id: UUID | None = None
    #: An event target's key (unique per plugin) and the intake's verdict.
    event_key: str | None = None
    event_verdict: Mapping[str, Any] | None = None
    event_issue: str | None = None


def recommendation_followup_error(
    spec: AnalysisTargetSpec, previous: Analysis
) -> str | None:
    """Recommendation verdicts require new evidence from a distinct run group."""
    if (
        spec.kind != AnalysisTarget.RUN_GROUP
        or previous.target_kind != AnalysisTarget.RUN_GROUP
    ):
        return (
            "earlier recommendations can only be evaluated across distinct run groups"
        )
    if spec.group_id == previous.group_id:
        return "earlier recommendations need a different run group to evaluate changes"
    return None


def target_spec(
    *,
    round_id: UUID | None,
    group_id: UUID | None,
    job_ids: Sequence[UUID],
    max_jobs: int | None = MAX_ANALYSIS_JOBS,
    analysis_ids: Sequence[UUID] = (),
    baseline_analysis_id: UUID | None = None,
    trial_ids: Sequence[UUID] = (),
) -> AnalysisTargetSpec:
    """The one target the arguments name; refused when they name none or several, or
    more than *max_jobs* jobs (None for a launch, which reads every job it is given)."""
    named = [
        kind
        for kind, given in (
            (AnalysisTarget.ROUND, round_id is not None),
            (AnalysisTarget.RUN_GROUP, group_id is not None),
            (AnalysisTarget.JOBS, bool(job_ids)),
            (AnalysisTarget.COMPARISON, bool(analysis_ids)),
        )
        if given
    ]
    if len(named) != 1:
        raise AnalysisRefused("name exactly one of round_id, group_id or job_id")
    sources = tuple(dict.fromkeys(analysis_ids))
    if len(sources) > 20:
        raise AnalysisRefused("a comparison names at most 20 analyses")
    if sources and (len(sources) < 2 or baseline_analysis_id not in sources):
        raise AnalysisRefused(
            "a comparison needs at least two analyses and a baseline among them"
        )
    if baseline_analysis_id is not None and not sources:
        raise AnalysisRefused("baseline_analysis_id requires analysis_ids")
    unique = tuple(dict.fromkeys(job_ids))
    if max_jobs is not None and len(unique) > max_jobs:
        raise AnalysisRefused(f"an analysis names at most {max_jobs} jobs")
    if trial_ids and named[0] is not AnalysisTarget.JOBS:
        raise AnalysisRefused("trial_id narrows a jobs target; name the jobs too")
    return AnalysisTargetSpec(
        kind=named[0],
        round_id=round_id,
        group_id=group_id,
        job_ids=unique,
        trial_ids=tuple(sorted(set(trial_ids))),
        analysis_ids=sources,
        baseline_analysis_id=baseline_analysis_id,
    )


# Review finding (move these input checks to their own module) shown invalid: they
# serve this module's `resolve_target`, `target_owner_only`, `analysis_facts` and
# `reads_private_evidence` (which `plugin_inputs` imports), so a move would export
# private helpers and change no behavior; this PR's one purpose is the check itself.
async def _rounds_reading_hidden(
    session: AsyncSession, round_ids: Iterable[UUID], readable: sa.ColumnElement[bool]
) -> set[UUID]:
    """The rounds among *round_ids* holding a member trial that *readable* refuses."""
    wanted = set(round_ids)
    if not wanted:
        return set()
    member = sa.exists().where(
        Trial.trial_id == sa.any_(CompletedRound.member_trial_ids),
        readable.is_not(True),
    )
    return set(
        await session.scalars(
            sa.select(CompletedRound.round_id).where(
                CompletedRound.round_id.in_(wanted), member
            )
        )
    )


async def _readable_groups(
    session: AsyncSession, group_ids: Iterable[UUID], readable: sa.ColumnElement[bool]
) -> set[UUID]:
    """The groups among *group_ids* that *readable*, a run-group predicate, admits."""
    wanted = set(group_ids)
    if not wanted:
        return set()
    return set(
        await session.scalars(
            sa.select(RunGroup.group_id).where(RunGroup.group_id.in_(wanted), readable)
        )
    )


async def _hidden_trials(
    session: AsyncSession, job_ids: Iterable[UUID], readable: sa.ColumnElement[bool]
) -> dict[UUID, UUID]:
    """Each trial of *job_ids* that *readable* does not admit, mapped to its job."""
    wanted = set(job_ids)
    if not wanted:
        return {}
    rows = await session.execute(
        sa.select(Trial.trial_id, Trial.job_id).where(
            Trial.job_id.in_(wanted), readable.is_not(True)
        )
    )
    return {trial_id: job_id for trial_id, job_id in rows.all()}


# Review finding (cover narrowed selections) shown invalid: a narrowed jobs report
# reads every trial of its jobs, because staging copies each job's root result.json,
# job.log and harbor.log beside the named trials (`test_plugin_inputs.py`,
# `test_a_job_is_given_the_recorded_evidence_alone`), so it hides over any of them.
def _hidden_job(job_ids: Sequence[UUID], hidden: Mapping[UUID, UUID]) -> UUID | None:
    """The first of *job_ids* holding a hidden trial, whatever trials a report over
    them names: every trial of one job shares that job's privacy."""
    holding = set(hidden.values())
    return next((j for j in job_ids if j in holding), None)


async def reads_private_evidence(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> bool:
    """Whether a report over *job_ids* reads a private job or trial: the stamp rule at
    launch and at staging."""
    from ge_api.services.visibility import job_evidence_allowed, trial_evidence_allowed

    hidden = await _hidden_trials(session, job_ids, trial_evidence_allowed(None))
    if _hidden_job(job_ids, hidden) is not None:
        return True
    private = sa.exists().where(
        JobSubmission.job_id.in_(job_ids), ~job_evidence_allowed(None)
    )
    return bool(job_ids) and bool(await session.scalar(sa.select(private)))


async def target_owner_only(
    session: AsyncSession,
    target: CompletedRound | RunGroup | list[JobSubmission] | list[Analysis],
) -> bool:
    """Propagate private execution provenance into retained derived reports: a report
    over any private trial or job its target reads is its writer's alone."""
    from ge_api.services.visibility import trial_evidence_allowed

    if isinstance(target, RunGroup):
        return bool(target.owner_only) or await group_holds_private_evidence(
            session, target.group_id
        )
    if isinstance(target, CompletedRound):
        private = trial_evidence_allowed(None)
        return bool(await _rounds_reading_hidden(session, [target.round_id], private))
    if any(row.owner_only for row in target if isinstance(row, Analysis)):
        return True
    jobs = [row.job_id for row in target if isinstance(row, JobSubmission)]
    return await reads_private_evidence(session, jobs)


async def resolve_target(
    session: AsyncSession,
    spec: AnalysisTargetSpec,
    principal: Principal,
    *,
    finished_only: bool = False,
    shared_read: bool = False,
) -> CompletedRound | RunGroup | list[JobSubmission] | list[Analysis]:
    """The target's rows, or `AnalysisTargetMissing` if the caller cannot read it or,
    unless *shared_read*, a trial it reads; *finished_only* keeps finished runs."""
    from ge_api.services.visibility import trial_readable_to

    if spec.kind is AnalysisTarget.REFINEMENT:
        from ge_api.services.skill_refinement import authorized_refinement

        await authorized_refinement(session, principal, spec.refinement_id)
        return []
    if spec.kind is AnalysisTarget.EVENT:
        # The intake verified the event; there are no rows for the launcher to read.
        return []
    if spec.kind is AnalysisTarget.COMPARISON:
        sources = list(
            await session.scalars(
                sa.select(Analysis).where(Analysis.analysis_id.in_(spec.analysis_ids))
            )
        )
        facts = await analysis_facts(session, sources, principal)
        if len(sources) != len(spec.analysis_ids) or any(
            row.analysis_id not in facts.readable
            or not may_read_analysis_metrics(row, principal)
            or row.target_kind == AnalysisTarget.COMPARISON
            or row.status in (AnalysisStatus.FAILED, AnalysisStatus.CANCELLED)
            for row in sources
        ):
            raise AnalysisTargetMissing("a comparison source is unavailable")
        return sources
    if spec.kind is AnalysisTarget.ROUND:
        round_row = await session.get(CompletedRound, spec.round_id)
        if round_row is None or (
            not shared_read
            and await _rounds_reading_hidden(
                session, [round_row.round_id], trial_readable_to(principal)
            )
        ):
            raise AnalysisTargetMissing(f"no round {spec.round_id}")
        return round_row
    if spec.kind is AnalysisTarget.RUN_GROUP:
        group = await session.get(RunGroup, spec.group_id)
        if group is None or not (
            can_read_run_group(group, principal)
            or (shared_read and await may_read_shared_group(session, group, principal))
        ):
            raise AnalysisTargetMissing(f"no run group {spec.group_id}")
        # The page's check: the submitter passes and an admin's has no purge filter, so
        # this refuses only an admin over a group holding a trial they cannot open.
        if not shared_read and not await _readable_groups(
            session, [group.group_id], group_trial_data_readable_to(principal)
        ):
            raise AnalysisTargetMissing(f"no run group {spec.group_id}")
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
    shared_ids = (
        set(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id.in_(spec.job_ids),
                    shared_job(principal, JobSubmission.job_id),
                )
            )
        )
        if shared_read
        else set()
    )
    found = {
        job.job_id: job
        for job in jobs
        if viewer_owns(job, principal) or job.job_id in shared_ids
    }
    missing = next((j for j in spec.job_ids if j not in found), None)
    if missing is not None:
        raise AnalysisTargetMissing(f"no job {missing}")
    await _check_trials(session, spec)
    if not shared_read:
        hidden = await _hidden_trials(
            session, spec.job_ids, trial_readable_to(principal)
        )
        refused = _hidden_job(spec.job_ids, hidden)
        if refused is not None:
            raise AnalysisTargetMissing(f"no job {refused}")
    return [found[job_id] for job_id in spec.job_ids]


async def _check_trials(session: AsyncSession, spec: AnalysisTargetSpec) -> None:
    """A narrowed jobs target names only trials of its jobs and some trial of each;
    `AnalysisTargetMissing` names the first that breaks this."""
    if not spec.trial_ids:
        return
    rows = await session.execute(
        sa.select(Trial.trial_id, Trial.job_id).where(
            Trial.trial_id.in_(spec.trial_ids)
        )
    )
    owners: dict[UUID, UUID] = {trial_id: job_id for trial_id, job_id in rows.all()}
    stray = next((t for t in spec.trial_ids if owners.get(t) not in spec.job_ids), None)
    if stray is not None:
        raise AnalysisTargetMissing(f"no trial {stray} in the named jobs")
    empty = next((j for j in spec.job_ids if j not in owners.values()), None)
    if empty is not None:
        raise AnalysisTargetMissing(f"job {empty} has none of the named trials")


async def check_report_readable(
    storage: ObjectStorage, entries: Sequence[LayerEntry]
) -> None:
    """Every report file opens as the files route opens it (bounded UTF-8 text);
    `TaskFileUnsupported` names the first that does not."""
    pending = iter([entry for entry in entries if not entry.directory])
    refused = asyncio.Event()

    async def reader() -> None:
        """Read files in turn, each through its own entry, until one is refused."""
        for entry in pending:
            if refused.is_set():
                return
            try:
                await read_manifest_file(
                    storage,
                    (entry,),
                    entry.path,
                    subject="analysis",
                    max_bytes=report_file_limit(entry.path),
                )
            except Exception:
                refused.set()
                raise

    try:
        # A refusal also cancels the peers' reads in flight before the check returns.
        async with asyncio.TaskGroup() as readers:
            for _ in range(16):
                readers.create_task(reader())
    except ExceptionGroup as group:
        raise group.exceptions[0] from None


def _report_member_scan(key_prefix: str) -> Callable[[str, int], MemberScan]:
    """The upload's leak scan, after refusing a file past what a reader opens before
    any of its bytes are stored; *path* may still carry the archive's wrapper folder."""
    scan = member_scan(key_prefix)

    def check(path: str, size: int) -> MemberScan:
        """Refuse *path* past its own cap and its unwrapped name's, else scan it."""
        unwrapped = path.partition("/")[2] or path
        limit = max(report_file_limit(path), report_file_limit(unwrapped))
        if size > limit:
            mib = limit // (1024 * 1024)
            raise UploadRefused(f"{path} is past the {mib} MiB a reader can open")
        return scan(path, size)

    return check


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
    key_prefix: str,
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
        entry_file=ENTRY_FILE,
        member_scan=_report_member_scan(key_prefix),
    )
    # A report is no task fixture, so it takes no `allow` globs.
    await check_upload_secrets(storage, streamed)
    too_large = next(
        (e.path for e in streamed.entries if (e.size or 0) > report_file_limit(e.path)),
        None,
    )
    if too_large is not None:
        raise UploadRefused(
            f"{too_large} is past the "
            f"{report_file_limit(too_large) // (1024 * 1024)} MiB "
            "a reader can open"
        )
    if streamed.manifest.size_bytes > MAX_MANIFEST_BYTES:
        raise UploadRefused(
            "the report's manifest is past the 16 MiB a reader can open"
        )
    try:
        await check_report_readable(storage, streamed.entries)
    except TaskFileUnsupported as exc:
        raise UploadRefused(str(exc)) from exc
    try:
        target = await resolve_target(session, spec, principal, finished_only=True)
    except AnalysisTargetMissing as exc:
        raise AnalysisRefused(f"{exc} is gone") from exc
    row = Analysis(
        owner_only=await target_owner_only(session, target),
        target_kind=spec.kind,
        group_id=spec.group_id,
        manifest_digest=streamed.manifest.digest,
        file_count=sum(not entry.directory for entry in streamed.entries),
        unpacked_bytes=streamed.unpacked_bytes,
        producer=producer,
        model=model,
        submitted_by=principal.user_id,
    )
    if isinstance(target, CompletedRound):
        place_round(row, target, revision)
    session.add(row)
    await session.flush()
    # Review (#1141), declined: no retained-row quota. One row per file the report's
    # manifest already holds in CAS, behind the same signed-in upload and file limit;
    # this project adds a cap only for a measured incident, and none is recorded here.
    await record_analysis_files(session, row.analysis_id, streamed.entries)
    session.add_all(
        AnalysisJob(analysis_id=row.analysis_id, job_id=job_id)
        for job_id in spec.job_ids
    )
    await session.flush()
    if row.round_id is not None:
        # Review finding (wake call cycle) shown invalid: `live_changes` imports this
        # module, so this import runs at call time and no module fails to load. Moving
        # the wake to its own module would change every caller and no behavior.
        from ge_api.services.live_changes import notify_leaderboard_pages

        await notify_leaderboard_pages(session, rounds=[row.round_id])
    return row


def place_round(row: Analysis, target: CompletedRound, revision: int | None) -> None:
    """Point *row* at *target*'s *revision*, its current one when None; the membership
    digest is kept only for the current revision, which the round still holds."""
    revision = target.revision if revision is None else revision
    if not 1 <= revision <= target.revision:
        raise AnalysisRefused(f"round {target.round_id} has no revision {revision}")
    row.round_id = target.round_id
    row.round_revision = revision
    row.membership_digest = (
        target.membership_digest if revision == target.revision else None
    )


@dataclass(frozen=True)
class AnalysisFacts:
    """What the reads of a page of analyses need, each fetched once for the page."""

    job_ids: dict[UUID, list[UUID]]
    current_revisions: dict[UUID, int]
    readable: frozenset[UUID]
    cancellable: frozenset[UUID] = frozenset()
    deletable: frozenset[UUID] = frozenset()
    stale: frozenset[UUID] = frozenset()
    source_ids: dict[UUID, list[UUID]] = field(default_factory=dict)
    trial_ids: dict[UUID, list[UUID]] = field(default_factory=dict)


def may_cancel(analysis: Analysis, principal: Principal) -> bool:
    """Whether *principal* may stop *analysis*'s run: its launcher or an admin."""
    return principal.is_admin or analysis.submitted_by == principal.user_id


def may_delete(analysis: Analysis, principal: Principal) -> bool:
    """Whether *principal* may delete *analysis*: its launcher or an admin, finished."""
    return analysis.status != AnalysisStatus.QUEUED and may_cancel(analysis, principal)


def may_read_analysis_metrics(analysis: Analysis, principal: Principal) -> bool:
    """Public round summaries do not expose private execution metrics."""
    return analysis.target_kind != AnalysisTarget.ROUND or may_cancel(
        analysis, principal
    )


def narrative_path(path: str) -> bool:
    """Whether every reader of an analysis sees this file: its report narrative."""
    return path in (
        "SUMMARY.md",
        "recommendations.json",
        "findings.json",
        "results.csv",
        "ledger.tsv",
    ) or (path.startswith("sections/") and path.endswith(".md"))


def may_read_analysis_file(analysis: Analysis, principal: Principal, path: str) -> bool:
    """Existing reports stay public; enriched round evidence requires ownership."""
    return may_read_analysis_metrics(analysis, principal) or narrative_path(path)


async def retained_refinement_analysis_ids(
    session: AsyncSession, ids: Sequence[UUID]
) -> set[UUID]:
    """Return executions whose retained refinement revision still requires them."""
    from ge_api.db.tables.skill_refinements import SkillRefinement

    if not ids:
        return set()
    return {
        analysis_id
        for analysis_id in await session.scalars(
            sa.select(SkillRefinement.analysis_id).where(
                SkillRefinement.analysis_id.in_(ids)
            )
        )
        if analysis_id is not None
    }


async def analysis_facts(
    session: AsyncSession, rows: Sequence[Analysis], principal: Principal
) -> AnalysisFacts:
    """Each row's jobs, its round's current revision and whether the caller may read
    it; reads follow the target, while round summaries can be public."""
    ids = [row.analysis_id for row in rows]
    shared_ids = (
        set(
            await session.scalars(
                sa.select(Analysis.analysis_id).where(
                    Analysis.analysis_id.in_(ids), shared_analysis(principal)
                )
            )
        )
        if ids
        else set()
    )
    job_ids: dict[UUID, list[UUID]] = {}
    if ids:
        pairs = await session.execute(
            sa.select(AnalysisJob.analysis_id, AnalysisJob.job_id)
            .where(AnalysisJob.analysis_id.in_(ids))
            .order_by(AnalysisJob.job_id)
        )
        for analysis_id, job_id in pairs.all():
            job_ids.setdefault(analysis_id, []).append(job_id)
    trial_ids: dict[UUID, list[UUID]] = {}
    if job_ids:
        pairs = await session.execute(
            sa.select(AnalysisTrial.analysis_id, AnalysisTrial.trial_id)
            .where(AnalysisTrial.analysis_id.in_(job_ids))
            .order_by(AnalysisTrial.trial_id)
        )
        for analysis_id, trial_id in pairs.all():
            trial_ids.setdefault(analysis_id, []).append(trial_id)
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
    private_jobs: set[UUID] = set()
    if every_job:
        found_owners = await session.execute(
            sa.select(JobSubmission.job_id, JobSubmission.submitted_by).where(
                JobSubmission.job_id.in_(every_job)
            )
        )
        owners = {job_id: owner for job_id, owner in found_owners.all()}
        from ge_api.services.visibility import job_evidence_allowed

        private_jobs = set(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id.in_(every_job),
                    ~job_evidence_allowed(principal),
                )
            )
        )

    from ge_api.services.visibility import trial_readable_to

    # A report hides from a reader who cannot open an input it read; a purge hides none.
    group_reports = [r for r in rows if r.target_kind == AnalysisTarget.RUN_GROUP]
    round_reports = [r for r in rows if r.target_kind == AnalysisTarget.ROUND]
    job_reports = [r for r in rows if r.target_kind == AnalysisTarget.JOBS]
    readable_groups = await _readable_groups(
        session,
        {r.group_id for r in group_reports if r.group_id is not None},
        group_trial_evidence_readable_to(principal),
    )
    hidden_rounds = await _rounds_reading_hidden(
        session,
        {r.round_id for r in round_reports if r.round_id is not None},
        trial_readable_to(principal),
    )
    hidden_trials = await _hidden_trials(
        session,
        {job for r in job_reports for job in job_ids.get(r.analysis_id, [])},
        trial_readable_to(principal),
    )
    hidden_inputs = (
        {r.analysis_id for r in group_reports if r.group_id not in readable_groups}
        | {r.analysis_id for r in round_reports if r.round_id in hidden_rounds}
        | {
            r.analysis_id
            for r in job_reports
            if _hidden_job(job_ids.get(r.analysis_id, []), hidden_trials) is not None
        }
    )

    comparison_ids = [
        row.analysis_id for row in rows if row.target_kind == AnalysisTarget.COMPARISON
    ]
    comparisons: dict[UUID, list[Analysis]] = {}
    if comparison_ids:
        links = await session.execute(
            sa.select(AnalysisSource.analysis_id, Analysis)
            .join(Analysis, Analysis.analysis_id == AnalysisSource.source_analysis_id)
            .where(AnalysisSource.analysis_id.in_(comparison_ids))
        )
        for comparison_id, source in links:
            comparisons.setdefault(comparison_id, []).append(source)
        originals = [
            source
            for linked in comparisons.values()
            for source in linked
            if source.target_kind != AnalysisTarget.COMPARISON
        ]
        source_facts = await analysis_facts(session, originals, principal)
    else:
        source_facts = None

    refinement_access: set[UUID] = set()
    private_rows = [
        row
        for row in rows
        if row.submitted_by == principal.user_id
        and (
            row.target_kind == AnalysisTarget.REFINEMENT
            or row.skill_overlay_id is not None
        )
    ]
    if private_rows:
        from ge_api.db.tables.skill_refinements import SkillRefinement
        from ge_api.db.tables.task_qa import TaskQaSession
        from ge_api.services.task_qa import authorize_context

        refinement_rows = list(
            await session.execute(
                sa.select(SkillRefinement, TaskQaSession)
                .join(
                    TaskQaSession,
                    TaskQaSession.session_id == SkillRefinement.session_id,
                )
                .where(
                    TaskQaSession.owner_id == principal.user_id,
                    sa.or_(
                        SkillRefinement.analysis_id.in_(
                            [r.analysis_id for r in private_rows]
                        ),
                        SkillRefinement.candidate_overlay_id.in_(
                            [
                                r.skill_overlay_id
                                for r in private_rows
                                if r.skill_overlay_id
                            ]
                        ),
                    ),
                )
            )
        )
        by_analysis = {
            revision.analysis_id: (revision, conversation)
            for revision, conversation in refinement_rows
        }
        by_overlay = {
            revision.candidate_overlay_id: (revision, conversation)
            for revision, conversation in refinement_rows
        }
        checked: dict[tuple[UUID | None, str], bool] = {}
        for row in private_rows:
            match = (
                by_analysis.get(row.analysis_id)
                if row.target_kind == AnalysisTarget.REFINEMENT
                else by_overlay.get(row.skill_overlay_id)
            )
            if match is None:
                continue
            revision, conversation = match
            key = (
                conversation.benchmark_id,
                json.dumps(revision.context, sort_keys=True),
            )
            if key not in checked:
                try:
                    await authorize_context(
                        session, principal, conversation.benchmark_id, revision.context
                    )
                except HTTPException:
                    checked[key] = False
                else:
                    checked[key] = True
            if checked[key]:
                refinement_access.add(row.analysis_id)

    def readable(row: Analysis) -> bool:
        """Whether the caller may read *row*: `viewer_owns` over every job it names."""
        if row.owner_only and row.submitted_by != principal.user_id:
            return False
        if row.analysis_id in hidden_inputs:
            return False
        if private_jobs.intersection(job_ids.get(row.analysis_id, [])):
            return False
        if not row.public_inputs and not (
            principal.is_admin
            or row.submitted_by == principal.user_id
            or row.target_kind == AnalysisTarget.COMPARISON
        ):
            return False
        if (
            row.skill_overlay_id is not None
            and row.analysis_id not in refinement_access
        ):
            return False
        if row.target_kind == AnalysisTarget.REFINEMENT:
            return row.analysis_id in refinement_access
        if row.target_kind == AnalysisTarget.COMPARISON:
            # Comparisons remain launcher/operator-private even when sources are shared.
            # Source access does not grant access to another launcher's report.
            sources = comparisons.get(row.analysis_id, [])
            return (
                bool(sources)
                and (principal.is_admin or row.submitted_by == principal.user_id)
                and source_facts is not None
                and all(
                    s.analysis_id in source_facts.readable
                    and may_read_analysis_metrics(s, principal)
                    for s in sources
                )
            )
        if row.target_kind == AnalysisTarget.ROUND:
            # A report that read only its launcher's runs is open to all; one that read
            # another's (an admin's launch reads every member) goes to admins and them.
            return (
                row.public_inputs
                or principal.is_admin
                or row.submitted_by == principal.user_id
            )
        if row.target_kind == AnalysisTarget.RUN_GROUP:
            group = groups.get(row.group_id) if row.group_id else None
            return can_read_run_group(group, principal) or row.analysis_id in shared_ids
        named = job_ids.get(row.analysis_id, [])
        # Review (Devin, PR 814), shown harmless: a purge deletes a run's files, not the
        # analysis its owner published; readers stay that owner and admins, the same
        # people who could read the run, so purging widens nothing.
        if principal.is_admin or row.analysis_id in shared_ids:
            return True
        return bool(named) and all(owners.get(j) == principal.user_id for j in named)

    retained_refinements = await retained_refinement_analysis_ids(session, ids)
    return AnalysisFacts(
        job_ids=job_ids,
        trial_ids=trial_ids,
        current_revisions=revisions,
        readable=frozenset(row.analysis_id for row in rows if readable(row)),
        source_ids={
            key: sorted(s.analysis_id for s in sources)
            for key, sources in comparisons.items()
        },
        stale=frozenset(
            row.analysis_id
            for row in rows
            if (
                row.round_id is not None
                and row.round_revision is not None
                and revisions.get(row.round_id, row.round_revision) > row.round_revision
            )
            or (
                source_facts is not None
                and any(
                    source.analysis_id in source_facts.stale
                    for source in comparisons.get(row.analysis_id, [])
                )
            )
        ),
        cancellable=frozenset(
            row.analysis_id
            for row in rows
            if row.status == AnalysisStatus.QUEUED and may_cancel(row, principal)
        ),
        deletable=frozenset(
            row.analysis_id
            for row in rows
            if may_delete(row, principal)
            and row.analysis_id not in retained_refinements
        ),
    )


# Review (Sonnet first-push), shown out of scope: matching datasets via community_scope
# would pull custom-benchmark jobs analyses onto public datasets and add a second rule;
# 42/42 production jobs analyses belong to a RunGroup via credited_membership, so this
# stays on RunGroup + credited_membership + CompletedRound.
def _benchmark_analyses_filter(
    *, dataset_id: UUID | None, custom_benchmark_id: UUID | None
) -> sa.ColumnElement[bool]:
    """Match round, run-group and credited-jobs analyses of one benchmark."""
    benchmark_groups = sa.select(RunGroup.group_id).where(
        RunGroup.dataset_id == dataset_id
        if dataset_id is not None
        else RunGroup.custom_benchmark_id == custom_benchmark_id
    )
    credited = credited_membership(
        sa.select(AnalysisJob.job_id).distinct(), group_ids=benchmark_groups
    )
    arms: list[sa.ColumnElement[bool]] = [
        sa.and_(
            Analysis.target_kind == AnalysisTarget.RUN_GROUP,
            Analysis.group_id.in_(benchmark_groups),
        ),
        sa.and_(
            Analysis.target_kind == AnalysisTarget.JOBS,
            sa.exists().where(
                AnalysisJob.analysis_id == Analysis.analysis_id,
                AnalysisJob.job_id.in_(sa.select(credited.c.job_id)),
            ),
        ),
    ]
    if dataset_id is not None:
        arms.append(
            sa.and_(
                Analysis.target_kind == AnalysisTarget.ROUND,
                Analysis.round_id.in_(
                    sa.select(CompletedRound.round_id).where(
                        CompletedRound.dataset_id == dataset_id
                    )
                ),
            )
        )
    return sa.or_(*arms)


async def list_analyses(
    session: AsyncSession,
    spec: AnalysisTargetSpec | None,
    principal: Principal,
    *,
    limit: int | None,
    only: AnalysisStatus | None = None,
    comparisons: bool = False,
    dataset_id: UUID | None = None,
    custom_benchmark_id: UUID | None = None,
    before: tuple[datetime, UUID] | None = None,
) -> list[tuple[Analysis, str | None]]:
    """The target's or benchmark's newest *limit* analyses, all when None (of status
    *only* if given), with publishers' names; for a job, only readable jobs'."""
    query = sa.select(Analysis, User.display_name).outerjoin(
        User, User.user_id == Analysis.submitted_by
    )
    if not principal.is_admin:
        query = query.where(
            sa.or_(
                Analysis.public_inputs,
                Analysis.submitted_by == principal.user_id,
                shared_analysis(principal),
            )
        )
    if only is not None:
        query = query.where(Analysis.status == only)
    if dataset_id is not None or custom_benchmark_id is not None:
        query = query.where(
            _benchmark_analyses_filter(
                dataset_id=dataset_id, custom_benchmark_id=custom_benchmark_id
            )
        )
        if not principal.is_admin:
            # Prefilter unreadable jobs/run_group rows before the 50-row batch loop
            # so other users' public_inputs reports cannot force extra DB batches.
            foreign_job = (
                sa.select(sa.literal(1))
                .select_from(AnalysisJob)
                .join(JobSubmission, JobSubmission.job_id == AnalysisJob.job_id)
                .where(
                    AnalysisJob.analysis_id == Analysis.analysis_id,
                    JobSubmission.submitted_by.is_distinct_from(principal.user_id),
                    ~shared_job(principal, JobSubmission.job_id),
                )
                .exists()
            )
            owned_group = (
                sa.select(sa.literal(1))
                .select_from(RunGroup)
                .where(
                    RunGroup.group_id == Analysis.group_id,
                    RunGroup.submitted_by == principal.user_id,
                )
                .exists()
            )
            query = query.where(
                sa.or_(
                    Analysis.target_kind == AnalysisTarget.ROUND,
                    shared_analysis(principal),
                    sa.and_(
                        Analysis.target_kind == AnalysisTarget.RUN_GROUP,
                        owned_group,
                    ),
                    sa.and_(
                        Analysis.target_kind == AnalysisTarget.JOBS,
                        ~foreign_job,
                    ),
                )
            )
    elif spec is not None and spec.kind is AnalysisTarget.ROUND:
        query = query.where(Analysis.round_id == spec.round_id)
        if not principal.is_admin:
            # As `analysis_facts` reads it, filtered before the limit so a private
            # report cannot push an older public one off the page.
            query = query.where(
                sa.or_(
                    Analysis.public_inputs,
                    Analysis.submitted_by == principal.user_id,
                )
            )
    elif spec is not None and spec.kind is AnalysisTarget.RUN_GROUP:
        query = query.where(Analysis.group_id == spec.group_id)
    else:
        assert spec is not None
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
                    ~shared_job(principal, JobSubmission.job_id),
                )
                .exists()
            )
            query = query.where(~foreign)
    if comparisons:
        source_ids = query.with_only_columns(Analysis.analysis_id)
        query = (
            sa.select(Analysis, User.display_name)
            .outerjoin(User, User.user_id == Analysis.submitted_by)
            .where(
                Analysis.analysis_id.in_(
                    sa.select(AnalysisSource.analysis_id).where(
                        AnalysisSource.source_analysis_id.in_(source_ids)
                    )
                )
            )
        )
    query = query.where(
        sa.or_(
            Analysis.owner_only.is_(False), Analysis.submitted_by == principal.user_id
        )
    )
    result: list[tuple[Analysis, str | None]] = []
    # Rows per query, whatever *limit* asks; the limit only says where the list stops.
    batch_size = 50
    cursor = before
    while limit is None or len(result) < limit:
        page = query
        if cursor is not None:
            page = page.where(
                sa.tuple_(Analysis.created_at, Analysis.analysis_id) < cursor
            )
        rows = (
            await session.execute(
                page.order_by(
                    Analysis.created_at.desc(), Analysis.analysis_id.desc()
                ).limit(batch_size)
            )
        ).all()
        if not rows:
            break
        facts = await analysis_facts(session, [row for row, _ in rows], principal)
        result.extend(
            (row, name) for row, name in rows if row.analysis_id in facts.readable
        )
        if len(rows) < batch_size:
            break
        last = rows[-1][0]
        cursor = (last.created_at, last.analysis_id)
    return result[:limit]


async def require_comparison_metrics(
    session: AsyncSession, storage: ObjectStorage, analysis: Analysis
) -> None:
    """Only hosted extractor reports with supported metrics can feed a comparison."""
    if analysis.agent is None:
        raise AnalysisRefused(
            f"run {ANALYZE_NAME} for this source; "
            "uploaded reports are not verified metrics"
        )
    if analysis.status != AnalysisStatus.READY:
        return
    if await find_analysis_file(session, storage, analysis, "metrics.json") is None:
        raise AnalysisRefused(
            f"run {ANALYZE_NAME} again for this source to extract comparison metrics"
        )
    try:
        content = (
            await read_analysis_file(session, storage, analysis, "metrics.json")
        ).content
        metrics = await asyncio.to_thread(json.loads, content)
        supported = (
            isinstance(metrics, dict)
            and metrics.get("schema") == 1
            and metrics.get("extractor_version") == 1
            and isinstance(metrics.get("executions"), list)
        )
    except (ValueError, RecursionError):
        supported = False
    if not supported:
        raise AnalysisRefused(
            f"run {ANALYZE_NAME} again; this source has unsupported comparison metrics"
        )


def without_measured(entry: Any) -> Any:
    """*entry* with no `measured` key, a word only the app may write."""
    if not isinstance(entry, dict):
        return entry
    return {key: value for key, value in entry.items() if key != "measured"}


async def read_recommendations(
    session: AsyncSession, storage: ObjectStorage, analysis: Analysis
) -> dict[str, Any]:
    """Require a readable recommendation object before accepting follow-up context, and
    keep no `measured` numbers of a report's own: the next analyst must trust those."""
    try:
        document = await read_analysis_file(
            session, storage, analysis, "recommendations.json"
        )
        value = await asyncio.to_thread(json.loads, document.content)
    except (TaskTreeError, ValueError, RecursionError) as exc:
        raise AnalysisRefused(
            "previous analysis has no readable recommendations"
        ) from exc
    if not isinstance(value, dict) or not isinstance(value.get("suggestions"), list):
        raise AnalysisRefused(
            "previous analysis recommendations must contain a suggestions list"
        )
    kept = without_measured(value)
    for name in ("suggestions", "known_issues"):
        if isinstance(kept.get(name), list):
            kept[name] = [without_measured(entry) for entry in kept[name]]
    return kept


#: Rows per INSERT: Postgres binds at most 32,767 parameters a statement, one a column.
_FILE_ROWS_PER_INSERT = 32_767 // len(AnalysisFile.__table__.columns)
#: Rows a full walk holds at once (`iter_analysis_files`).
_FILE_PAGE = 1_000


async def record_analysis_files(
    session: AsyncSession, analysis_id: UUID, entries: Iterable[LayerEntry]
) -> None:
    """Record each file entry of an analysis as a row; folders are not rows."""
    batch: list[dict[str, Any]] = []
    for entry in entries:
        if entry.directory:
            continue
        assert entry.digest is not None
        batch.append(
            {
                "analysis_id": analysis_id,
                "path": entry.path,
                "digest": entry.digest,
                "size_bytes": entry.size or 0,
                "mode": REGULAR_MODE if entry.mode is None else entry.mode,
                "narrative": narrative_path(entry.path),
            }
        )
        if len(batch) == _FILE_ROWS_PER_INSERT:
            await _insert_file_rows(session, batch)
            batch = []
    if batch:
        await _insert_file_rows(session, batch)


async def _insert_file_rows(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """One batch of file rows; a row another reader already recorded is kept."""
    await session.execute(pg_insert(AnalysisFile).values(rows).on_conflict_do_nothing())


async def index_analysis_files(
    session: AsyncSession, storage: ObjectStorage, analysis: Analysis
) -> None:
    """Rows for a ready analysis filed before rows existed, from its manifest, once;
    every later read finds them and decodes nothing."""
    if analysis.manifest_digest is None:
        return
    indexed = await session.scalar(
        sa.select(sa.literal(True))
        .where(AnalysisFile.analysis_id == analysis.analysis_id)
        .limit(1)
    )
    if indexed:
        return
    entries = await read_manifest(storage, analysis.manifest_digest, subject="analysis")
    await record_analysis_files(session, analysis.analysis_id, entries)


async def analysis_file_page(
    session: AsyncSession,
    storage: ObjectStorage,
    analysis: Analysis,
    *,
    after: str | None,
    limit: int,
    narrative_only: bool = False,
    offset: int = 0,
) -> list[AnalysisFile]:
    """Up to *limit* files of the analysis after path *after* (or past the first
    *offset*), sorted by path; only the narrative ones when *narrative_only*."""
    if after is not None:
        requested_manifest_path(after, "analysis")
    await index_analysis_files(session, storage, analysis)
    query = (
        sa.select(AnalysisFile)
        .where(AnalysisFile.analysis_id == analysis.analysis_id)
        .order_by(AnalysisFile.path)
        .offset(offset)
        .limit(limit)
    )
    if after is not None:
        query = query.where(AnalysisFile.path > after)
    if narrative_only:
        query = query.where(AnalysisFile.narrative)
    return list(await session.scalars(query))


async def iter_analysis_files(
    session: AsyncSession,
    storage: ObjectStorage,
    analysis: Analysis,
    *,
    narrative_only: bool = False,
) -> AsyncIterator[AnalysisFile]:
    """Every file of the analysis by path, read a page at a time."""
    after: str | None = None
    while True:
        page = await analysis_file_page(
            session,
            storage,
            analysis,
            after=after,
            limit=_FILE_PAGE,
            narrative_only=narrative_only,
        )
        for row in page:
            yield row
        if len(page) < _FILE_PAGE:
            return
        after = page[-1].path


async def find_analysis_file(
    session: AsyncSession, storage: ObjectStorage, analysis: Analysis, path: str
) -> AnalysisFile | None:
    """The row of one file of the analysis, or None when it has no such file; a path
    that cannot name a file (NUL, absolute, dot segments) is refused first."""
    requested_manifest_path(path, "analysis")
    await index_analysis_files(session, storage, analysis)
    return await session.get(AnalysisFile, (analysis.analysis_id, path))


async def read_analysis_file(
    session: AsyncSession, storage: ObjectStorage, analysis: Analysis, path: str
) -> TaskFile:
    """One bounded UTF-8 file of the analysis, found by its row."""
    if analysis.manifest_digest is None:
        raise TaskFileNotFound(f"analysis {analysis.analysis_id} has no report yet")
    row = await find_analysis_file(session, storage, analysis, path)
    if row is None:
        raise TaskFileNotFound(f"analysis has no file {path}")
    entry = LayerEntry(row.path, row.digest, row.size_bytes, mode=row.mode)
    return await read_manifest_file(
        storage, (entry,), path, subject="analysis", max_bytes=report_file_limit(path)
    )
