"""Shared trial access and projection rules for stored run-group values."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobSubmission, RunGroup, RunGroupAttemptExecution, Trial
from ge_api.schemas import RunGroupRead
from ge_api.services.benchmark_access import shared_group, shared_job
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.trial_policy import authoritative_trial, complete_grade
from ge_api.services.visibility import (
    job_evidence_allowed,
    trial_evidence_allowed,
    trial_readable_to,
    trial_visible_to,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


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
            sa.or_(RunGroup.submitted_by == principal.user_id, shared_group(principal))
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


def _contributing_trials(
    *,
    group: Any = RunGroup,
    group_ids: Sequence[UUID] | None = None,
    candidate_ids: sa.Select[tuple[UUID]] | None = None,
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
            RunGroupAttemptExecution.group_id == sa.any_(uuid_array(group_ids))
        )
    elif candidate_ids is not None:
        source_query = source_query.where(
            RunGroupAttemptExecution.group_id.in_(candidate_ids)
        )
    else:
        source_query = source_query.where(
            RunGroupAttemptExecution.group_id == group.group_id
        ).correlate(group)
    sources = source_query.subquery()
    source_trials = sa.select(sources.c.group_id, sources.c.trial_id)
    replacement = sa.orm.aliased(JobSubmission)
    replacement_trial = sa.orm.aliased(Trial)
    regrades = (
        sa.select(sources.c.group_id, replacement_trial.trial_id.label("trial_id"))
        .join(
            replacement,
            sa.and_(
                replacement.retry_of_trial_id == sources.c.trial_id,
                replacement.replaces_grade,
            ),
        )
        .join(replacement_trial, replacement_trial.job_id == replacement.job_id)
        .where(
            replacement.status == RunStatus.SUCCEEDED,
            replacement.purged_at.is_(None),
            complete_grade(replacement_trial),
            authoritative_trial(replacement_trial),
        )
    )
    if correlated:
        regrades = regrades.correlate(group)
    return sa.union(source_trials, regrades)


def _trialless_jobs(
    *,
    group: Any = RunGroup,
    group_ids: Sequence[UUID] | None = None,
    candidate_ids: sa.Select[tuple[UUID]] | None = None,
) -> sa.Subquery:
    """Each execution whose job has no Trial row yet, which `_contributing_trials`
    does not return; its child still shows the job's task, status and progress."""
    # Review finding (private task, trial-less group listed) shown invalid in part:
    # these jobs now get `_job_visible`, but `_in_shared_run` admits any job in a shared
    # run whatever its task, the rule that keeps that run's trials readable, so a shared
    # run stays readable after a task change.
    query = sa.select(
        RunGroupAttemptExecution.group_id.label("group_id"),
        RunGroupAttemptExecution.job_id.label("job_id"),
    ).where(~sa.exists().where(Trial.job_id == RunGroupAttemptExecution.job_id))
    if group_ids is not None:
        query = query.where(
            RunGroupAttemptExecution.group_id == sa.any_(uuid_array(group_ids))
        )
    elif candidate_ids is not None:
        query = query.where(RunGroupAttemptExecution.group_id.in_(candidate_ids))
    else:
        query = query.where(
            RunGroupAttemptExecution.group_id == group.group_id
        ).correlate(group)
    return query.subquery()


