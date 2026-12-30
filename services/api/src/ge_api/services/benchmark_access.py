"""Scoped benchmark grants shared by task and evaluation authorization."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array
from ge_api.db.tables import (
    DraftRevisionRun,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    TaskRunReturn,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmark,
    CustomBenchmarkTask,
)
from ge_api.db.tables.jobs import HARBOR_RUN_KIND
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.organization_access import own_organizations
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.task_access import (
    QueryViewer,
    is_published,
    public_benchmark,
    public_task,
    visible_to,
)
from ge_api.services.task_access import (
    benchmark_grant as benchmark_grant,
)
from ge_api.services.task_access import (
    shared_task as shared_task,
)
from ge_core.ports.identity import Principal, Role


def edit_grant_applies(principal: Principal, benchmark: CustomBenchmark) -> bool:
    """Whether an Edit grant takes effect: a role that writes on a live benchmark, the
    same terms `shared_task` sets for editing its member tasks."""
    return (
        (principal.is_admin or principal.role is Role.CONTRIBUTOR)
        and benchmark.archived_at is None
        and benchmark.deletion_started_at is None
    )


def member_benchmark(principal: Principal) -> sa.ColumnElement[bool]:
    """Whether the selected benchmark is live and belongs to a shared organization
    *principal* is in now, so it reads and runs for them as a published one does."""
    return sa.and_(
        CustomBenchmark.organization_id.in_(own_organizations(principal.user_id)),
        CustomBenchmark.archived_at.is_(None),
        CustomBenchmark.deletion_started_at.is_(None),
    )


def benchmark_access(
    principal: Principal, *, edit: bool = False
) -> sa.ColumnElement[bool]:
    """Owners and operators retain access; other accounts need an explicit grant, or
    for reads a published benchmark or one of their organization's."""
    if principal.is_admin:
        return sa.true()
    # Review finding (PR 1498, throttle Community Prompts reads before GitHub) declined:
    # nothing measured shows GitHub quota or load trouble, and no cap is added without
    # that; a View share already reaches the same read, and readers are signed in.
    return sa.or_(
        CustomBenchmark.owner_id == principal.user_id,
        benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=edit),
        *(() if edit else (public_benchmark(), member_benchmark(principal))),
    )


def launch_access(principal: Principal) -> sa.ColumnElement[bool]:
    """Who may launch runs over the benchmark: Edit access, its organization's members,
    or any signed-in account on a published benchmark."""
    # Review finding (PR 1498, a lab account's Edit grant launches nothing) does not
    # hold: each selected task is checked with `runnable_to` next, so a lab account runs
    # tasks it owns or reaches by publication or direct share, and 409 names the rest
    # (`test_custom_run_checks_selected_task_execution_rights`).
    return sa.or_(
        benchmark_access(principal, edit=True),
        public_benchmark(),
        member_benchmark(principal),
    )


def launches_as_member(principal: Principal) -> sa.ColumnElement[bool]:
    """Whether *principal* may launch over the benchmark only as its organization's
    member, with neither Edit access nor a publication to launch by."""
    return sa.and_(
        member_benchmark(principal),
        ~benchmark_access(principal, edit=True),
        ~public_benchmark(),
    )


def may_launch(benchmark: CustomBenchmark, *, can_edit: bool, member: bool) -> bool:
    """`launch_access` for one loaded benchmark; the launch checks liveness itself."""
    return can_edit or member or is_published(benchmark)


async def lock_in_id_order(
    session: AsyncSession,
    where: sa.ColumnElement[bool],
    exclusive: sa.ColumnElement[bool],
) -> None:
    """Lock the benchmarks *where* selects one at a time in id order, exclusively where
    *exclusive* holds and shared otherwise, so writers mixing both cannot deadlock."""
    rows = await session.execute(
        sa.select(CustomBenchmark.benchmark_id, exclusive)
        .where(where)
        .order_by(CustomBenchmark.benchmark_id)
    )
    for benchmark_id, is_exclusive in rows.tuples().all():
        await session.execute(
            sa.select(CustomBenchmark.benchmark_id)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .with_for_update(read=not is_exclusive)
        )


