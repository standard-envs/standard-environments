"""Owner-selected terminal-run deletion with preview, durable audit, and
CAS protection."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    CanonicalDatasetTask,
    JobProviderPhase,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunPurge,
    Task,
    Trial,
    TrialAnalysis,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialRecord,
    TrialReward,
    TrialSeatGradeReport,
    TrialTranscriptProjection,
)
from ge_api.db.tables.skill2env import Skill2EnvShareRequest
from ge_api.services.bundles import lock_task_identities
from ge_api.services.display_purge import delete_job_displays
from ge_api.services.run_group_retries import _recoverable_result_clause
from ge_api.services.run_outputs import LiveRelayStore
from ge_api.services.run_purge import (
    PreviewExpired,
    PurgeJobOutcome,
    RunPurgeFilterValues,
    _BucketStepFailed,
    _consume_preview,
    _feeds_an_active_regrade_clause,
    _LocalStepFailed,
    _purge_bucket,
    _purge_local,
    _record_outcome,
    _store_preview,
    preview_job_ids,
)
from ge_api.services.trial_policy import (
    authoritative_trial,
    completed_graded_run,
    counted_trial,
)
from ge_api.services.visibility import public_task_trial_clause
from ge_core.ports.runner import RunStatus

TERMINAL_STATUSES = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


#: The most runs one confirmation deletes; each purge holds a connection while it runs.
MAX_SELECTED_RUNS = 200
#: Ids per eligibility query, well inside Postgres's 32,767 bind-parameter limit.
_ELIGIBLE_CHUNK = 1000


def regrade_lineage(seed: sa.Select[tuple[UUID]]) -> sa.Select[tuple[UUID]]:
    """The jobs *seed* selects, and every regrade or retry of one of them, however deep
    the chain runs; an owner delete passes it as `within_job_ids`."""
    lineage = seed.cte("lineage", recursive=True)
    child = aliased(JobSubmission)
    lineage = lineage.union(
        sa.select(child.job_id)
        .select_from(lineage)
        .outerjoin(Trial, Trial.job_id == lineage.c.job_id)
        .join(
            child,
            sa.or_(
                child.source_agent_job_id == lineage.c.job_id,
                child.retry_of_trial_id == Trial.trial_id,
            ),
        )
    )
    return sa.select(lineage.c.job_id)


def judge_added_to(owners: Collection[str]) -> sa.ColumnElement[bool]:
    """A job that is another judge's grading of a run *owners* submitted, whoever added
    it: a child of that run, so it goes when the run goes (principal, 2026-10-13)."""
    graded = aliased(Trial)
    return sa.and_(
        JobSubmission.adds_grade,
        sa.exists()
        .where(
            graded.trial_id == JobSubmission.retry_of_trial_id,
            graded.submitted_by.in_(owners),
        )
        .correlate(JobSubmission),
    )


async def _with_added_judges(session: AsyncSession, ids: list[UUID]) -> list[UUID]:
    """*ids*, then every unpurged additional grading of a run among them."""
    added = await session.scalars(
        sa.select(JobSubmission.job_id)
        .join(Trial, Trial.trial_id == JobSubmission.retry_of_trial_id)
        .where(
            Trial.job_id.in_(ids),
            JobSubmission.adds_grade,
            JobSubmission.purged_at.is_(None),
        )
        .order_by(JobSubmission.job_id)
    )
    return list(dict.fromkeys([*ids, *added]))


async def lock_job_identities(
    session: AsyncSession,
    ids: list[UUID],
    *,
    within: set[tuple[str, str]] | None = None,
) -> set[tuple[str, str]]:
    """Lock the runs' task identities (`lock_task_identities`) and return them; one
    outside `within`, locked earlier, refuses before any lock."""
    rows = await session.execute(
        sa.select(Task.org, Task.name)
        .join(Trial, Trial.task_id == Task.task_id)
        .where(Trial.job_id.in_(ids))
        .distinct()
    )
    identities = {(row.org, row.name) for row in rows}
    if within is not None and not identities <= within:
        raise ValueError("selected runs changed; preview again")
    await lock_task_identities(session, identities)
    return identities


async def _eligible(
    session: AsyncSession,
    owner_id: str,
    ids: list[UUID],
    *,
    lock: bool = False,
    submitters: Collection[str] = (),
    selected: list[UUID] | None = None,
    held_identities: set[tuple[str, str]] | None = None,
) -> list[JobSubmission]:
    """Only terminal runs submitted by the owner (or one of `submitters`) without
    live evidence consumers qualify; `selected` is the whole selection of `ids`."""
    analysis_job = aliased(JobSubmission)
    active_analysis = (
        sa.select(TrialAnalysis.job_id)
        .join(Trial, Trial.trial_id == TrialAnalysis.source_trial_id)
        .join(analysis_job, analysis_job.job_id == TrialAnalysis.job_id)
        .where(
            Trial.job_id == JobSubmission.job_id,
            analysis_job.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
        .correlate(JobSubmission)
        .exists()
    )
    shared_trial = (
        sa.exists()
        .where(
            Trial.job_id == JobSubmission.job_id,
            sa.exists().where(
                Skill2EnvShareRequest.status == "pending",
                Trial.trial_id == sa.any_(Skill2EnvShareRequest.selected_trial_ids),
            ),
        )
        .correlate(JobSubmission)
    )
    recoverable_child = sa.and_(
        _recoverable_result_clause(),
        sa.exists()
        .where(RunGroupAttemptCurrentExecution.job_id == JobSubmission.job_id)
        .correlate(JobSubmission),
    )
    regrade = aliased(JobSubmission)
    # One array bind, so a large selection stays inside Postgres's parameter limit.
    elsewhere = (
        regrade.job_id.not_in(ids)
        if selected is None
        else regrade.job_id != sa.all_(sa.literal(selected, ARRAY(sa.Uuid)))
    )
    retained_regrade = (
        sa.exists()
        .where(
            regrade.purged_at.is_(None),
            # A regrade deleted in the same selection holds nothing back.
            elsewhere,
            sa.or_(
                regrade.source_agent_job_id == JobSubmission.job_id,
                sa.exists()
                .where(
                    Trial.trial_id == regrade.retry_of_trial_id,
                    Trial.job_id == JobSubmission.job_id,
                )
                .correlate(regrade, JobSubmission),
            ),
            sa.exists().where(Trial.job_id == regrade.job_id).correlate(regrade),
        )
        .correlate(JobSubmission)
    )
    public_score = sa.and_(
        completed_graded_run(),
        sa.exists()
        .where(
            Trial.job_id == JobSubmission.job_id,
            authoritative_trial(Trial),
            counted_trial(Trial),
            public_task_trial_clause().correlate(Trial),
            sa.exists()
            .where(
                CanonicalDatasetTask.task_id == Trial.task_id,
                CanonicalDatasetTask.task_digest == Trial.task_digest,
            )
            .correlate(Trial),
        )
        .correlate(JobSubmission),
    )
    # Owner confirmation selects exact terminal IDs without an age cutoff.
    # The admin bulk sweep applies its separate older_than_days retention filter.
    query = (
        sa.select(JobSubmission)
        .where(
            JobSubmission.job_id.in_(ids),
            sa.or_(
                JobSubmission.submitted_by.in_({owner_id, *submitters}),
                judge_added_to({owner_id, *submitters}),
            ),
            JobSubmission.kind == "harbor_run",
            JobSubmission.status.in_(TERMINAL_STATUSES),
            JobSubmission.purged_at.is_(None),
            ~_feeds_an_active_regrade_clause(),
            ~active_analysis,
            ~shared_trial,
            ~recoverable_child,
            ~retained_regrade,
            ~public_score,
        )
        .order_by(JobSubmission.job_id)
    )
    if lock:
        await lock_job_identities(session, ids, within=held_identities)
        query = query.with_for_update(key_share=True).execution_options(
            populate_existing=True
        )
    return list(await session.scalars(query))


async def preview_owned_deletion(
    session: AsyncSession, owner_id: str, ids: list[UUID]
) -> dict:
    """Freeze and preview the selected eligible runs, with every judge added to one of
    them, for ten minutes."""
    ids = await _with_added_judges(session, list(dict.fromkeys(ids)))
    jobs = await _eligible(session, owner_id, ids)
    if {job.job_id for job in jobs} != set(ids):
        raise ValueError(
            "select only your terminal runs without active regrades, analyses, "
            "sharing requests, retained regrades, recoverable group results, "
            "or public canonical scores"
        )
    token, expires = await _freeze(session, owner_id, ids, jobs)
    return {"preview_token": token, "job_ids": ids, "expires_at": expires}


async def _freeze(
    session: AsyncSession, owner_id: str, ids: list[UUID], jobs: list[JobSubmission]
) -> tuple[str, datetime]:
    """Stores the ten-minute preview that binds exactly `ids` to the owner."""
    return await _store_preview(
        session,
        ids,
        RunPurgeFilterValues(
            statuses=frozenset(job.status for job in jobs),
            lanes=tuple(sorted({job.environment for job in jobs})),
            older_than_days=0,
        ),
        owner_id=owner_id,
    )


async def freeze_deletable_runs(
    session: AsyncSession,
    owner_id: str,
    ids: list[UUID],
    *,
    submitters: Collection[str] = (),
) -> tuple[str, datetime, list[UUID], int]:
    """Freezes up to 200 of `ids` that may go together, regrades before their sources;
    returns the token, its expiry, the frozen ids and how many of `ids` qualify now."""

    async def closed(jobs_ids: list[UUID]) -> list[JobSubmission]:
        """The runs among `jobs_ids` that qualify together: a source whose regrade is
        not among them is held back by it, so drop it until nothing more drops."""
        while True:
            kept: list[JobSubmission] = []
            for start in range(0, len(jobs_ids), _ELIGIBLE_CHUNK):
                chunk = jobs_ids[start : start + _ELIGIBLE_CHUNK]
                kept += await _eligible(
                    session, owner_id, chunk, submitters=submitters, selected=jobs_ids
                )
            if len(kept) == len(jobs_ids):
                return kept
            jobs_ids = [job.job_id for job in kept]

    eligible = await closed(ids)
    ordered = await _children_first(session, eligible)
    chosen = await closed(ordered[:MAX_SELECTED_RUNS])
    frozen = [job.job_id for job in chosen]
    token, expires = await _freeze(session, owner_id, frozen, chosen)
    return token, expires, frozen, len(eligible)


async def _children_first(
    session: AsyncSession, jobs: list[JobSubmission]
) -> list[UUID]:
    """The selected job ids, each regrade before the run it regraded, so purging the
    regrade first frees its source within one confirmation."""
    selected = {job.job_id for job in jobs}
    rows = await session.execute(
        sa.select(Trial.trial_id, Trial.job_id).where(
            Trial.trial_id.in_(
                [job.retry_of_trial_id for job in jobs if job.retry_of_trial_id]
            )
        )
    )
    retried: dict[UUID, UUID] = {trial_id: job_id for trial_id, job_id in rows}
    parent: dict[UUID, UUID] = {}
    for job in jobs:
        source = job.source_agent_job_id or (
            retried.get(job.retry_of_trial_id) if job.retry_of_trial_id else None
        )
        if source is not None and source in selected and source != job.job_id:
            parent[job.job_id] = source

    def depth(job_id: UUID) -> int:
        """How many selected runs lie above this one in its regrade chain."""
        steps, seen, current = 0, {job_id}, parent.get(job_id)
        while current is not None and current not in seen:
            steps, seen, current = steps + 1, seen | {current}, parent.get(current)
        return steps

    # Review (PR 844) raised a regrade cycle: none can be written, since a regrade's
    # lineage is set once at insert to an existing job or trial (jobs.py,
    # run_group_retries.py) and never reassigned; `depth` still stops on a hand-made
    # cycle, so it fails cleanly rather than looping.
    return sorted(selected, key=lambda job_id: (-depth(job_id), str(job_id)))


async def delete_owned_runs(
    session: AsyncSession,
    owner_id: str,
    token: str,
    *,
    live_relay_store: LiveRelayStore,
    data_root: Path,
    # Refuses a preview that bound any other set of runs.
    expected_job_ids: set[UUID] | None = None,
    # Who the audit names as asking; the owner when unset.
    requested_by: str | None = None,
    # Widens whose runs may go beyond the owner's own.
    submitters: Collection[str] = (),
    # Refuses a preview naming any run outside it.
    within_job_ids: set[UUID] | None = None,
    # Refuses a run whose task identity the caller did not lock first.
    held_identities: set[tuple[str, str]] | None = None,
) -> dict:
    """Delete the previewed runs' outputs but keep task CAS and job tombstones; each
    keyword's comment says how it bounds the preview or names the audit's credit."""
    # Identities before the token row, as a benchmark confirm takes them before its
    # benchmark row, so two confirms of one token wait on each other, never deadlock.
    held = await lock_job_identities(
        session,
        await preview_job_ids(session, token, owner_id=owner_id),
        within=held_identities,
    )
    try:
        entry = await _consume_preview(session, token, owner_id=owner_id)
    except PreviewExpired as exc:
        raise ValueError("deletion preview expired; preview again") from exc
    ids = list(entry.job_ids)
    if expected_job_ids is not None and set(ids) != expected_job_ids:
        raise ValueError("the previewed runs changed; preview again")
    if within_job_ids is not None and not set(ids) <= within_job_ids:
        raise ValueError("the preview names runs from elsewhere; preview again")
    jobs = await _eligible(
        session,
        owner_id,
        ids,
        lock=True,
        submitters=submitters,
        held_identities=held,
    )
    fresh_jobs = await _eligible(session, owner_id, ids, submitters=submitters)
    if {job.job_id for job in fresh_jobs} != set(ids):
        raise ValueError("selected runs changed; preview again")
    ids = await _children_first(session, jobs)
    purge = RunPurge(
        requested_by=requested_by or owner_id,
        statuses=sorted({job.status.value for job in jobs}),
        lanes=sorted({job.environment for job in jobs}),
        older_than_days=0,
        job_ids=ids,
    )
    session.add(purge)
    await session.flush()
    purge_id = purge.purge_id
    await session.commit()
    deleted, failed = [], []
    for job_id in ids:
        bucket = local = 0
        lane = "unknown"
        step = "eligibility"
        try:
            current = await _eligible(
                session, owner_id, [job_id], lock=True, submitters=submitters
            )
            fresh = await _eligible(session, owner_id, [job_id], submitters=submitters)
            if not current or not fresh:
                raise ValueError("selected run changed before deletion")
            job = current[0]
            lane = job.environment
            phases = list(
                await session.scalars(
                    sa.select(JobProviderPhase.phase)
                    .where(JobProviderPhase.job_id == job_id)
                    .distinct()
                )
            )
            step = "bucket"
            bucket = await _purge_bucket(job, phases, live_relay_store)
            step = "local"
            local = await _purge_local(job, data_root)
            step = "database"
            trial_ids = sa.select(Trial.trial_id).where(Trial.job_id == job_id)
            await session.execute(
                sa.delete(TrialMetricProjection).where(
                    TrialMetricProjection.trial_id.in_(trial_ids)
                )
            )
            await session.execute(
                sa.delete(TrialRecord).where(TrialRecord.trial_id.in_(trial_ids))
            )
            await delete_job_displays(session, job_id)
            await session.execute(
                sa.delete(TrialTranscriptProjection).where(
                    TrialTranscriptProjection.trial_id.in_(trial_ids)
                )
            )
            await session.execute(
                sa.delete(TrialReward).where(TrialReward.trial_id.in_(trial_ids))
            )
            await session.execute(
                sa.delete(TrialSeatGradeReport).where(
                    TrialSeatGradeReport.grade_trial_id.in_(trial_ids)
                )
            )
            await session.execute(
                sa.delete(TrialCriterionResult).where(
                    TrialCriterionResult.trial_id.in_(trial_ids)
                )
            )
            await session.execute(
                sa.update(Trial)
                .where(Trial.job_id == job_id)
                .values(artifacts_digest=None)
            )
            job.purged_at = datetime.now(UTC)
            await _record_outcome(
                session,
                purge_id,
                PurgeJobOutcome(
                    job_id,
                    lane,
                    True,
                    bucket,
                    local,
                    None,
                    None,
                ),
            )
            deleted.append(job_id)
        except Exception as exc:  # noqa: BLE001 -- irreversible work retains its own durable failure audit
            if isinstance(exc, _BucketStepFailed):
                bucket = exc.deleted
            if isinstance(exc, _LocalStepFailed):
                local = exc.freed
            await session.rollback()
            await _record_outcome(
                session,
                purge_id,
                PurgeJobOutcome(
                    job_id,
                    lane,
                    False,
                    bucket,
                    local,
                    step,
                    "selected run deletion did not complete",
                ),
            )
            failed.append(job_id)
    return {
        "purge_id": str(purge_id),
        "deleted_job_ids": deleted,
        "failed_job_ids": failed,
    }