def _job_visible(
    principal: Principal | None, *, benchmark_id: UUID | None = None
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


def _hidden_group_arms(
    contributing: sa.Subquery,
    jobs: sa.Subquery,
    trial_readable: sa.ColumnElement[bool],
    job_readable: sa.ColumnElement[bool],
) -> tuple[sa.Select[tuple[UUID]], sa.Select[tuple[UUID]]]:
    """Trial and trial-less job arms selecting groups that fail the access rule."""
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
    jobs = _trialless_jobs(group_ids=group_ids)
    if (
        await session.scalar(sa.select(sa.literal(1)).select_from(jobs).limit(1))
        is None
    ):
        return set()
    return set(
        await session.scalars(_hidden_jobs(jobs, _job_visible(principal)).distinct())
    )


async def _contributing_trial_ids(
    session: AsyncSession, group_ids: Sequence[UUID]
) -> dict[UUID, set[UUID]]:
    """The trials behind group outcomes, including authoritative external regrades."""
    if not group_ids:
        return {}
    rows = await session.execute(_contributing_trials(group_ids=group_ids))
    by_group: dict[UUID, set[UUID]] = {group_id: set() for group_id in group_ids}
    for group_id, trial_id in rows:
        by_group.setdefault(group_id, set()).add(trial_id)
    return by_group


async def _hidden_trial_ids(
    session: AsyncSession,
    trial_ids: set[UUID],
    principal: Principal,
) -> set[UUID]:
    """Return contributing trials unreadable to *principal* in one query."""
    if not trial_ids:
        return set()
    rows = await session.scalars(
        sa.select(Trial.trial_id).where(
            _matches_trial_ids(trial_ids),
            trial_visible_to(principal).is_not(True),
        )
    )
    return set(rows)


def _matches_trial_ids(trial_ids: set[UUID]) -> sa.ColumnElement[bool]:
    """Bind all trial ids as one parameter even on a large group page."""
    ids = sa.bindparam("trial_ids", list(trial_ids), type_=sa.ARRAY(sa.Uuid))
    return Trial.trial_id == sa.any_(ids)


async def _inputs_admit_reader(
    session: AsyncSession,
    group: RunGroup,
    trial_readable: sa.ColumnElement[bool],
    job_readable: sa.ColumnElement[bool],
    *,
    trial_ids: set[UUID] | None = None,
) -> bool:
    """Whether every contributing trial (or *trial_ids*) and trial-less job satisfies
    both predicates."""
    if trial_ids is not None:
        hidden = sa.exists().where(
            _matches_trial_ids(trial_ids), trial_readable.is_not(True)
        )
    else:
        contributing = _contributing_trials(group_ids=[group.group_id]).subquery()
        hidden = (
            sa.select(1)
            .select_from(contributing)
            .join(Trial, Trial.trial_id == contributing.c.trial_id)
            .where(trial_readable.is_not(True))
            .exists()
        )
    hidden_job = _hidden_jobs(
        _trialless_jobs(group_ids=[group.group_id]),
        job_readable,
    ).exists()
    return not bool(await session.scalar(sa.select(sa.or_(hidden, hidden_job))))


async def trial_data_visible_to_group_list(
    session: AsyncSession,
    group: RunGroup,
    *,
    principal: Principal | None = None,
    trial_ids: set[UUID] | None = None,
) -> bool:
    """Whether the viewer or the complete shared list audience can open all trials."""
    if principal is None and group.owner_only:
        return True
    audience, benchmark_id = (
        (principal, None) if principal is not None else _group_list_audience(group)
    )
    return await _inputs_admit_reader(
        session,
        group,
        trial_visible_to(audience, benchmark_id=benchmark_id),
        _job_visible(audience, benchmark_id=benchmark_id),
        trial_ids=trial_ids,
    )


async def submitter_evidence_readable_for_retry(
    session: AsyncSession,
    group: RunGroup,
    principal: Principal,
) -> bool:
    """Controller evidence check for a group's submitter without purge withholding;
    non-submitters stay on `trial_data_visible_to_group_list`."""
    if group.submitted_by != principal.user_id:
        return await trial_data_visible_to_group_list(
            session, group, principal=principal
        )
    return await _inputs_admit_reader(
        session,
        group,
        trial_readable_to(principal),
        job_visible_to(principal),
    )


def _group_inputs_readable(
    group: Any,
    trial_readable: sa.ColumnElement[bool],
    job_readable: sa.ColumnElement[bool],
) -> sa.ColumnElement[bool]:
    """Whether both predicates admit every trial and trial-less job behind the group."""
    hidden_trials, hidden_jobs = _hidden_group_arms(
        _contributing_trials(group=group).subquery(),
        _trialless_jobs(group=group),
        trial_readable,
        job_readable,
    )
    return sa.and_(
        ~hidden_trials.correlate(group).exists(),
        ~hidden_jobs.correlate(group).exists(),
    )


def group_trial_data_readable_to(
    principal: Principal, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Whether *principal* can open each trial behind this group's stored values."""
    return _group_inputs_readable(
        group, trial_visible_to(principal), _job_visible(principal)
    )


def group_list_trial_data_query(
    principal: Principal, sources: set[UUID]
) -> sa.Select[tuple[UUID, UUID, bool, bool]]:
    """List *sources*' run groups with set-based trial readability in one statement."""
    candidates = (
        sa.select(
            RunGroup.group_id.label("group_id"),
            sa.func.coalesce(RunGroup.dataset_id, RunGroup.custom_benchmark_id).label(
                "source"
            ),
            (RunGroup.submitted_by == principal.user_id).label("mine"),
        )
        .where(
            sa.or_(
                RunGroup.dataset_id.in_(sources),
                RunGroup.custom_benchmark_id.in_(sources),
            ),
            *group_list_visibility(principal),
        )
        .cte("group_list_candidates")
    )
    all_candidates = sa.select(candidates.c.group_id)
    hidden_trials, hidden_jobs = _hidden_group_arms(
        _contributing_trials(candidate_ids=all_candidates).subquery(),
        _trialless_jobs(candidate_ids=all_candidates),
        trial_visible_to(principal),
        _job_visible(principal),
    )
    hidden_groups = sa.union(hidden_trials, hidden_jobs).cte("hidden_groups")
    return (
        sa.select(
            candidates.c.group_id,
            candidates.c.source,
            candidates.c.mine,
            hidden_groups.c.group_id.is_(None).label("trial_data_readable"),
        )
        .select_from(candidates)
        .outerjoin(hidden_groups, hidden_groups.c.group_id == candidates.c.group_id)
    )


def group_trial_evidence_readable_to(
    principal: Principal, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Report read check: unlike `group_trial_data_readable_to` for live trial data,
    a group's submitter keeps reading reports on their group (purges hide none)."""
    return sa.or_(
        group.submitted_by == principal.user_id,
        _group_inputs_readable(
            group, trial_readable_to(principal), job_visible_to(principal)
        ),
    )


def _unrecorded_jobs(group: Any = RunGroup) -> sa.Subquery:
    """Each execution of *group* whose job has no trial the `Analysis` row recorded:
    trial-less when the report was written, though it may hold trials since."""
    from ge_api.db.tables import Analysis, AnalysisInputTrial

    recorded = (
        sa.select(1)
        .select_from(AnalysisInputTrial)
        .join(Trial, Trial.trial_id == AnalysisInputTrial.trial_id)
        .where(
            AnalysisInputTrial.analysis_id == Analysis.analysis_id,
            Trial.job_id == RunGroupAttemptExecution.job_id,
        )
        .correlate_except(AnalysisInputTrial, Trial)
        .exists()
    )
    return (
        sa.select(
            RunGroupAttemptExecution.group_id.label("group_id"),
            RunGroupAttemptExecution.job_id.label("job_id"),
        )
        .where(RunGroupAttemptExecution.group_id == group.group_id, ~recorded)
        .correlate(group, Analysis)
        .subquery()
    )


# Review finding (this check ignores `Trial.owner_only`) shown invalid: the report read
# no trial of these jobs, so a private trial a job gains later is not in the report and
# does not hide it. Recorded trials get `trial_readable_to` (2026-11-28: none recorded
# yet, and every owner-only trial in a group belongs to the group's submitter).
def group_unrecorded_jobs_readable_to(
    principal: Principal, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """`group_trial_evidence_readable_to` for each of the group's jobs that the
    `Analysis` row recorded no trial of, which its recorded trials cannot answer for."""
    from ge_api.db.tables import Analysis

    hidden_jobs = _hidden_jobs(_unrecorded_jobs(group), job_visible_to(principal))
    return sa.or_(
        group.submitted_by == principal.user_id,
        ~hidden_jobs.correlate(group, Analysis).exists(),
    )


async def group_holds_private_evidence(session: AsyncSession, group_id: UUID) -> bool:
    """Whether a trial or trial-less job behind the group is private evidence, which
    stamps a report published over it owner-only."""
    hidden_trials, hidden_jobs = _hidden_group_arms(
        _contributing_trials(group_ids=[group_id]).subquery(),
        _trialless_jobs(group_ids=[group_id]),
        trial_evidence_allowed(None),
        job_evidence_allowed(None),
    )
    # Review finding (no test reaches `hidden_jobs`) answered without one: no writer
    # puts a private job under an unflagged group, since group creation flags the group
    # from its jobs and a retry or regrade copies its source's config (0 of 580 groups,
    # 2026-11-28). The arm keeps this stamp on the page read's own helper.
    return bool(
        await session.scalar(
            sa.select(sa.or_(hidden_trials.exists(), hidden_jobs.exists()))
        )
    )


# Review finding (a report that recorded no trial reads as one written before recording)
# kept: it gets #2942's group check, which can hide such a report but never opens it to
# a reader who cannot open its inputs; 1 of 61 group reports recorded none, and 0 met a
# private trial since (2026-11-28).
def recorded_inputs() -> sa.Exists:
    """Whether the `Analysis` row recorded the trials its report read."""
    from ge_api.db.tables import Analysis, AnalysisInputTrial

    return (
        sa.select(1)
        .where(AnalysisInputTrial.analysis_id == Analysis.analysis_id)
        .correlate_except(AnalysisInputTrial)
        .exists()
    )


def refused_recorded_input(readable: sa.ColumnElement[bool]) -> sa.Exists:
    """Whether a trial the `Analysis` row recorded is gone or refused by *readable*
    now; a purge keeps the trial row, so a purge alone refuses nothing."""
    from ge_api.db.tables import Analysis, AnalysisInputTrial

    return (
        sa.select(1)
        .select_from(AnalysisInputTrial)
        .outerjoin(Trial, Trial.trial_id == AnalysisInputTrial.trial_id)
        .where(
            AnalysisInputTrial.analysis_id == Analysis.analysis_id,
            sa.or_(Trial.trial_id.is_(None), readable.is_not(True)),
        )
        .correlate_except(AnalysisInputTrial, Trial)
        .exists()
    )


def refused_round_member(readable: sa.ColumnElement[bool]) -> sa.Exists:
    """Whether a current member trial of the `CompletedRound` row is refused by
    *readable*, the check a round report that recorded no inputs gets."""
    from ge_api.db.tables import CompletedRound

    return (
        sa.exists()
        .where(
            Trial.trial_id == sa.any_(CompletedRound.member_trial_ids),
            readable.is_not(True),
        )
        .correlate(CompletedRound)
    )


def shared_analysis(principal: Principal) -> sa.ColumnElement[bool]:
    """A report is shared through its group or every execution job it names, while the
    reader can open each trial it recorded or, with none recorded, the group's."""
    from ge_api.db.tables import Analysis, AnalysisJob

    refused = refused_recorded_input(trial_readable_to(principal))
    recorded = recorded_inputs()
    group = (
        sa.select(1)
        .where(
            RunGroup.group_id == Analysis.group_id,
            shared_group(principal),
            # Review finding (a purge should hide a shared report) shown invalid: a
            # purge deletes stored files and decides nobody's access, so one rule holds
            # for the writer and every reader: each trial the report read passes
            # `trial_readable_to`, which a private input fails and a purge does not.
            sa.or_(
                sa.and_(
                    recorded,
                    sa.or_(RunGroup.submitted_by == principal.user_id, ~refused),
                    group_unrecorded_jobs_readable_to(principal),
                ),
                sa.and_(~recorded, group_trial_evidence_readable_to(principal)),
            ),
        )
        .correlate_except(RunGroup)
        .exists()
    )
    named = (
        sa.select(1)
        .where(AnalysisJob.analysis_id == Analysis.analysis_id)
        .correlate_except(AnalysisJob)
        .exists()
    )
    foreign = (
        sa.select(1)
        .where(
            AnalysisJob.analysis_id == Analysis.analysis_id,
            ~shared_job(principal, AnalysisJob.job_id),
        )
        .correlate_except(AnalysisJob)
        .exists()
    )
    return sa.and_(
        Analysis.owner_only.is_(False),
        sa.or_(group, sa.and_(named, ~foreign, ~refused)),
    )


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
            "root_error": None,
            "root_error_trial_id": None,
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
    contributing = _contributing_trials(group_ids=all_ids).subquery()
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
    hidden = await session.scalars(sa.union(hidden_trials, hidden_jobs))
    return set(hidden)