async def lock_task_benchmark_grants(
    session: AsyncSession, task: Task, principal: Principal
) -> None:
    """Hold the benchmark rows that open a foreign task through its write and final
    check: Edit grants exclusively, publications shared so launches go on."""
    if principal.is_admin or task.contributor_id == principal.user_id:
        return
    edit = benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=True)
    holding = sa.select(CustomBenchmarkTask.benchmark_id).where(
        CustomBenchmarkTask.task_id == task.task_id
    )
    await lock_in_id_order(
        session,
        sa.and_(
            CustomBenchmark.benchmark_id.in_(holding),
            sa.or_(edit, public_benchmark()),
        ),
        edit,
    )


def ran_a_draft(job_id: sa.ColumnExpressionArgument[UUID | None]) -> sa.Exists:
    """Whether the job ran a draft revision, which stays its submitter's even in a
    public member's slot."""
    return sa.exists().where(DraftRevisionRun.job_id == job_id)


def private_group(group: Any = RunGroup) -> sa.ColumnElement[bool]:
    """A group no benchmark share exposes: private credentials or a draft revision."""
    return sa.or_(
        group.owner_only.is_(True),
        sa.select(1)
        .where(RunGroupTaskRevision.group_id == group.group_id)
        .correlate_except(RunGroupTaskRevision)
        .exists(),
    )


def unapproved_group(group: Any = RunGroup) -> sa.ColumnElement[bool]:
    """A group holding a generated task whose security review has not passed, which no
    one but the benchmark's owner may read."""
    generated = aliased(Task)
    return (
        sa.select(1)
        .select_from(RunGroupTask)
        .join(generated, generated.task_id == RunGroupTask.task_id)
        .where(
            RunGroupTask.group_id == group.group_id,
            generated.generated_origin == GENERATED_ORIGIN_UNAPPROVED,
        )
        .correlate_except(RunGroupTask, generated)
        .exists()
    )


def shared_group(
    principal: QueryViewer | None,
    group: Any = RunGroup,
    *,
    benchmark_id: Any | None = None,
) -> sa.ColumnElement[bool]:
    """Share committed evaluations; a benchmark context stands for its read share."""
    if benchmark_id is None:
        benchmark_read = (
            benchmark_grant(principal, CustomBenchmark.benchmark_id)
            if principal is not None
            else sa.false()
        )
    else:
        benchmark_read = sa.and_(
            CustomBenchmark.benchmark_id == benchmark_id,
            ~public_benchmark(),
        )
    return sa.and_(
        ~private_group(group),
        sa.select(1)
        .where(
            CustomBenchmark.benchmark_id == group.custom_benchmark_id,
            sa.or_(
                CustomBenchmark.owner_id == principal.user_id
                if principal is not None
                else sa.false(),
                sa.and_(
                    sa.or_(benchmark_read, public_benchmark()),
                    ~unapproved_group(group),
                ),
            ),
        )
        .correlate_except(CustomBenchmark)
        .exists(),
    )


