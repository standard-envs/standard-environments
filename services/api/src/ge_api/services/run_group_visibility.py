"""Shared trial access and projection rules for stored run-group values."""

from __future__ import annotations

import functools
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.plan_mode import plan_as
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Trial,
)
from ge_api.schemas import RunGroupRead, RunGroupTargetRead
from ge_api.services.benchmark_access import (
    _shared_job_ids,
    group_runs,
    organization_group,
    shared_group,
    shared_job,
)
from ge_api.services.run_visibility import _job_visible_with, job_visible_to
from ge_api.services.task_access import AudiencePrincipal, QueryViewer
from ge_api.services.trial_policy import authoritative_trial, complete_grade
from ge_api.services.visibility import (
    _trial_readable_with,
    _unpurged,
    job_evidence_allowed,
    trial_evidence_allowed,
    trial_visible_to,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


@dataclass(frozen=True)
class BoundViewer:
    """A viewer known only by kind: the account id is the `viewer_id` parameter, so a
    statement built for it names nobody and each call binds its own reader."""

    is_admin: bool

    share: bool = False
    member: bool = False

    @property
    def granted_benchmark_id(self) -> sa.BindParameter[UUID] | None:
        """Bind the read share without retaining a benchmark in the statement."""
        return (
            sa.bindparam("granted_benchmark_id", type_=sa.Uuid) if self.share else None
        )

    @property
    def member_organization_id(self) -> sa.BindParameter[UUID] | None:
        """Bind the member scope without retaining an organization."""
        return (
            sa.bindparam("member_organization_id", type_=sa.Uuid)
            if self.member
            else None
        )

    @property
    def user_id(self) -> sa.BindParameter[str]:
        """The parameter each call binds the reader's account id to."""
        return sa.bindparam("viewer_id", type_=sa.Text)

    @property
    def role(self) -> Role:
        """A role of this kind; no read rule tells two roles of one kind apart."""
        # A read rule that starts to treat LAB or DEV apart from a contributor fails
        # `test_a_kept_statement_is_the_one_built_for_each_role` or the sharing twin.
        return Role.ADMIN if self.is_admin else Role.CONTRIBUTOR


def bind_viewer(principal: Principal) -> tuple[BoundViewer, dict[str, Any]]:
    """Separate reusable visibility predicates from this call's identity and scope."""
    values: dict[str, Any] = {"viewer_id": principal.user_id}
    if isinstance(principal, AudiencePrincipal):
        if principal.granted_benchmark_id is not None:
            values["granted_benchmark_id"] = principal.granted_benchmark_id
        if principal.member_organization_id is not None:
            values["member_organization_id"] = principal.member_organization_id
    return BoundViewer(
        is_admin=principal.is_admin,
        share="granted_benchmark_id" in values,
        member="member_organization_id" in values,
    ), values


def bound_ids(name: str) -> sa.BindParameter[Any]:
    """The id array *name* a reused statement takes on each call."""
    return sa.bindparam(name, type_=sa.ARRAY(sa.Uuid))


def bound_rows(name: str) -> sa.Select[Any]:
    """The same ids as rows, for a rule that starts from the jobs a statement tests."""
    return sa.select(sa.func.unnest(bound_ids(name)))


@functools.cache
def viewer_statement(
    build: Callable[..., sa.Select[Any] | sa.CompoundSelect[Any]],
    viewer: BoundViewer | None,
    *shape: bool,
) -> sa.Select[Any] | sa.CompoundSelect[Any]:
    """*build*'s statement for one kind of viewer and *shape*, built once: rebuilding it
    on every read left garbage whose collection stops every request (STA-868)."""
    # Query text with parameters, so Code rule 13 does not bar it: *shape* takes flags
    # alone, and no reader, id or row is held.
    return build(viewer, *shape)


async def viewer_rows(
    session: AsyncSession,
    principal: Principal,
    build: Callable[..., sa.Select[Any] | sa.CompoundSelect[Any]],
    *shape: bool,
    **values: Any,
) -> Sequence[sa.Row[Any]]:
    """*build*'s rows for this reader, on the reusable plan: `auto` plans a connection's
    first five runs anew, each compiled longer than it reads (the cutover runbook)."""
    viewer, bindings = bind_viewer(principal)
    statement = viewer_statement(build, viewer, *shape)
    async with plan_as(session, "force_generic_plan"):
        result = await session.execute(statement, {**bindings, **values})
        return result.all()


#: Group ids given as values, or as the array parameter a reused statement binds.
GroupIds = Sequence[UUID] | sa.BindParameter[list[UUID]]


def _id_array(ids: GroupIds) -> sa.BindParameter[list[UUID]]:
    """*ids* as one array bind, a parameter kept as it is."""
    return ids if isinstance(ids, sa.BindParameter) else uuid_array(ids)


def group_list_filters(
    principal: Principal,
    dataset_id: UUID | None,
    custom_benchmark_id: UUID | None,
) -> list[sa.ColumnElement[bool]]:
    """The groups of one source *principal* may list, the rule every group list uses."""
    source = (
        RunGroup.dataset_id == dataset_id
        if dataset_id is not None
        else RunGroup.custom_benchmark_id == custom_benchmark_id
    )
    return [source, *group_list_visibility(principal)]


def group_list_visibility(principal: Principal) -> list[sa.ColumnElement[bool]]:
    """Which groups of any source *principal* may list; `group_list_filters` adds the
    source, and a read over many sources applies this once."""
    filters = [
        sa.or_(
            RunGroup.owner_only.is_(False), RunGroup.submitted_by == principal.user_id
        )
    ]
    if not principal.is_admin:
        filters.append(
            sa.or_(
                RunGroup.submitted_by == principal.user_id,
                shared_group(principal),
                organization_group(principal),
            )
        )
    return filters


def _group_list_audience(group: RunGroup) -> tuple[Principal | None, UUID | None]:
    """Return the identity-free operator or benchmark-share audience for one group."""
    if group.dataset_id is not None:
        return Principal(user_id="", role=Role.ADMIN), None
    # Review finding (published benchmark judged by the anonymous policy) shown invalid:
    # `shared_group` with a benchmark context still admits a published benchmark through
    # `public_benchmark()`, so this audience passes the same `shared_job` grant a
    # signed-in reader's check does for a private member task's trials.
    return None, group.custom_benchmark_id


def _has_purge(group_id: Any) -> sa.Exists:
    """Whether the group has a purged execution, launch job or replacement grade."""
    ids = (
        [group_id]
        if isinstance(group_id, UUID)
        else sa.select(group_id).correlate(RunGroup)
    )
    runs = group_runs(ids)
    return (
        sa.select(1)
        .join_from(runs, JobSubmission, JobSubmission.job_id == runs.c.job_id)
        .where(JobSubmission.purged_at.is_not(None))
        .exists()
    )


def _counted_regrade(job: Any, trial: Any) -> sa.ColumnElement[bool]:
    """The authoritative grade of a successful, unpurged replacement job."""
    return sa.and_(
        job.replaces_grade,
        job.status == RunStatus.SUCCEEDED,
        job.purged_at.is_(None),
        complete_grade(trial),
        authoritative_trial(trial),
    )


def surviving_regrades(group_ids: Sequence[UUID] | None = None) -> sa.Select[Any]:
    """Grade jobs that still count for a current slot after its source was purged."""
    slot = RunGroupAttemptSlot
    current = RunGroupAttemptCurrentExecution
    grade = sa.orm.aliased(Trial)
    replacement = sa.orm.aliased(JobSubmission)
    query = (
        sa.select(slot.group_id, slot.task_id, replacement.job_id)
        .select_from(slot)
        .join(current, current.slot_id == slot.slot_id)
        .join(JobSubmission, JobSubmission.job_id == current.job_id)
        .join(Trial, Trial.job_id == current.job_id)
        .join(replacement, replacement.retry_of_trial_id == Trial.trial_id)
        .join(grade, grade.job_id == replacement.job_id)
        .where(
            JobSubmission.purged_at.is_not(None), _counted_regrade(replacement, grade)
        )
    )
    if group_ids is not None:
        return query.where(slot.group_id == sa.any_(_id_array(group_ids)))
    return query.where(slot.group_id == RunGroupAttemptExecution.group_id).correlate(
        RunGroupAttemptExecution
    )


def _all_purged(
    *, group: Any = RunGroup, group_ids: GroupIds | None = None
) -> sa.Select[tuple[UUID]]:
    """Groups with executions but no surviving job or replacement grade."""
    execution = RunGroupAttemptExecution
    query = (
        sa.select(execution.group_id)
        .join(JobSubmission, JobSubmission.job_id == execution.job_id)
        .group_by(execution.group_id)
        .having(
            sa.func.bool_and(JobSubmission.purged_at.is_not(None)),
            ~surviving_regrades().exists(),
        )
    )
    if group_ids is not None:
        return query.where(execution.group_id == sa.any_(_id_array(group_ids)))
    return query.where(execution.group_id == group.group_id).correlate(group)


def _contributing_trials(
    *,
    group: Any = RunGroup,
    group_ids: GroupIds | None = None,
    candidate_ids: sa.Select[tuple[UUID]] | None = None,
    include_purged: bool = True,
) -> sa.CompoundSelect[Any]:
    """A group's source and authoritative replacement trials; a replaced source stays,
    since its job still supplies cost and retained usage."""
    source_query = (
        sa.select(
            RunGroupAttemptExecution.group_id.label("group_id"),
            Trial.trial_id.label("trial_id"),
        )
        .join(Trial, Trial.job_id == RunGroupAttemptExecution.job_id)
        .distinct()
    )
    correlated = group_ids is None and candidate_ids is None
    if group_ids is not None:
        source_query = source_query.where(
            RunGroupAttemptExecution.group_id == sa.any_(_id_array(group_ids))
        )
    elif candidate_ids is not None:
        source_query = source_query.where(
            RunGroupAttemptExecution.group_id.in_(candidate_ids)
        )
    else:
        source_query = source_query.where(
            RunGroupAttemptExecution.group_id == group.group_id
        ).correlate(group)
    # A purged trial can still link the group to a surviving external grade.
    sources = source_query.subquery()
    kept = sources if include_purged else source_query.where(_unpurged()).subquery()
    source_trials = sa.select(kept.c.group_id, kept.c.trial_id)
    replacement = sa.orm.aliased(JobSubmission)
    replacement_trial = sa.orm.aliased(Trial)
    regrades = (
        sa.select(sources.c.group_id, replacement_trial.trial_id.label("trial_id"))
        .join(replacement, replacement.retry_of_trial_id == sources.c.trial_id)
        .join(replacement_trial, replacement_trial.job_id == replacement.job_id)
        .where(_counted_regrade(replacement, replacement_trial))
    )
    if correlated:
        regrades = regrades.correlate(group)
    return sa.union(source_trials, regrades)


def _trialless_jobs_select(
    *,
    group: Any = RunGroup,
    group_ids: GroupIds | None = None,
    candidate_ids: sa.Select[tuple[UUID]] | None = None,
    include_purged: bool = False,
) -> sa.Select[tuple[UUID, UUID]]:
    """Select each execution whose job has no Trial row yet."""
    # Review finding (private task, trial-less group listed) shown invalid in part:
    # these jobs now get `_job_visible`, but `_in_shared_run` admits any job in a shared
    # run whatever its task, the rule that keeps that run's trials readable, so a shared
    # run stays readable after a task change.
    query = sa.select(
        RunGroupAttemptExecution.group_id.label("group_id"),
        RunGroupAttemptExecution.job_id.label("job_id"),
    ).where(~sa.exists().where(Trial.job_id == RunGroupAttemptExecution.job_id))
    if not include_purged:
        query = query.join(
            JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id
        ).where(JobSubmission.purged_at.is_(None))
    if group_ids is not None:
        query = query.where(
            RunGroupAttemptExecution.group_id == sa.any_(_id_array(group_ids))
        )
    elif candidate_ids is not None:
        query = query.where(RunGroupAttemptExecution.group_id.in_(candidate_ids))
    else:
        query = query.where(
            RunGroupAttemptExecution.group_id == group.group_id
        ).correlate(group)
    return query


def _trialless_jobs(
    *,
    group: Any = RunGroup,
    group_ids: GroupIds | None = None,
    candidate_ids: sa.Select[tuple[UUID]] | None = None,
    include_purged: bool = False,
) -> sa.Subquery:
    """Subquery of executions whose job has no Trial row yet."""
    return _trialless_jobs_select(
        group=group,
        group_ids=group_ids,
        candidate_ids=candidate_ids,
        include_purged=include_purged,
    ).subquery()


def _job_visible(
    principal: QueryViewer | None, *, benchmark_id: UUID | None = None
) -> sa.ColumnElement[bool]:
    """`trial_visible_to` for a job with no Trial row: evidence privacy, purge,
    and a public task or shared run."""
    visible = job_visible_to(principal, benchmark_id=benchmark_id)
    if principal is not None and principal.is_admin:
        return visible
    return sa.and_(JobSubmission.purged_at.is_(None), visible)


def _hidden_jobs(
    jobs: sa.Subquery, readable: sa.ColumnElement[bool]
) -> sa.Select[tuple[UUID]]:
    """The groups in *jobs* holding a trial-less job that *readable* does not admit."""
    return (
        sa.select(jobs.c.group_id)
        .join(JobSubmission, JobSubmission.job_id == jobs.c.job_id)
        .where(readable.is_not(True))
    )


def _hidden_jobs_probe(
    jobs: sa.Subquery, job_readable: sa.ColumnElement[bool]
) -> sa.Select[tuple[UUID]]:
    """Correlated per-job readability probe fenced with `OFFSET 0`."""
    unreadable = (
        sa.select(1)
        .select_from(JobSubmission)
        .where(
            JobSubmission.job_id == jobs.c.job_id,
            job_readable.is_not(True),
        )
        .correlate(jobs)
        .offset(0)
    )
    return sa.select(jobs.c.group_id).select_from(jobs).where(unreadable.exists())


def _hidden_trials_probe(
    contributing: sa.Subquery, trial_readable: sa.ColumnElement[bool]
) -> sa.Select[tuple[UUID]]:
    """Correlated per-trial readability probe fenced with `OFFSET 0`."""
    unreadable = (
        sa.select(1)
        .select_from(Trial)
        .where(
            Trial.trial_id == contributing.c.trial_id,
            trial_readable.is_not(True),
        )
        .correlate(contributing)
        .offset(0)
    )
    return (
        sa.select(contributing.c.group_id)
        .select_from(contributing)
        .where(unreadable.exists())
    )


def _hidden_group_arms(
    contributing: sa.Subquery,
    jobs: sa.Subquery,
    trial_readable: sa.ColumnElement[bool],
    job_readable: sa.ColumnElement[bool],
    *,
    probe_each_trial: bool = False,
) -> tuple[sa.Select[tuple[UUID]], sa.Select[tuple[UUID]]]:
    """Trial and trial-less job arms selecting groups that fail the access rule."""
    if probe_each_trial:
        return (
            _hidden_trials_probe(contributing, trial_readable),
            _hidden_jobs_probe(jobs, job_readable),
        )
    hidden_trials = (
        sa.select(contributing.c.group_id)
        .select_from(contributing)
        .join(Trial, Trial.trial_id == contributing.c.trial_id)
        .where(trial_readable.is_not(True))
    )
    return hidden_trials, _hidden_jobs(jobs, job_readable)


async def _hidden_job_group_ids(
    session: AsyncSession, group_ids: Sequence[UUID], principal: Principal
) -> set[UUID]:
    """Groups holding a trial-less job *principal* cannot open, in one query."""
    if not group_ids:
        return set()
    jobs = _trialless_jobs(group_ids=group_ids, include_purged=principal.is_admin)
    hidden = _hidden_jobs(jobs, _job_visible(principal)).distinct()
    if principal.is_admin:
        return set(await session.scalars(hidden))
    return set(
        await session.scalars(sa.union(hidden, _all_purged(group_ids=group_ids)))
    )


async def _contributing_trial_ids(
    session: AsyncSession, group_ids: Sequence[UUID], *, include_purged: bool
) -> dict[UUID, set[UUID]]:
    """The trials behind group outcomes, including authoritative external regrades."""
    if not group_ids:
        return {}
    rows = await session.execute(
        _contributing_trials(group_ids=group_ids, include_purged=include_purged)
    )
    by_group: dict[UUID, set[UUID]] = {group_id: set() for group_id in group_ids}
    for group_id, trial_id in rows:
        by_group.setdefault(group_id, set()).add(trial_id)
    return by_group


async def _hidden_trial_ids(
    session: AsyncSession,
    trial_ids: set[UUID],
    principal: Principal | None,
) -> set[UUID]:
    """Return contributing trials unreadable to *principal* in one query."""
    if not trial_ids:
        return set()
    rows = await session.scalars(
        sa.select(Trial.trial_id).where(
            Trial.trial_id.in_(trial_ids),
            trial_visible_to(principal).is_not(True),
        )
    )
    return set(rows)


async def trial_data_visible_to_group_list(
    session: AsyncSession, group: RunGroup
) -> bool:
    """Whether the complete shared list audience can open all trials."""
    if group.owner_only:
        return True
    audience, benchmark_id = _group_list_audience(group)
    readable = trial_visible_to(audience, benchmark_id=benchmark_id)
    contributing = _contributing_trials(
        group_ids=[group.group_id], include_purged=False
    ).subquery()
    hidden = (
        sa.select(1)
        .select_from(contributing)
        .join(Trial, Trial.trial_id == contributing.c.trial_id)
        .where(readable.is_not(True))
        .exists()
    )
    hidden_job = _hidden_jobs(
        _trialless_jobs(group_ids=[group.group_id]),
        _job_visible(audience, benchmark_id=benchmark_id),
    ).exists()
    gone = _all_purged(group_ids=[group.group_id]).exists()
    return not await session.scalar(sa.select(sa.or_(hidden, hidden_job, gone)))


def _group_inputs_readable(
    principal: QueryViewer,
    group: Any,
    trial_readable: sa.ColumnElement[bool],
    job_readable: sa.ColumnElement[bool],
    *,
    probe_each_trial: bool = False,
) -> sa.ColumnElement[bool]:
    """The group's submitter, or a reader both predicates admit for every trial and
    trial-less job behind the group's stored values."""
    hidden_trials, hidden_jobs = _hidden_group_arms(
        _contributing_trials(group=group, include_purged=principal.is_admin).subquery(),
        _trialless_jobs(group=group, include_purged=principal.is_admin),
        trial_readable,
        job_readable,
        probe_each_trial=probe_each_trial,
    )
    return sa.or_(
        group.submitted_by == principal.user_id,
        sa.and_(
            ~hidden_trials.correlate(group).exists(),
            ~hidden_jobs.correlate(group).exists(),
            sa.true() if principal.is_admin else ~_all_purged(group=group).exists(),
        ),
    )


def group_trial_data_readable_to(
    principal: QueryViewer, group: Any = RunGroup, *, probe_each_trial: bool = False
) -> sa.ColumnElement[bool]:
    """Whether *principal* can open each trial behind this group's stored values;
    *probe_each_trial* reads each by key instead of most of `trials` (STA-1297)."""
    return _group_inputs_readable(
        principal,
        group,
        trial_visible_to(principal),
        _job_visible(principal),
        probe_each_trial=probe_each_trial,
    )


def _group_evidence(
    group_ids: GroupIds, name: str, *, include_purged: bool
) -> tuple[sa.CTE, sa.CTE]:
    """The named groups' contributing trials and trial-less jobs, each read once."""
    return (
        _contributing_trials(group_ids=group_ids, include_purged=include_purged)
        .cte(f"{name}_group_trials")
        .prefix_with("MATERIALIZED"),
        _trialless_jobs_select(group_ids=group_ids, include_purged=include_purged)
        .cte(f"{name}_trialless_jobs")
        .prefix_with("MATERIALIZED"),
    )


def _evidence_jobs(trials: sa.CTE, jobs: sa.CTE) -> list[sa.Select[Any]]:
    """The jobs behind those trials, and the trial-less jobs themselves."""
    return [
        sa.select(Trial.job_id)
        .select_from(trials)
        .join(Trial, Trial.trial_id == trials.c.trial_id)
        .where(Trial.job_id.is_not(None)),
        sa.select(jobs.c.job_id),
    ]


def _evidence_open(
    viewer: QueryViewer,
    trials: sa.CTE,
    jobs: sa.CTE,
    trial_readable: sa.ColumnElement[bool],
    job_readable: sa.ColumnElement[bool],
) -> sa.ColumnElement[bool]:
    """`_group_inputs_readable` for each `RunGroup` row over `_group_evidence`'s sets,
    reading each trial and trial-less job by key."""
    group_trials = (
        sa.select(trials.c.group_id, trials.c.trial_id)
        .where(trials.c.group_id == RunGroup.group_id)
        .correlate(RunGroup)
        .subquery()
    )
    group_jobs = (
        sa.select(jobs.c.group_id, jobs.c.job_id)
        .where(jobs.c.group_id == RunGroup.group_id)
        .correlate(RunGroup)
        .subquery()
    )
    hidden_trials, hidden_jobs = _hidden_group_arms(
        group_trials, group_jobs, trial_readable, job_readable, probe_each_trial=True
    )
    return sa.or_(
        RunGroup.submitted_by == viewer.user_id,
        sa.and_(
            ~hidden_trials.correlate(RunGroup).exists(),
            ~hidden_jobs.correlate(RunGroup).exists(),
        ),
    )


def _open_groups_query(
    viewer: QueryViewer, original_evidence: bool = False
) -> sa.Select[tuple[RunGroup]]:
    """The groups in `group_ids` that are *viewer*'s own, or whose every trial and
    trial-less job they may open, with sharing worked out once for those jobs alone."""
    group_ids = bound_ids("group_ids")
    trials, jobs = _group_evidence(group_ids, "open", include_purged=viewer.is_admin)
    trial_readable = trial_evidence_allowed(viewer)
    job_readable = job_evidence_allowed(viewer)
    if not viewer.is_admin:
        named = sa.union(*_evidence_jobs(trials, jobs)).cte("open_group_jobs")
        candidates = sa.select(named.c.job_id)
        shared = (
            _shared_job_ids(viewer, candidate_job_ids=candidates, only_candidates=True)
            .cte("open_shared_jobs")
            .prefix_with("MATERIALIZED")
        )
        trial_readable = sa.and_(
            _unpurged(),
            _trial_readable_with(
                viewer,
                trial_readable,
                Trial.job_id.in_(sa.select(shared.c.job_id)),
                candidate_job_ids=candidates,
            ),
        )
        job_readable = sa.and_(
            JobSubmission.purged_at.is_(None),
            _job_visible_with(
                viewer,
                job_readable,
                JobSubmission.job_id.in_(sa.select(shared.c.job_id)),
                candidate_job_ids=candidates,
            ),
        )
    return sa.select(RunGroup).where(
        RunGroup.group_id == sa.any_(group_ids),
        _evidence_open(viewer, trials, jobs, trial_readable, job_readable),
        sa.true()
        if viewer.is_admin
        else sa.or_(
            RunGroup.submitted_by == viewer.user_id,
            ~_has_purge(RunGroup.group_id)
            if original_evidence
            else ~_all_purged().exists(),
        ),
    )


async def open_groups(
    session: AsyncSession,
    group_ids: Collection[UUID],
    principal: Principal,
    *,
    original_evidence: bool = False,
) -> list[RunGroup]:
    """History and detail use surviving runs. Stored verdicts can predate a purge
    while a retry is pending, so shared readers need the original evidence."""
    viewer, bindings = bind_viewer(principal)
    found = await session.scalars(
        viewer_statement(_open_groups_query, viewer, original_evidence),
        {**bindings, "group_ids": sorted(set(group_ids))},
    )
    return list(found)


def shared_analysis_job(principal: Principal, job_id: Any) -> sa.ColumnElement[bool]:
    """Start the lineage walk only at jobs named by reports, including other jobs
    in a report that overlaps the requested set."""
    from ge_api.db.tables import AnalysisJob

    return shared_job(
        principal,
        job_id,
        candidate_job_ids=sa.select(AnalysisJob.job_id).correlate(None),
    )


def shared_analysis_grants_query(
    principal: QueryViewer,
    *,
    analysis_ids: sa.BindParameter[list[UUID]],
    group_ids: sa.BindParameter[list[UUID]] | None,
    job_ids: sa.BindParameter[list[UUID]] | None,
) -> sa.CompoundSelect[tuple[str, UUID]] | sa.Select[tuple[str, UUID]]:
    """Build one statement checking open reports, distinct groups and named jobs
    against a single candidate-anchored `_shared_job_ids` CTE."""
    from ge_api.db.tables import Analysis

    contributing: sa.CTE | None = None
    trialless: sa.CTE | None = None
    if group_ids is not None:
        contributing, trialless = _group_evidence(
            group_ids, "analysis", include_purged=True
        )

    shared_jobs: sa.CTE | None = None
    if job_ids is not None or (not principal.is_admin and group_ids is not None):
        candidate_arms: list[sa.Select[Any]] = []
        if job_ids is not None:
            candidate_arms.append(sa.select(sa.func.unnest(job_ids).label("job_id")))
        if (
            not principal.is_admin
            and contributing is not None
            and trialless is not None
        ):
            candidate_arms += _evidence_jobs(contributing, trialless)
        candidates: sa.Select[Any] | sa.CompoundSelect[Any] = (
            candidate_arms[0] if len(candidate_arms) == 1 else sa.union(*candidate_arms)
        )
        shared_jobs = (
            _shared_job_ids(principal, candidate_job_ids=candidates)
            .cte("shared_report_jobs")
            .prefix_with("MATERIALIZED")
        )

    arms: list[sa.Select[tuple[str, UUID]]] = [
        sa.select(
            sa.literal("open").label("kind"),
            Analysis.analysis_id.label("id"),
        ).where(
            Analysis.analysis_id == sa.any_(analysis_ids),
            Analysis.owner_only.is_(False),
        )
    ]
    if group_ids is not None:
        assert contributing is not None and trialless is not None
        if principal.is_admin:
            trial_readable = trial_evidence_allowed(principal)
            job_readable = job_evidence_allowed(principal)
        else:
            assert shared_jobs is not None
            trial_readable = _trial_readable_with(
                principal,
                trial_evidence_allowed(principal),
                Trial.job_id.in_(sa.select(shared_jobs.c.job_id)),
            )
            job_readable = _job_visible_with(
                principal,
                job_evidence_allowed(principal),
                JobSubmission.job_id.in_(sa.select(shared_jobs.c.job_id)),
            )
        # Review finding (a purge should hide a shared report) shown invalid: a purge
        # deletes stored files and decides nobody's access; private inputs hide it.
        arms.append(
            sa.select(
                sa.literal("group").label("kind"),
                RunGroup.group_id.label("id"),
            ).where(
                RunGroup.group_id == sa.any_(group_ids),
                shared_group(principal),
                _evidence_open(
                    principal, contributing, trialless, trial_readable, job_readable
                ),
            )
        )
    if job_ids is not None:
        assert shared_jobs is not None
        arms.append(
            sa.select(
                sa.literal("job").label("kind"),
                shared_jobs.c.job_id.label("id"),
            ).where(shared_jobs.c.job_id == sa.any_(job_ids))
        )
    return arms[0] if len(arms) == 1 else sa.union_all(*arms)


@functools.cache
def _shared_grants_statement(
    *, viewer: BoundViewer, groups: bool, jobs: bool
) -> sa.CompoundSelect[tuple[str, UUID]] | sa.Select[tuple[str, UUID]]:
    """The sharing statement of one shape, built once: rebuilding it on every read left
    about 31,000 objects for the garbage collector, whose passes stop every request."""
    # Query text with parameters, as a module-level SQL constant is: no viewer, id or
    # row is held, so Code rule 13 does not bar it. Any new shape input joins the key.
    return shared_analysis_grants_query(
        viewer,
        analysis_ids=bound_ids("analysis_ids"),
        group_ids=bound_ids("group_ids") if groups else None,
        job_ids=bound_ids("job_ids") if jobs else None,
    )


async def shared_analysis_grants(
    session: AsyncSession,
    principal: Principal,
    *,
    analysis_ids: Sequence[UUID],
    group_ids: Sequence[UUID],
    job_ids: Sequence[UUID],
) -> tuple[set[UUID], set[UUID], set[UUID]]:
    """Return `(open_analysis_ids, shared_group_ids, shared_job_ids)` in one query."""
    if not analysis_ids or (not group_ids and not job_ids):
        return set(), set(), set()
    viewer, bindings = bind_viewer(principal)
    rows = await session.execute(
        _shared_grants_statement(
            viewer=viewer, groups=bool(group_ids), jobs=bool(job_ids)
        ),
        {
            **bindings,
            "analysis_ids": sorted(set(analysis_ids)),
            "group_ids": sorted(set(group_ids)),
            "job_ids": sorted(set(job_ids)),
        },
    )
    open_ids: set[UUID] = set()
    shared_groups: set[UUID] = set()
    shared_jobs: set[UUID] = set()
    for kind, item_id in rows.all():
        if kind == "open":
            open_ids.add(item_id)
        elif kind == "group":
            shared_groups.add(item_id)
        elif kind == "job":
            shared_jobs.add(item_id)
    return open_ids, shared_groups, shared_jobs


def targets_without_trial_lineups(read: RunGroupRead) -> list[RunGroupTargetRead]:
    """Keep target metadata and frozen lineups, withholding rosters read from trials."""
    return [
        target.model_copy(update={"lineup_digest": None, "seat_summary": []})
        if index in read._trial_lineup_targets
        else target
        for index, target in enumerate(read.targets)
    ]


def withhold_trial_derived_data(read: RunGroupRead) -> RunGroupRead:
    """Remove every trial-derived value, including execution state
    and group progress.
    """
    counts = {
        name: None
        for name in (
            "complete_count",
            "scored_count",
            "void_count",
            "unscored_count",
            "failed_count",
            "no_answer_count",
            "refusal_count",
        )
    }
    progress_counts = {
        name: None
        for name in (
            "queued_count",
            "running_count",
            "placing_count",
            "acquiring_capacity_count",
            "booting_count",
            "grading_count",
            "agent_placing_count",
            "agent_acquiring_capacity_count",
            "agent_booting_count",
            "agent_running_count",
            "grader_placing_count",
            "grader_acquiring_capacity_count",
            "grader_booting_count",
            "grader_running_count",
            "terminal_count",
            "succeeded_count",
            "failed_count",
            "cancelled_count",
        )
    }
    return read.model_copy(
        update={
            "trial_data_visible": False,
            "targets": targets_without_trial_lineups(read),
            "root_error": None,
            "root_error_trial_id": None,
            "root_error_task_id": None,
            # Review finding (withheld children keep task and job ids) shown invalid:
            # they name what the group ran, not scores (Analyze groups by task id,
            # `campaigns.py` reads `job_id`, `get_job` checks access, `_readable_job`);
            # `current_job_task_id` goes: it may name a version the reader cannot view.
            "children": [
                child.model_copy(
                    update={
                        "current_job_task_id": None,
                        "status": None,
                        "stage": None,
                        "phase": None,
                        "error": None,
                        "failure_stage": None,
                        "failure_reason": None,
                        "failure_trial_id": None,
                        "outcomes": None,
                        "void_trials": [],
                    }
                )
                for child in read.children
            ],
            "attempts": read.attempts.model_copy(update=counts),
            "progress": read.progress.model_copy(update=progress_counts),
            "elapsed_seconds": None,
            "leaderboard_unrecorded": [],
            "retained_metrics": None,
            "cost_usd": None,
            "harbor_aggregates": [],
            "stockout": None,
            "quota_paced": None,
        }
    )


def _audience_buckets(
    groups: Sequence[RunGroup],
) -> list[tuple[Principal | None, UUID | None, list[UUID]]]:
    """Partition *groups* by distinct shared audience `(principal, benchmark_id)`."""
    buckets: dict[
        tuple[tuple[str, Role] | None, UUID | None],
        tuple[Principal | None, UUID | None, list[UUID]],
    ] = {}
    for group in groups:
        audience, benchmark_id = _group_list_audience(group)
        key = (
            None if audience is None else (audience.user_id, audience.role),
            benchmark_id,
        )
        entry = buckets.get(key)
        if entry is None:
            buckets[key] = (audience, benchmark_id, [group.group_id])
        else:
            entry[2].append(group.group_id)
    return list(buckets.values())


async def _hidden_shared_group_ids(
    session: AsyncSession, groups: tuple[RunGroup, ...]
) -> set[UUID]:
    """Find groups whose shared audience cannot read every authoritative trial."""
    checked = tuple(group for group in groups if not group.owner_only)
    if not checked:
        return set()
    all_ids = tuple(group.group_id for group in checked)
    contributing = _contributing_trials(
        group_ids=all_ids, include_purged=False
    ).subquery()
    jobs = _trialless_jobs(group_ids=all_ids)
    buckets = _audience_buckets(checked)
    trial_terms = [
        sa.and_(
            contributing.c.group_id == sa.any_(uuid_array(bucket_ids)),
            trial_visible_to(audience, benchmark_id=benchmark_id),
        )
        for audience, benchmark_id, bucket_ids in buckets
    ]
    job_terms = [
        sa.and_(
            jobs.c.group_id == sa.any_(uuid_array(bucket_ids)),
            _job_visible(audience, benchmark_id=benchmark_id),
        )
        for audience, benchmark_id, bucket_ids in buckets
    ]
    trial_access = sa.or_(*trial_terms) if trial_terms else sa.false()
    job_access = sa.or_(*job_terms) if job_terms else sa.false()
    hidden_trials, hidden_jobs = _hidden_group_arms(
        contributing, jobs, trial_access, job_access
    )
    hidden = await session.scalars(
        sa.union(hidden_trials, hidden_jobs, _all_purged(group_ids=all_ids))
    )
    return set(hidden)
