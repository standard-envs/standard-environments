"""Task and trial visibility predicates plus share-management rules."""

from __future__ import annotations

from collections.abc import Sequence
from graphlib import CycleError, TopologicalSorter
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    ScoreRefreshQueue,
    Task,
    TaskShare,
    Trial,
)
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.schemas import WorkbenchTargets
from ge_api.services.benchmark_access import (
    CandidateJobIds,
    organization_run,
    shared_job,
    shared_job_exists,
)
from ge_api.services.benchmark_access import ran_a_draft as ran_a_draft
from ge_api.services.task_access import (
    QueryViewer,
    public_benchmark,
    public_member,
    shared_task,
    unapproved_origin,
)
from ge_api.services.task_access import (
    returned_fork as returned_fork,
)
from ge_api.services.task_access import (
    runnable_to as runnable_to,
)
from ge_api.services.task_access import (
    visible_to as visible_to,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import NOT_USER_SETTABLE, TaskVisibility
from ge_core.ports.identity import Principal


class VisibilityForbidden(PermissionError):
    """A forbidden visibility value or task-sharing operation."""


def private_job(job: JobSubmission) -> bool:
    """Whether a frozen run record carries owner-only skill instructions."""
    record = (job.harbor_job_config or {}).get("skill_overlay")
    return (job.harbor_job_config or {}).get("owner_only") is True or (
        isinstance(record, dict) and record.get("owner_only") is True
    )


def job_evidence_allowed(principal: QueryViewer | None) -> sa.ColumnElement[bool]:
    """Private skill execution evidence stays with its submitter."""
    private = sa.or_(
        sa.func.coalesce(
            JobSubmission.harbor_job_config["owner_only"].as_boolean(), False
        ),
        sa.func.coalesce(
            JobSubmission.harbor_job_config["skill_overlay"]["owner_only"].as_boolean(),
            False,
        ),
    )
    # A deleted user nulls `submitted_by`; False keeps a negated caller from passing it.
    return sa.or_(
        sa.func.coalesce(private, False).is_(False),
        sa.func.coalesce(JobSubmission.submitted_by == principal.user_id, False)
        if principal
        else sa.false(),
    )


def job_owned(principal: QueryViewer) -> sa.ColumnElement[bool]:
    """`runs.viewer_owns` as a filter: the caller's own runs, and for an admin every
    run that is not private skill evidence."""
    if principal.is_admin:
        return job_evidence_allowed(principal)
    return JobSubmission.submitted_by == principal.user_id


def viewer_owns(trial: Trial, principal: Principal) -> bool:
    """An owner reads their trial; admin access excludes private skill evidence."""
    return trial.submitted_by == principal.user_id or (
        principal.is_admin and not trial.owner_only
    )


def run_group_evidence_allowed(
    principal: QueryViewer, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Owner-only group metadata is visible only to its submitting principal."""
    return run_group_evidence_for(principal.user_id, group)


def run_group_evidence_for(
    user_id: str | sa.SQLColumnExpression[str], group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Apply group privacy to a viewer ID or the owner column of a joined benchmark."""
    return sa.or_(group.owner_only.is_(False), group.submitted_by == user_id)


def trial_evidence_allowed(
    principal: QueryViewer | None,
) -> sa.ColumnElement[bool]:
    """Persisted trial privacy survives removal of its job or refinement history."""
    foreign_job = (
        sa.exists()
        .where(
            JobSubmission.job_id == Trial.job_id,
            ~job_evidence_allowed(principal),
        )
        .correlate(Trial)
    )
    return sa.and_(
        sa.or_(
            Trial.owner_only.is_(False),
            Trial.submitted_by == principal.user_id
            if principal is not None
            else sa.false(),
        ),
        ~foreign_job,
    )


def _own_or_public(principal: QueryViewer) -> tuple[sa.ColumnElement[bool], ...]:
    """The trial grants that need no shared-run lineage: own trials, public tasks'."""
    return Trial.submitted_by == principal.user_id, public_task_trial_clause()


def _trial_readable_with(
    principal: QueryViewer | None,
    allowed: sa.ColumnElement[bool],
    shared: sa.ColumnElement[bool],
    *,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Combine trial evidence privacy with ownership, public, org and *shared*."""
    if principal is None:
        return sa.and_(allowed, sa.or_(public_task_trial_clause(), shared))
    return sa.and_(
        allowed,
        sa.or_(
            *_own_or_public(principal),
            shared,
            organization_run(
                principal, Trial.job_id, candidate_job_ids=candidate_job_ids
            ),
            grades_own_run(principal),
        ),
    )


def trial_readable_to(
    principal: QueryViewer | None,
    *,
    benchmark_id: Any | None = None,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Authorize a caller or synthetic benchmark audience for retained trial access."""
    allowed = trial_evidence_allowed(principal)
    if principal is not None and principal.is_admin:
        return allowed
    if principal is None and benchmark_id is None:
        return sa.and_(allowed, public_task_trial_clause())
    shared = shared_job(
        principal,
        Trial.job_id,
        benchmark_id=benchmark_id,
        candidate_job_ids=candidate_job_ids,
    )
    return _trial_readable_with(
        principal, allowed, shared, candidate_job_ids=candidate_job_ids
    )


def grades_own_run(principal: QueryViewer) -> sa.Exists:
    """A judge's additional grading of a run the caller owns, whoever added the judge:
    an owner sees every grading of their run (principal, 2026-10-23)."""
    graded = aliased(Trial)
    return (
        sa.exists()
        .where(
            JobSubmission.job_id == Trial.job_id,
            JobSubmission.adds_grade,
            graded.trial_id == JobSubmission.retry_of_trial_id,
            graded.submitted_by == principal.user_id,
        )
        .correlate(Trial)
    )


def _unpurged() -> sa.ColumnElement[bool]:
    """The trial's job has not been purged."""
    return ~sa.exists().where(
        JobSubmission.job_id == Trial.job_id, JobSubmission.purged_at.is_not(None)
    ).correlate(Trial)


def trial_visible_to(
    principal: QueryViewer | None,
    *,
    benchmark_id: Any | None = None,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Return visible trials for a caller or the row's least-privileged audience."""
    if principal is not None and principal.is_admin:
        return trial_readable_to(principal, benchmark_id=benchmark_id)
    if principal is None and benchmark_id is None:
        return trial_readable_to(None)
    return sa.and_(
        _unpurged(),
        trial_readable_to(
            principal,
            benchmark_id=benchmark_id,
            candidate_job_ids=candidate_job_ids,
        ),
    )


def trial_visible_to_candidates(
    principal: QueryViewer, candidate_job_ids: CandidateJobIds
) -> sa.ColumnElement[bool]:
    """`trial_visible_to` anchored to *candidate_job_ids* via positive `EXISTS`, for
    enclosing `EXISTS` set checks where NULL-job FALSE matches UNKNOWN."""
    allowed = trial_evidence_allowed(principal)
    if principal.is_admin:
        return allowed
    shared = shared_job_exists(principal, Trial.job_id, candidate_job_ids)
    return sa.and_(_unpurged(), _trial_readable_with(principal, allowed, shared))


def trial_plainly_visible_to(principal: QueryViewer) -> sa.ColumnElement[bool]:
    """The part of `trial_visible_to` that builds no shared-run lineage; a trial it
    admits is visible, so a set check needs the lineage only for those it leaves."""
    if principal.is_admin:
        return trial_visible_to(principal)
    return sa.and_(
        _unpurged(),
        trial_evidence_allowed(principal),
        sa.or_(*_own_or_public(principal)),
    )


def public_task_clause() -> sa.ColumnElement[bool]:
    """Return the task states whose trials may enter public run projections."""
    return sa.or_(
        Task.visibility == TaskVisibility.BENCHMARK,
        sa.and_(
            Task.visibility == TaskVisibility.LISTED,
            Task.state == ReviewState.ACCEPTED,
        ),
    )


def campaign_readable() -> sa.ColumnElement[bool]:
    """What any signed-in viewer reads, by REST or the replica: a started campaign on a
    dataset whose members are all still public, or on a published, live custom one."""
    hidden_member = sa.exists().where(
        CanonicalDatasetTask.dataset_id == Campaign.dataset_id,
        Task.task_id == CanonicalDatasetTask.task_id,
        Task.digest == CanonicalDatasetTask.task_digest,
        ~public_task_clause(),
    )
    published = sa.exists().where(
        CustomBenchmark.benchmark_id == Campaign.custom_benchmark_id,
        public_benchmark(),
    )
    return sa.and_(
        Campaign.status != "starting",
        ~hidden_member.correlate(Campaign),
        sa.or_(Campaign.custom_benchmark_id.is_(None), published.correlate(Campaign)),
    )


def carried_tile() -> sa.ColumnElement[bool]:
    """A tile a converted round carried in: finished on the round's trial and never
    claimed, so no pledge or run group of the campaign holds it."""
    return sa.and_(CampaignTask.state == "finished", CampaignTask.claimed_at.is_(None))


def campaign_job(
    job_id: UUID | sa.ColumnExpressionArgument[UUID | None],
) -> sa.ColumnElement[bool]:
    """A job a readable campaign's board links to, open to every signed-in user; a
    carried tile's job only while its trial, maybe an older version, reads for all."""
    return sa.exists().where(
        CampaignTask.job_id == job_id,
        Campaign.campaign_id == CampaignTask.campaign_id,
        campaign_readable(),
        sa.or_(
            ~carried_tile(),
            sa.exists().where(
                Trial.trial_id == CampaignTask.trial_id, signed_in_trial_clause()
            ),
        ),
    )


def job_detail_granted_to(
    principal: QueryViewer, job_ids: sa.Select[Any], *, board: bool
) -> sa.ColumnElement[bool]:
    """Grant job detail beyond ownership, including board jobs when requested;
    *job_ids* selects every job the statement tests."""
    grants = [
        shared_job(principal, JobSubmission.job_id, candidate_job_ids=job_ids),
        organization_run(principal, JobSubmission.job_id, candidate_job_ids=job_ids),
    ]
    if board:
        grants.append(campaign_job(JobSubmission.job_id))
    return sa.and_(job_evidence_allowed(principal), sa.or_(*grants))


def job_readable_to(
    principal: QueryViewer, job_ids: sa.Select[Any], *, board: bool
) -> sa.ColumnElement[bool]:
    """Authorize job detail by ownership, share, organization or campaign board. An
    admin's ownership is the evidence rule every grant repeats, so no grant adds one."""
    if principal.is_admin:
        return job_owned(principal)
    return sa.or_(
        job_owned(principal),
        job_detail_granted_to(principal, job_ids, board=board),
    )


def job_logs_readable_to(
    principal: QueryViewer, job_ids: sa.Select[Any]
) -> sa.ColumnElement[bool]:
    """Authorize stored run logs by ownership, share or organization only, matching
    non-board job-log access without campaign-board or public-task trace grants."""
    return job_readable_to(principal, job_ids, board=False)


def _targets_query(viewer: QueryViewer, tasks: bool, jobs: bool) -> sa.Select[Any]:
    """The tasks in `task_ids` and the runs in `job_ids`, each asked for only when its
    flag is set, whose workbench *viewer* may open."""
    # Local: run_group_visibility imports this module.
    from ge_api.services.run_group_visibility import bound_ids

    queries = []
    if tasks:
        queries.append(
            sa.select(
                sa.cast(sa.null(), sa.Uuid()).label("job_id"), Task.task_id
            ).where(Task.task_id == sa.any_(bound_ids("task_ids")), visible_to(viewer))
        )
    if jobs:
        asked = sa.select(sa.func.unnest(bound_ids("job_ids")).label("job_id")).cte()
        queries.append(
            sa.select(JobSubmission.job_id, Task.task_id)
            .join(Task, Task.task_id == JobSubmission.task_id)
            .where(
                JobSubmission.job_id == sa.any_(bound_ids("job_ids")),
                visible_to(viewer),
                job_readable_to(viewer, sa.select(asked.c.job_id), board=True),
            )
        )
    return sa.select(sa.union_all(*queries).subquery())


async def workbench_targets(
    session: AsyncSession, principal: Principal, task_ids: set[UUID], job_ids: set[UUID]
) -> WorkbenchTargets:
    """Check exact task and job targets in one batch after authorizing the response."""
    # Local: run_group_visibility imports this module.
    from ge_api.services.run_group_visibility import viewer_rows

    rows: Sequence[Any] = ()
    if task_ids or job_ids:
        rows = await viewer_rows(
            session,
            principal,
            _targets_query,
            bool(task_ids),
            bool(job_ids),
            task_ids=sorted(task_ids),
            job_ids=sorted(job_ids),
        )
    return WorkbenchTargets(
        tasks=[task for job, task in rows if job is None],
        jobs={job: task for job, task in rows if job is not None},
    )


def public_task_trial_clause() -> sa.ColumnElement[bool]:
    """THE public-task set (benchmark, listed+accepted, or a returned fork) for Trial
    rows; shared so trials/traces/runs cannot drift apart again (PR 102)."""
    return _trial_on(sa.or_(public_task_clause(), returned_fork()))


def signed_in_trial_clause() -> sa.ColumnElement[bool]:
    """A Trial every signed-in user may read: on a public task, a returned fork or a
    published benchmark's member, with the same evidence and review checks."""
    return _trial_on(
        sa.or_(public_task_clause(), returned_fork(), public_member(Task.task_id))
    )


def carried_trial_clause(benchmark_id: Any) -> sa.ColumnElement[bool]:
    """A Trial a campaign tile may rest on: one every signed-in user may read, or an
    earlier version of a task the campaign's Community benchmark still holds."""
    # The Community leaderboard keeps counting a shared group's run of the version it
    # launched after a fix replaces that version, so the tile keeps its score too.
    return sa.or_(signed_in_trial_clause(), _trial_on(superseded_version(benchmark_id)))


def superseded_version(
    benchmark_id: Any, *, public: bool = False
) -> sa.ColumnElement[bool]:
    """Whether `Task` is an earlier version of a task *benchmark_id* holds at its
    digest; with *public*, only while it is live and that held version approved."""
    newer = aliased(Task, name="held_version")
    published = (
        [
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
            public_benchmark(),
            ~unapproved_origin(newer.task_id),
        ]
        if public
        else []
    )
    held = sa.exists().where(
        CustomBenchmarkTask.benchmark_id == benchmark_id,
        newer.task_id == CustomBenchmarkTask.task_id,
        newer.digest == CustomBenchmarkTask.task_digest,
        newer.org == Task.org,
        newer.name == Task.name,
        newer.version > Task.version,
        *published,
    )
    # A column in *benchmark_id* may come from two queries out, which SQLAlchemy would
    # otherwise list here again, matching every benchmark's row instead of that one.
    return held.correlate_except(CustomBenchmarkTask, CustomBenchmark, newer)


def public_history(benchmark_id: Any) -> sa.ColumnElement[bool]:
    """Whether this task is an approved, caseless earlier version of a task the
    live published benchmark holds."""
    return sa.and_(
        Task.case_key.is_(None),
        ~unapproved_origin(Task.task_id),
        superseded_version(benchmark_id, public=True),
    )


def _trial_on(task_clause: sa.ColumnElement[bool]) -> sa.ColumnElement[bool]:
    """A Trial on a task meeting *task_clause*, with no private evidence, no draft run
    and no version awaiting security review."""
    return sa.exists().where(
        sa.and_(
            Task.task_id == Trial.task_id,
            Trial.owner_only.is_(False),
            ~sa.exists()
            .where(JobSubmission.job_id == Trial.job_id, ~job_evidence_allowed(None))
            .correlate(Trial),
            ~ran_a_draft(Trial.job_id).correlate(Trial),
            ~unapproved_origin(Trial.task_id),
            task_clause,
        )
    )


async def may_edit(session: AsyncSession, task: Task, principal: Principal) -> bool:
    """Return whether *principal* may edit *task*."""
    if principal.is_admin or task.contributor_id == principal.user_id:
        return True
    if await session.scalar(sa.select(shared_task(principal, task.task_id, edit=True))):
        return True
    if task.visibility is not TaskVisibility.COLLABORATIVE:
        # The ladder rung and share grant must agree, so other visibility
        # values leave can_edit dormant.
        return False
    can_edit = await session.scalar(
        sa.select(TaskShare.can_edit).where(
            TaskShare.task_id == task.task_id,
            TaskShare.user_id == principal.user_id,
        )
    )
    return bool(can_edit)


async def _locked_task(session: AsyncSession, task: Task) -> Task:
    locked = await session.scalar(
        sa.select(Task)
        .where(Task.task_id == task.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise RuntimeError(f"task {task.task_id} disappeared during visibility update")
    return locked


def assert_user_settable(value: TaskVisibility) -> None:
    """Refuse visibility values that record outcomes instead of preferences."""
    if value in NOT_USER_SETTABLE:
        legal = sorted(v.value for v in TaskVisibility if v not in NOT_USER_SETTABLE)
        raise VisibilityForbidden(
            f"{value.value!r} is not a value a user may set: it records an "
            f"outcome (curation, an accepted review, or an RFQ submission) "
            f"rather than a preference. Settable values are {legal}."
        )


async def set_visibility(
    session: AsyncSession,
    task: Task,
    principal: Principal,
    visibility: TaskVisibility,
) -> Task:
    """Move a task along the visibility ladder as its author or an admin."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may change its visibility"
        )
    assert_user_settable(visibility)
    transition = {task.visibility, visibility}
    if TaskVisibility.PUBLIC_FORK in transition:
        if task.contributor_id != principal.user_id or task.forked_from_digest is None:
            raise VisibilityForbidden(
                "Only the fork owner can publish or unpublish it."
            )
        if not transition <= {TaskVisibility.PRIVATE, TaskVisibility.PUBLIC_FORK}:
            raise VisibilityForbidden(
                "Return the fork to private before changing its audience."
            )
    if visibility is not TaskVisibility.PRIVATE:
        await _require_security_approval(session, task.task_id)
    if visibility is TaskVisibility.PUBLIC_FORK:
        assert task.forked_from_digest is not None
        if not await fork_lineage_publishable(
            session,
            publisher_id=principal.user_id,
            task_digest=task.digest,
        ):
            raise VisibilityForbidden(
                "Cannot publish a fork whose nonpublic ancestor is owned by "
                "another contributor."
            )
    changed = task.visibility != visibility
    if changed:
        from ge_api.services.canonical_task_counts import lock_task_writes

        # Lock the member rows and keys the tasks UPDATE trigger touches, in order.
        await lock_task_writes(session, tasks=[task.task_id])
        # Queue family projection so score-family locks precede publication locks.
        session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
        task.visibility = visibility
    await session.flush()
    return task


async def grant_share(
    session: AsyncSession,
    task: Task,
    principal: Principal,
    user_id: str,
    *,
    can_edit: bool = False,
) -> TaskShare:
    """Idempotently share one task version with one user."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may share it"
        )
    await _require_security_approval(session, task.task_id)
    if user_id == task.contributor_id:
        raise VisibilityForbidden(
            "the author already has full access; sharing with them is a no-op "
            "that would make the grant list misleading"
        )

    from ge_api.services.canonical_task_counts import lock_task_writes

    # Its trigger rewrites the task's keys, so member rows lock first (`lock_order`).
    await lock_task_writes(
        session, keys=[task.task_id], families=[(task.org, task.name)]
    )
    share = await session.get(TaskShare, (task.task_id, user_id))
    created = share is None
    if share is None:
        share = TaskShare(
            task_id=task.task_id,
            user_id=user_id,
            can_edit=can_edit,
            granted_by=principal.user_id,
        )
        session.add(share)
    else:
        share.can_edit = can_edit
        share.granted_by = principal.user_id
    if created:
        session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await session.flush()
    return share


async def revoke_share(
    session: AsyncSession, task: Task, principal: Principal, user_id: str
) -> bool:
    """Withdraw a share. Returns False when there was nothing to withdraw."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may revoke a share of it"
        )
    from ge_api.services.canonical_task_counts import lock_task_writes

    # Its trigger rewrites the task's keys, so member rows lock first (`lock_order`).
    await lock_task_writes(
        session, keys=[task.task_id], families=[(task.org, task.name)]
    )
    result = await session.execute(
        sa.delete(TaskShare).where(
            TaskShare.task_id == task.task_id, TaskShare.user_id == user_id
        )
    )
    revoked = bool(cast(CursorResult[Any], result).rowcount)
    if revoked:
        from ge_api.services.canonical_task_counts import invalidate_viewer_overrides

        session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
        await invalidate_viewer_overrides(
            session, user_id, families=[(task.org, task.name)]
        )
    await session.flush()
    return revoked


async def fork_lineage_publishable(
    session: AsyncSession,
    *,
    publisher_id: str,
    task_digest: str,
    extra_origins: tuple[str, ...] = (),
) -> bool:
    """Check the parent, stored updates and proposed sources up to readable ancestors.
    Reject foreign private sources, gaps and cycles."""
    lineage = sa.text(
        """
        WITH RECURSIVE chain_sources AS NOT MATERIALIZED (
            SELECT c.digest, c.contributor_id, c.forked_from_digest AS parent_digest,
            ARRAY(
                SELECT f.origin_digest
                FROM fork_catchups f
                WHERE f.org = c.org AND f.name = c.name
                  AND f.forked_from_digest = c.forked_from_digest
                  AND f.from_version <= c.version
                ORDER BY f.from_version
            ) || CASE WHEN c.digest = :start_digest
                      THEN CAST(:extra_origins AS text[])
                      ELSE ARRAY[]::text[] END AS catchup_digests,
            (
                c.generated_origin IS DISTINCT FROM :unapproved
                AND (
                    c.visibility::text = :benchmark
                    OR (c.visibility::text = :listed AND c.state::text = :accepted)
                    OR c.visibility::text = :public_fork
                    OR EXISTS (
                        SELECT 1
                        FROM task_run_returns x
                        JOIN tasks rp ON rp.task_id = x.parent_task_id
                        WHERE x.fork_task_id = c.task_id
                          AND rp.visibility::text = :benchmark
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM custom_benchmark_tasks m
                        JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
                        WHERE m.task_id = c.task_id
                          AND b.visibility = 'public'
                          AND b.archived_at IS NULL
                          AND b.deletion_started_at IS NULL
                    )
                )
            ) AS signed_in_readable
            FROM tasks c
        ), chain AS (
            SELECT * FROM chain_sources WHERE digest = :start_digest
            UNION
            SELECT p.*
            FROM chain c
            CROSS JOIN LATERAL unnest(
                array_prepend(c.parent_digest, c.catchup_digests)
            ) AS source(digest)
            JOIN chain_sources p ON p.digest = source.digest
            WHERE c.contributor_id = :publisher_id
              AND (c.digest = :start_digest OR NOT c.signed_in_readable)
        )
        SELECT * FROM chain
        """
    )
    rows = (
        await session.execute(
            lineage,
            {
                "start_digest": task_digest,
                "extra_origins": list(extra_origins),
                "publisher_id": publisher_id,
                "unapproved": GENERATED_ORIGIN_UNAPPROVED,
                "benchmark": TaskVisibility.BENCHMARK.value,
                "listed": TaskVisibility.LISTED.value,
                "accepted": ReviewState.ACCEPTED.value,
                "public_fork": TaskVisibility.PUBLIC_FORK.value,
            },
        )
    ).all()
    parents: dict[str, list[str]] = {}
    for row in rows:
        parents[row.digest] = []
        if row.digest != task_digest and row.signed_in_readable:
            continue
        if row.contributor_id != publisher_id:
            return False
        if row.parent_digest is not None:
            parents[row.digest] = [row.parent_digest, *row.catchup_digests]
    if not parents.get(task_digest) or any(
        digest not in parents for sources in parents.values() for digest in sources
    ):
        return False
    # Two update paths may meet at one source without forming a cycle.
    try:
        TopologicalSorter(parents).prepare()
    except CycleError:
        return False
    return True


async def _require_security_approval(session: AsyncSession, task_id: UUID) -> None:
    """Require the separate security decision before exposing a generated version."""
    # test_skill2env_portfolio covers public/share refusal and private run visibility.
    if await session.scalar(sa.select(unapproved_origin(task_id))):
        raise VisibilityForbidden(
            "Skill2Env sharing requires a security approval; request sharing first"
        )