def benchmark_evaluation_access(
    principal: QueryViewer, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Read benchmark scores under existing owner/operator or current sharing access."""
    if principal.is_admin:
        return sa.true()
    return sa.or_(
        group.submitted_by == principal.user_id,
        shared_group(principal, group),
        organization_group(principal, group),
    )


def _open_task(task_id: Any, organization_id: Any) -> sa.ColumnElement[bool]:
    """Whether the members of *organization_id* may read runs of the task: it is their
    organization's or public, and no security review holds it."""
    return (
        sa.exists()
        .where(
            Task.task_id == task_id,
            sa.or_(Task.organization_id == organization_id, public_task()),
            Task.generated_origin.is_distinct_from(GENERATED_ORIGIN_UNAPPROVED),
        )
        .correlate_except(Task)
    )


def _open_run(organization_id: Any) -> sa.ColumnElement[bool]:
    """Whether the members of *organization_id* may read the selected run: its task is
    open to them, it ran no draft, and both hold for the run a regrade grades."""
    # A regrade shows its agent's work, which may be on another version of the task.
    # Review finding (an old regrade names its source only by trial) shown invalid: each
    # has named its source job since 2026-09-23, before any shared organization, and
    # older work never moves into one (ADR-0014).
    shown = aliased(JobSubmission, name="shown")
    shows_closed_task = (
        sa.exists()
        .where(
            shown.job_id.in_((JobSubmission.job_id, JobSubmission.source_agent_job_id)),
            ~_open_task(shown.task_id, organization_id),
        )
        .correlate_except(shown)
    )
    return sa.and_(
        JobSubmission.kind == HARBOR_RUN_KIND,
        ~shows_closed_task,
        ~ran_a_draft(JobSubmission.job_id),
        ~ran_a_draft(JobSubmission.source_agent_job_id),
    )


def group_runs(group_ids: Any = None, job_ids: Any = None) -> sa.Subquery:
    """`(group_id, job_id)` for each run of a group and each regrade whose grade
    replaces one of theirs, narrowed by group or job ids when given."""
    held = group_job_membership(group_ids=group_ids, job_ids=job_ids)
    replacing = (
        sa.select(JobSubmission.job_id, Trial.job_id.label("graded_job_id"))
        .join(Trial, Trial.trial_id == JobSubmission.retry_of_trial_id)
        .where(JobSubmission.replaces_grade)
    )
    if job_ids is not None:
        replacing = replacing.where(JobSubmission.job_id.in_(job_ids))
    regrades = replacing.subquery("replacing")
    graded = group_job_membership(
        group_ids=group_ids,
        job_ids=None if job_ids is None else sa.select(regrades.c.graded_job_id),
    )
    return sa.union_all(
        sa.select(held.c.group_id, held.c.job_id),
        sa.select(graded.c.group_id, regrades.c.job_id).join(
            regrades, regrades.c.graded_job_id == graded.c.job_id
        ),
    ).subquery("group_runs")


def _in_no_group(job_id: Any) -> sa.ColumnElement[bool]:
    """Whether the job is no group's run."""
    return sa.and_(
        *(
            ~sa.exists().where(table.job_id == job_id).correlate_except(table)
            for table in (RunGroupJob, RunGroupAttemptExecution)
        )
    )


def organization_runs(
    opens: Callable[[Any], sa.ColumnElement[bool]],
    *,
    candidate_job_ids: Any = None,
) -> sa.Select[Any]:
    """`(job_id, organization_id)` for each run open to the members of an organization
    *opens* admits: its group's, or its own for a run in no group."""
    # A run goes by its group's organization whoever retries or regrades it, so the
    # organization keeps the group after its launcher leaves; who pays is unchanged.
    groups = sa.select(RunGroup.group_id).where(opens(RunGroup.organization_id))
    runs = group_runs(groups, candidate_job_ids)
    grouped = (
        sa.select(runs.c.job_id, RunGroup.organization_id)
        .join_from(runs, RunGroup, RunGroup.group_id == runs.c.group_id)
        .where(RunGroup.owner_only.is_(False))
    )
    alone = (
        sa.select(JobSubmission.job_id, JobSubmission.organization_id)
        .outerjoin(
            Trial,
            sa.and_(
                Trial.trial_id == JobSubmission.retry_of_trial_id,
                JobSubmission.replaces_grade,
            ),
        )
        .where(
            opens(JobSubmission.organization_id),
            _in_no_group(JobSubmission.job_id),
            _in_no_group(Trial.job_id),
        )
    )
    if candidate_job_ids is not None:
        alone = alone.where(JobSubmission.job_id.in_(candidate_job_ids))
    filed = sa.union_all(grouped, alone).subquery("filed")
    return (
        sa.select(filed.c.job_id, filed.c.organization_id)
        .join(JobSubmission, JobSubmission.job_id == filed.c.job_id)
        .where(_open_run(filed.c.organization_id))
    )


def organization_run(
    principal: QueryViewer,
    job_id: Any,
    *,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Whether a shared organization *principal* is in now opens the run to them; the
    caller withholds private evidence, and *candidate_job_ids* anchors a keyed check."""
    # Review finding (keep runs owner-scoped, or ask for a grant) shown invalid:
    # ADR-0014 opens a private run to its organization's members with no grant.
    # Review finding (a list builds every run the organizations open first) shown
    # invalid: with 12,008 runs, finding which of a group's runs a member opens took
    # 389 and 487 ms without this rule, 376 and 497 ms with it (2026-12-08).
    mine = own_organizations(principal.user_id)
    held = organization_runs(
        lambda column: column.in_(mine), candidate_job_ids=candidate_job_ids
    ).cte()
    return job_id.in_(sa.select(held.c.job_id))


def open_group(group: Any = RunGroup) -> sa.ColumnElement[bool]:
    """Whether the members of the group's organization may read it: nothing in it is
    private or closed to them, and its benchmark is live and theirs, or public."""
    # Named inside the union too: a join on the group alone read every group's runs.
    runs = group_runs(sa.select(group.group_id).correlate(group))
    closed_run = (
        sa.select(1)
        .join_from(runs, JobSubmission, JobSubmission.job_id == runs.c.job_id)
        .where(JobSubmission.purged_at.is_(None), ~_open_run(group.organization_id))
        .correlate(group)
        .exists()
    )
    closed_task = (
        sa.select(1)
        .where(
            RunGroupTask.group_id == group.group_id,
            ~_open_task(RunGroupTask.task_id, group.organization_id),
        )
        .correlate_except(RunGroupTask)
        .exists()
    )
    benchmark = (
        sa.exists()
        .where(
            CustomBenchmark.benchmark_id == group.custom_benchmark_id,
            sa.or_(
                public_benchmark(),
                sa.and_(
                    CustomBenchmark.organization_id == group.organization_id,
                    CustomBenchmark.archived_at.is_(None),
                    CustomBenchmark.deletion_started_at.is_(None),
                ),
            ),
        )
        .correlate_except(CustomBenchmark)
    )
    return sa.and_(
        sa.or_(group.custom_benchmark_id.is_(None), benchmark),
        ~private_group(group),
        ~closed_task,
        ~closed_run,
    )


def organization_group(
    principal: QueryViewer, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Whether a shared organization *principal* is in now opens the group to them."""
    return sa.and_(
        group.organization_id.in_(own_organizations(principal.user_id)),
        open_group(group),
    )


def lineage_parent(
    child: Any, parent: Any, source_trial: Any
) -> sa.ColumnElement[bool]:
    """Whether *parent* is the job *child* retries, takes its agent run from, or
    regrades a trial of; *source_trial* is the trial `child.retry_of_trial_id` names."""
    return sa.or_(
        parent.job_id == child.retry_of_job_id,
        parent.job_id == child.source_agent_job_id,
        parent.job_id == source_trial.job_id,
    )


def same_task_step(
    child: Any, parent: Any, source_trial: Any
) -> sa.ColumnElement[bool]:
    """Whether the lineage step from *child* to *parent* stays on *child*'s task, so a
    share of *parent* reaches *child* whoever reads it."""
    return sa.or_(
        child.task_id.is_not_distinct_from(parent.task_id),
        # Legacy aggregate jobs identify an exact source version by trial.
        sa.and_(
            parent.task_id.is_(None),
            source_trial.job_id == parent.job_id,
            child.task_id == source_trial.task_id,
        ),
    )


def slot_version_readable(
    principal: Principal | None,
    job_task_id: Any,
    slot_task_id: Any,
    *,
    benchmark_id: Any | None = None,
) -> sa.ColumnElement[bool]:
    """Whether the version a slot's job ran is the slot's own or one *principal* can
    view; *benchmark_id* is a stored row's benchmark audience."""
    viewable = (
        sa.select(1)
        .where(
            Task.task_id == job_task_id,
            visible_to(principal, benchmark_id=benchmark_id),
        )
        .correlate_except(Task)
        .exists()
    )
    return sa.or_(job_task_id.is_not_distinct_from(slot_task_id), viewable)


#: A job's version for `_in_shared_run`, aliased once: a join to a per-call ORM alias
#: added 128 MB to the peak of one `test_run_list_pages.py` test (2026-11-28).
_JOB_VERSION = sa.table(
    JobSubmission.__tablename__,
    sa.column("job_id", JobSubmission.job_id.type),
    sa.column("task_id", JobSubmission.task_id.type),
).alias("job_version")


def _shared_run_jobs(shared: Any, job_ids: Any = None) -> sa.CompoundSelect[Any]:
    """The jobs a run in *shared* launched, directly or as a slot's own replacement,
    among *job_ids* when given."""
    member = (
        sa.select(RunGroupJob.job_id)
        .select_from(RunGroupJob)
        .join(shared, shared.c.group_id == RunGroupJob.group_id)
    )
    execution = (
        sa.select(RunGroupAttemptExecution.job_id)
        .select_from(RunGroupAttemptExecution)
        .join(shared, shared.c.group_id == RunGroupAttemptExecution.group_id)
        .join(_JOB_VERSION, _JOB_VERSION.c.job_id == RunGroupAttemptExecution.job_id)
        .where(_JOB_VERSION.c.task_id == RunGroupAttemptExecution.task_id)
    )
    if job_ids is not None:
        member = member.where(RunGroupJob.job_id.in_(job_ids))
        execution = execution.where(RunGroupAttemptExecution.job_id.in_(job_ids))
    return sa.union(member, execution)


def _in_shared_run(
    shared: Any, job_id: Any, job_ids: Any = None
) -> sa.ColumnElement[bool]:
    """Whether a run in `shared` launched this job or holds it as a replacement on
    its slot's own version; *job_ids* names every job the caller tests."""
    jobs = _shared_run_jobs(shared, job_ids).subquery()
    return job_id.in_(sa.select(jobs.c.job_id))


#: Keyed sequence or single-statement SQL subquery anchoring `_shared_job_ids`.
CandidateJobIds = Sequence[Any] | sa.Select[Any] | sa.CompoundSelect[Any]


def _shared_job_ids(
    principal: QueryViewer | None,
    *,
    benchmark_id: Any | None = None,
    families: Sequence[tuple[str, str]] | None = None,
    candidate_job_ids: CandidateJobIds | None = None,
    only_candidates: bool = False,
) -> sa.CompoundSelect[Any]:
    """The jobs sharing reaches, directly or by lineage; *families* limits the walk to
    those and their forks, *only_candidates* the whole set to *candidate_job_ids*."""
    # One uncorrelated set of shared job ids: the direct run plus every lineage
    # descent, so a bulk read walks the few lineage rows once (STA-408).
    orgs = text_array(org for org, _ in (families or ()))
    names = text_array(name for _, name in (families or ()))
    family_tasks = None
    if families:
        family_tasks = sa.union(
            sa.select(Task.task_id).where(
                in_arrays((Task.org, Task.name), orgs, names)
            ),
            sa.select(TaskRunReturn.fork_task_id).where(
                in_arrays(
                    (TaskRunReturn.parent_org, TaskRunReturn.parent_name), orgs, names
                )
            ),
        ).cte()
    shared_all = (
        sa.select(RunGroup.group_id)
        .where(shared_group(principal, benchmark_id=benchmark_id))
        .cte()
    )
    shared_query = sa.select(RunGroup.group_id).where(
        shared_group(principal, benchmark_id=benchmark_id)
    )
    if family_tasks is not None:
        shared_query = (
            shared_query.join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
            .where(RunGroupTask.task_id.in_(sa.select(family_tasks.c.task_id)))
            .distinct()
        )
    shared = shared_query.cte()
    first = aliased(JobSubmission)
    chain: Any = (
        sa.select(
            first.job_id.label("origin_job_id"),
            first.job_id,
            first.task_id,
            first.retry_of_job_id,
            first.source_agent_job_id,
            first.retry_of_trial_id,
        )
        .select_from(first)
        .where(
            sa.or_(
                first.retry_of_job_id.is_not(None),
                first.source_agent_job_id.is_not(None),
                first.retry_of_trial_id.is_not(None),
            )
        )
    )
    if family_tasks is not None:
        chain = chain.where(first.task_id.in_(sa.select(family_tasks.c.task_id)))
    if candidate_job_ids is not None:
        chain = chain.where(first.job_id.in_(candidate_job_ids))
    chain = chain.cte(recursive=True, nesting=True)
    parent = aliased(JobSubmission)
    # Keep each recursive lineage step's source lookup on its trial id, instead of
    # hashing every trial when the planner chooses a set-based join.
    source_trial = (
        sa.select(Trial.job_id, Trial.task_id)
        .where(Trial.trial_id == chain.c.retry_of_trial_id)
        .correlate(chain)
        .offset(0)
        .lateral("shared_source_trial")
    )
    readable_task = (
        sa.select(1)
        .where(
            Task.task_id == chain.c.task_id,
            visible_to(principal, benchmark_id=benchmark_id),
        )
        .correlate(chain)
        .exists()
    )
    chain = chain.union(
        sa.select(
            chain.c.origin_job_id,
            parent.job_id,
            parent.task_id,
            parent.retry_of_job_id,
            parent.source_agent_job_id,
            parent.retry_of_trial_id,
        )
        .select_from(chain)
        .outerjoin(source_trial, sa.true())
        .join(parent, lineage_parent(chain.c, parent, source_trial.c))
        .where(sa.or_(same_task_step(chain.c, parent, source_trial.c), readable_task))
    )
    # Opt-in: a `shared_job_exists` caller may read direct jobs its candidates leave out
    # (`leaderboard_groups` anchors only the lineage walk), so it keeps the whole set.
    limited = only_candidates and candidate_job_ids is not None
    direct = _shared_run_jobs(shared, candidate_job_ids if limited else None).subquery()
    direct_jobs = sa.select(direct.c.job_id)
    if family_tasks is not None:
        direct_jobs = direct_jobs.join(
            JobSubmission, JobSubmission.job_id == direct.c.job_id
        ).where(JobSubmission.task_id.in_(sa.select(family_tasks.c.task_id)))
    reached = sa.select(chain.c.origin_job_id).where(
        _in_shared_run(
            shared_all,
            chain.c.job_id,
            sa.select(chain.c.job_id) if limited else None,
        )
    )
    # Via `job_submissions`, which seeds every origin, so the set is unchanged: sized
    # from the walk it was guessed at 2.35M jobs for 13,258, too big to hash (STA-946).
    descended = sa.select(JobSubmission.job_id).where(JobSubmission.job_id.in_(reached))
    return direct_jobs.union(descended)


def shared_job(
    principal: QueryViewer | None,
    job_id: Any,
    *,
    benchmark_id: Any | None = None,
    families: Sequence[tuple[str, str]] | None = None,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Share pinned retries; a benchmark grant supplies read context. *families* narrows
    the walk to those and forks; *candidate_job_ids* must hold every *job_id* tested."""
    ids = _shared_job_ids(
        principal,
        benchmark_id=benchmark_id,
        families=families,
        candidate_job_ids=candidate_job_ids,
        only_candidates=True,
    ).cte()
    return job_id.in_(sa.select(ids.c.job_id))


def shared_job_exists(
    principal: QueryViewer | None,
    job_id: Any,
    candidate_job_ids: CandidateJobIds,
    *,
    benchmark_id: Any | None = None,
) -> sa.Exists:
    """Positive EXISTS membership over `_shared_job_ids` anchored to
    *candidate_job_ids*, only for enclosing EXISTS / IS NOT TRUE callers."""
    ids = _shared_job_ids(
        principal,
        benchmark_id=benchmark_id,
        candidate_job_ids=candidate_job_ids,
    ).cte()
    return sa.select(1).where(ids.c.job_id == job_id).correlate_except(ids).exists()


async def may_read_shared_group(
    session: AsyncSession, group: RunGroup | None, principal: Principal
) -> bool:
    """Check current grants on every read so revocation needs no identity refresh."""
    if group is None or group.owner_only:
        return False
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    RunGroup.group_id == group.group_id, shared_group(principal)
                )
            )
        )
    )


async def may_save_private_task(
    session: AsyncSession, task: Task, principal: Principal
) -> bool:
    """Owners and explicit benchmark editors may save a private task's next version."""
    from ge_core.models.task import TaskVisibility

    return task.visibility is TaskVisibility.PRIVATE and (
        task.contributor_id == principal.user_id
        or bool(
            await session.scalar(
                sa.select(shared_task(principal, task.task_id, edit=True))
            )
        )
    )
