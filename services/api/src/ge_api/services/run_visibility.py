"""Shared visibility predicate for persisted run jobs.

Kept separate from ``services.runs`` so dataset aggregates can use the exact
same audience rule without creating a runs <-> dataset_reads import cycle.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.plan_mode import plan_as
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunListAsk,
    RunListKey,
    RunListPart,
    RunListRow,
    Task,
    TaskRunReturn,
    Trial,
    TrialGrade,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.jobs import HARBOR_RUN_KIND as HARBOR_RUN_KIND
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.agent_receipts import replaced_by_retry, superseded_among
from ge_api.services.benchmark_access import (
    CandidateJobIds,
    _shared_job_ids,
    lineage_parent,
    organization_run,
    organization_runs,
    private_group,
    same_task_step,
    shared_job,
    unapproved_group,
)
from ge_api.services.organization_access import shared_organization
from ge_api.services.task_access import QueryViewer, public_benchmark, visible_to
from ge_api.services.trial_policy import (
    authoritative_trial,
    completed_graded_run,
    counted_trial,
    listed_graded_rules,
)
from ge_api.services.visibility import (
    _trial_readable_with,
    job_evidence_allowed,
    public_task_trial_clause,
    ran_a_draft,
    returned_fork,
    trial_evidence_allowed,
    trial_visible_to,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal

#: The key of every run a published benchmark shares; each active non-operator account's
#: stored list holds it (`user_permissions`), so no list names such a benchmark.
OPEN_BENCHMARK_KEY = "bench:open"
#: The key an operator holds (`viewer_run_keys`).
EVIDENCE_KEY = "audience:evidence"
#: The key of a shared organization's current members, before its id.
MEMBER_KEY = "org_member:"
#: The prefixes of the keys a benchmark or an organization gives a run
#: (`run_audience_keys`).
SHARE_KEYS = ("bench:", "bench_owner:", MEMBER_KEY)
#: Stands for the task of a task-less job in `run_lineage`: no task has this id.
_NO_TASK = UUID(int=0)


def _on_task(*clauses: sa.ColumnElement[bool]) -> sa.ColumnElement[bool]:
    """Whether the job's task meets *clauses*."""
    # Load-bearing: an outer query may join Task; this correlate keeps the
    # EXISTS's Task local instead of binding it to that outer FROM.
    return (
        sa.exists()
        .where(Task.task_id == JobSubmission.task_id, *clauses)
        .correlate(JobSubmission)
    )


def _not_unreviewed_or_draft() -> tuple[sa.ColumnElement[bool], ...]:
    """Not a run of a generated task awaiting security approval, and not a run of a
    draft revision: neither reaches a visitor or every signed-in account."""
    return (
        ~_on_task(Task.generated_origin == GENERATED_ORIGIN_UNAPPROVED),
        ~ran_a_draft(JobSubmission.job_id).correlate(JobSubmission),
    )


def visitor_task_clause() -> sa.ColumnElement[bool]:
    """Tasks whose graded public runs are visible to signed-out visitors."""
    return _on_task(
        sa.or_(Task.visibility == TaskVisibility.BENCHMARK, returned_fork())
    )


def _visitor_runs() -> sa.ColumnElement[bool]:
    """What a visitor sees: completed, graded, unpurged runs of a benchmark task or a
    returned fork, with no private evidence."""
    return sa.and_(
        visitor_task_clause(),
        completed_graded_run(),
        JobSubmission.purged_at.is_(None),
        job_evidence_allowed(None),
        *_not_unreviewed_or_draft(),
    )


def _public_task_runs() -> sa.ColumnElement[bool]:
    """Runs of a public task (benchmark, listed and accepted, or a returned fork) that
    are neither unreviewed nor a draft."""
    public_task = sa.or_(
        Task.visibility == TaskVisibility.BENCHMARK,
        sa.and_(
            Task.visibility == TaskVisibility.LISTED,
            Task.state == ReviewState.ACCEPTED,
        ),
        returned_fork(),
    )
    return sa.and_(_on_task(public_task), *_not_unreviewed_or_draft())


def _signed_in_runs() -> sa.ColumnElement[bool]:
    """What every signed-in account sees: public-task runs with no private evidence."""
    return sa.and_(job_evidence_allowed(None), _public_task_runs())


Audience = Literal["public", "signed_in", "evidence"]

#: Who sees a run that is neither their own nor shared with them, narrowest first.
#: Each holds the ones before it (`test_each_audience_holds_the_narrower_ones`).
AUDIENCES: dict[Audience, Callable[[], sa.ColumnElement[bool]]] = {
    "public": _visitor_runs,
    "signed_in": _signed_in_runs,
    "evidence": lambda: job_evidence_allowed(None),
}


def viewer_audience(principal: Principal | None) -> Audience:
    """The widest audience *principal* belongs to: visitor, signed-in or operator."""
    if principal is None:
        return "public"
    return "evidence" if principal.is_admin else "signed_in"


def _job_visible_with(
    principal: QueryViewer | None,
    evidence: sa.ColumnElement[bool],
    shared: sa.ColumnElement[bool],
    *,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Combine job evidence privacy with ownership, org, public tasks and *shared*."""
    if principal is None:
        # An identity-free benchmark reader opens shared or public-task jobs,
        # as `trial_readable_to` does for trials.
        return sa.and_(evidence, sa.or_(shared, _public_task_runs()))
    own = JobSubmission.submitted_by == principal.user_id
    team = organization_run(
        principal, JobSubmission.job_id, candidate_job_ids=candidate_job_ids
    )
    return sa.and_(evidence, sa.or_(own, shared, team, _public_task_runs()))


def job_visible_to(
    principal: QueryViewer | None,
    *,
    benchmark_id: Any | None = None,
    candidate_job_ids: CandidateJobIds | None = None,
) -> sa.ColumnElement[bool]:
    """Jobs their audience reaches (`AUDIENCES`), their own, or shared by a benchmark or
    organization, in the statement shape the hot count and list reads were tuned on."""
    if principal is None and benchmark_id is None:
        return _visitor_runs()
    evidence = job_evidence_allowed(principal)
    if principal is not None and principal.is_admin:
        return evidence
    shared = shared_job(
        principal,
        JobSubmission.job_id,
        benchmark_id=benchmark_id,
        candidate_job_ids=candidate_job_ids,
    )
    return _job_visible_with(
        principal, evidence, shared, candidate_job_ids=candidate_job_ids
    )


def run_audience() -> sa.ColumnElement[str]:
    """The first audience in `AUDIENCES` the job reaches; NULL for private evidence."""
    return sa.case(
        *((build(), sa.literal(name)) for name, build in AUDIENCES.items()),
        else_=sa.null(),
    )


def run_lineage() -> sa.CTE:
    """Each job naming a parent and every job its lineage reaches (`lineage_parent`);
    `crossed` holds the task of each job a step left for another or an unknown task."""
    first, parent = aliased(JobSubmission), aliased(JobSubmission)
    source_trial = aliased(Trial)
    # As in `shared_job`, only a job naming a parent starts a walk (532 jobs on
    # 2026-11-14, the runs plan's M4); any other job's runs are its own memberships.
    walk = (
        sa.select(
            first.job_id.label("root"),
            first.job_id,
            first.task_id,
            first.retry_of_job_id,
            first.source_agent_job_id,
            first.retry_of_trial_id,
            sa.cast(sa.literal_column("'{}'"), ARRAY(sa.Uuid)).label("crossed"),
        )
        .where(
            sa.or_(
                first.retry_of_job_id.is_not(None),
                first.source_agent_job_id.is_not(None),
                first.retry_of_trial_id.is_not(None),
            )
        )
        .cte("run_lineage", recursive=True)
    )
    step = same_task_step(walk.c, parent, source_trial)
    left = sa.func.coalesce(walk.c.task_id, _NO_TASK)
    return walk.union(
        sa.select(
            walk.c.root,
            parent.job_id,
            parent.task_id,
            parent.retry_of_job_id,
            parent.source_agent_job_id,
            parent.retry_of_trial_id,
            # IS TRUE: a step to a task-less parent with no source trial is unknown, and
            # `shared_job` follows it only for a reader of the task, so it crosses too.
            sa.case(
                (
                    sa.or_(step.is_(True), left == sa.any_(walk.c.crossed)),
                    walk.c.crossed,
                ),
                else_=sa.func.array_append(walk.c.crossed, left),
            ),
        )
        .select_from(walk)
        .outerjoin(source_trial, source_trial.trial_id == walk.c.retry_of_trial_id)
        .join(parent, lineage_parent(walk.c, parent, source_trial))
    )


def run_audience_keys(lineage: sa.CTE | None = None) -> sa.CTE:
    """Every job's keys, one row each: `audience:<name>`, `user:<submitter>`, per shared
    run `bench:<id>` (or `bench_owner:`) and `bench:open`, and `org_member:<id>`."""
    # Review finding (pre-push, stored keys go stale) shown invalid: `store_runs` in
    # services/run_list_rows.py writes these keys to `run_list_keys`, and rewrites a
    # run's keys after any commit that changes a row or column its `ASK_TABLES` lists.
    walk = run_lineage() if lineage is None else lineage
    # A slot job on another task than its slot's gives no benchmark key of its own: it
    # is shared through the job it names, when that step is one the audience reads.
    executed = (
        sa.select(RunGroupAttemptExecution.job_id, RunGroupAttemptExecution.group_id)
        .join(JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id)
        .where(
            JobSubmission.task_id.is_not_distinct_from(RunGroupAttemptExecution.task_id)
        )
    )
    member = sa.union(
        sa.select(RunGroupJob.job_id, RunGroupJob.group_id), executed
    ).subquery("run_membership")
    # The runs a job counts in: its own, and those its lineage reaches (with `crossed`).
    held_by = sa.union(
        sa.select(
            member.c.job_id.label("root"),
            member.c.group_id,
            sa.cast(sa.literal_column("'{}'"), ARRAY(sa.Uuid)).label("crossed"),
        ),
        sa.select(walk.c.root, member.c.group_id, walk.c.crossed).join(
            member, member.c.job_id == walk.c.job_id
        ),
    ).subquery("held_by")
    benchmark = sa.cast(RunGroup.custom_benchmark_id, sa.Text)
    # A share crosses a step only when every account reads the task it left; a reader's
    # own reach of it (author, grant, private benchmark member) is `run_live_checks`'.
    left = (
        sa.func.unnest(held_by.c.crossed)
        .table_valued("task_id")
        .render_derived(name="left_task")
    )
    # The NULL names no private benchmark: an owner holds these keys with no grant row,
    # and `shared_task` reads a member by grant alone, so its owner may not read one.
    viewed = (
        sa.exists()
        .where(
            Task.task_id == left.c.task_id,
            visible_to(None, benchmark_id=sa.null()),
        )
        .correlate_except(Task)
    )
    unviewed = sa.exists(sa.select(1).select_from(left).where(~viewed))
    published = (
        sa.exists()
        .where(
            CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
            public_benchmark(),
        )
        .correlate_except(CustomBenchmark)
    )

    def shared(key: Any, *clauses: sa.ColumnElement[bool]) -> sa.Select:
        """Each job with *key* per evidence-open run it counts in that is shared and
        meets *clauses*."""
        return (
            sa.select(JobSubmission.job_id, key.label("key"))
            .join(held_by, held_by.c.root == JobSubmission.job_id)
            .join(RunGroup, RunGroup.group_id == held_by.c.group_id)
            .where(
                RunGroup.custom_benchmark_id.is_not(None),
                ~private_group(),
                AUDIENCES["evidence"](),
                ~unviewed,
                *clauses,
            )
        )

    reached = sa.select(
        JobSubmission.job_id, run_audience().label("audience")
    ).subquery()
    team = organization_runs(shared_organization).subquery("team")
    return sa.union(
        sa.select(
            reached.c.job_id,
            (sa.literal("audience:") + reached.c.audience).label("key"),
        ).where(reached.c.audience.is_not(None)),
        sa.select(
            JobSubmission.job_id,
            (sa.literal("user:") + JobSubmission.submitted_by).label("key"),
        ).where(JobSubmission.submitted_by.is_not(None)),
        shared(
            sa.case(
                (unapproved_group(), sa.literal("bench_owner:") + benchmark),
                else_=sa.literal("bench:") + benchmark,
            )
        ),
        shared(sa.literal(OPEN_BENCHMARK_KEY), ~unapproved_group(), published),
        sa.select(
            JobSubmission.job_id,
            (sa.literal(MEMBER_KEY) + sa.cast(team.c.organization_id, sa.Text)).label(
                "key"
            ),
        )
        .join(team, team.c.job_id == JobSubmission.job_id)
        .where(AUDIENCES["evidence"]()),
    ).cte()


def run_live_checks(lineage: sa.CTE | None = None) -> sa.Select:
    """Jobs whose lineage leaves their task, where `shared_job` asks per reader whether
    they may read the task: a reader with their own grant of it is answered live."""
    walk = run_lineage() if lineage is None else lineage
    crossed = sa.func.cardinality(walk.c.crossed) > 0
    return sa.select(walk.c.root).where(crossed).distinct()


def audience_keys(principal: Principal | None) -> list[str]:
    """The key of *principal*'s audience and of each narrower one."""
    names = list(AUDIENCES)
    reach = names[: names.index(viewer_audience(principal)) + 1]
    return [f"audience:{name}" for name in reach]


def account_run_keys() -> list[str]:
    """The stored run keys every non-operator account holds, whoever it is: its
    audiences and `OPEN_BENCHMARK_KEY` (see `viewer_run_keys`)."""
    names = list(AUDIENCES)
    reach = names[: names.index("signed_in") + 1]
    return [*(f"audience:{name}" for name in reach), OPEN_BENCHMARK_KEY]


def fallback_run_keys(principal: Principal | None) -> list[str]:
    """A visitor's keys or the defaults for a reader without a stored account."""
    keys = audience_keys(principal)
    if principal is not None:
        keys.append(f"user:{principal.user_id}")
        if not principal.is_admin:
            keys.append(OPEN_BENCHMARK_KEY)
    return keys


async def viewer_run_keys(
    session: AsyncSession, principal: Principal | None
) -> list[str]:
    """The keys *principal* holds: a visitor's audience, or the account's stored keys
    (`users.permissions`), whose `OPEN_BENCHMARK_KEY` opens each published benchmark."""
    if principal is None:
        return fallback_run_keys(principal)
    stored = sa.select(User.permissions).where(User.user_id == principal.user_id)
    held = (await session.execute(stored)).scalar_one_or_none()
    if held is not None:
        return list(held)
    return fallback_run_keys(principal)


def keyed_runs_visible(
    principal: Principal | None, keys: list[str]
) -> sa.ColumnElement[bool]:
    """`job_visible_to` answered from audience keys: a job holding one of *keys*
    (`viewer_run_keys`), or a live-checked job `shared_job` lends this reader."""
    # Review finding (pre-push, every job's keys computed, no caller) shown invalid: in
    # the runs plan (§11 items 2-3) stored rows carry these keys, rebuilt on writes, and
    # reads match them. `run_audience_keys` is that rebuild; this form proves the keys
    # equal the rule and is not a per-request read.
    lineage = run_lineage()
    held = run_audience_keys(lineage)
    keyed = JobSubmission.job_id.in_(
        sa.select(held.c.job_id).where(held.c.key.in_(keys))
    )
    if principal is None or principal.is_admin:
        return keyed
    return sa.or_(keyed, live_shared_runs(principal, lineage))


def stored_live_checks() -> sa.Select:
    """The jobs whose stored row says `live_check`: the rebuild decides who is a
    candidate (`run_live_checks`), and a read takes it from the row."""
    # The flag only picks candidates: the evidence audience and `shared_job` read live,
    # so a stale flag changes which shared runs a pass lists, never who may read a run.
    return sa.select(RunListRow.job_id).where(RunListRow.live_check.is_(True))


def live_shared_runs(
    principal: QueryViewer, lineage: sa.CTE | None = None, *, stored: bool = False
) -> sa.ColumnElement[bool]:
    """Live-checked jobs (`run_live_checks`, or the *stored* flag) that allow evidence
    and that `shared_job` lends *principal*: the reader-dependent clause, no key."""
    candidates = stored_live_checks() if stored else run_live_checks(lineage)
    return sa.and_(
        JobSubmission.job_id.in_(candidates),
        AUDIENCES["evidence"](),
        shared_job(principal, JobSubmission.job_id),
    )


async def viewer_run_extras(
    session: AsyncSession, principal: Principal | None
) -> list[UUID]:
    """The listed jobs *principal* reads beyond its keys (`live_shared_runs`, stored);
    a visitor and an operator have none, since their keys decide every run."""
    extras, _preference_keys = await viewer_run_grants(session, principal)
    return extras


async def viewer_run_grants(
    session: AsyncSession, principal: Principal | None
) -> tuple[list[UUID], list[str]]:
    """The viewer's live-shared listed runs and the live keys of preference sources."""
    if principal is None or principal.is_admin:
        return [], []
    listed = JobSubmission.job_id.in_(stored_live_checks())
    preference = (
        sa.exists()
        .where(
            RunListPart.key
            == sa.literal("live:") + sa.cast(JobSubmission.job_id, sa.Text),
            RunListPart.has_preference.is_(True),
        )
        .correlate(JobSubmission)
    )
    # Source keys are written from UUIDs by `_shares`. Ignore malformed old keys
    # rather than casting them before the publisher can replace the part.
    source_key = RunListPart.key.op("~")(
        r"^live:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
    source_id = sa.case(
        (source_key, sa.cast(sa.func.substr(RunListPart.key, 6), sa.Uuid)),
        else_=None,
    )
    candidates = sa.union(
        stored_live_checks(),
        sa.select(source_id).where(RunListPart.has_preference.is_(True), source_key),
    )
    rows = await session.execute(
        sa.select(JobSubmission.job_id, listed, preference).where(
            JobSubmission.job_id.in_(candidates),
            AUDIENCES["evidence"](),
            shared_job(principal, JobSubmission.job_id),
        )
    )
    values = list(rows)
    return (
        sorted(job_id for job_id, is_listed, _ in values if is_listed),
        sorted(
            f"live:{job_id}" for job_id, _, has_preference in values if has_preference
        ),
    )


def counted_trials(
    builder: Principal | None, *, benchmark_id: UUID | None = None
) -> sa.ColumnElement[bool]:
    """The trials a board built as *builder* counts; None uses the public pool or
    *benchmark_id*'s live published shared-reader scope."""
    if builder is None:
        if benchmark_id is not None:
            return trial_visible_to(None, benchmark_id=benchmark_id)
        return public_task_trial_clause()
    return trial_visible_to(builder)


def task_versions(
    org: sa.SQLColumnExpression[str], name: sa.SQLColumnExpression[str]
) -> sa.Select:
    """Every version's `task_id` sharing this `org/name`: one task, tracked across
    the versions an import or a fork review writes."""
    version = aliased(Task)
    # Correlated: an outer `Task` passed in stays the enclosing row, never a new FROM.
    return (
        sa.select(version.task_id)
        .where(version.org == org, version.name == name)
        .correlate_except(version)
    )


def returned_fork_ids(
    org: sa.SQLColumnExpression[str], name: sa.SQLColumnExpression[str]
) -> sa.Select:
    """The `task_id` of each fork whose runs were returned to this `org/name`."""
    return (
        sa.select(TaskRunReturn.fork_task_id)
        .where(TaskRunReturn.parent_org == org, TaskRunReturn.parent_name == name)
        .correlate_except(TaskRunReturn)
    )


def family_task_ids(
    principal: Principal | None,
    task_id: UUID,
    column: sa.SQLColumnExpression[UUID | None],
) -> sa.ColumnElement[bool]:
    """Whether *column* is a version of *task_id*'s task or a fork returned to it; a
    task the reader cannot see names no family, so it matches nothing."""
    named = (
        sa.select(Task.org, Task.name)
        .where(Task.task_id == task_id, visible_to(principal))
        .subquery()
    )
    return sa.or_(
        column.in_(task_versions(named.c.org, named.c.name)),
        column.in_(returned_fork_ids(named.c.org, named.c.name)),
    )


def pinned_version_of(ran: Any, pinned: Any) -> sa.ColumnElement[bool]:
    """Whether the `Task` row *pinned* is *ran*'s task at the same version or a newer
    one: a dataset pinning *pinned* counts runs of *ran*."""
    return sa.and_(
        pinned.org == ran.org,
        pinned.name == ran.name,
        pinned.version >= ran.version,
    )


def run_family(name: str) -> sa.Subquery:
    """One row per task and the family its runs count under, for `pinned_version_of`;
    a returned fork gets a second row as its parent, at the parent's version."""
    # Keep this a union of two plain tables. A COALESCE over an outer join hid the
    # family index on `tasks` and made production boards three to seven times slower.
    return sa.union_all(
        sa.select(Task.task_id, Task.digest, Task.org, Task.name, Task.version),
        sa.select(
            TaskRunReturn.fork_task_id,
            TaskRunReturn.fork_digest,
            TaskRunReturn.parent_org,
            TaskRunReturn.parent_name,
            TaskRunReturn.parent_version,
        ),
    ).subquery(name)


async def family_versions(
    session: AsyncSession, task_ids: Iterable[UUID]
) -> dict[UUID, int]:
    """Each task's version in its run family: a returned fork's is its parent's, as
    `run_family` counts it."""
    # Review finding declined (PR 3053 r6): a readable trial already carries its task's
    # id, name and digest, so its version is no new disclosure.
    rows = await session.execute(
        sa.select(
            Task.task_id, sa.func.coalesce(TaskRunReturn.parent_version, Task.version)
        )
        .outerjoin(TaskRunReturn, TaskRunReturn.fork_task_id == Task.task_id)
        .where(Task.task_id.in_(set(task_ids)))
    )
    return {task_id: version for task_id, version in rows}


async def graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[Task]
) -> dict[tuple[str, str], tuple[int, int]]:
    """`run_list_reads.graded_counts`, the one entry the counting reads call."""
    # Review finding (a module above both, or one import edge fewer) shown invalid:
    # `run_list_rows` reaches `dataset_reads` by 10 import paths and `custom_benchmarks`
    # by 4, and `run_list_reads` imports it: import here.
    from ge_api.services.run_list_reads import graded_counts as stored

    return await stored(session, principal, tasks)


def _graded_counts_select(
    families: Sequence[tuple[str, str]],
    job_visibility: sa.ColumnElement[bool],
    trial_visibility: sa.ColumnElement[bool],
    *,
    family_arrays: tuple[Any, Any] | None = None,
    viewer_id: str | None = None,
    cte_prefix: str = "",
    shared_jobs: Any | None = None,
) -> sa.Select[Any]:
    """Build the `(org, name, run_count, trial_count)` or keyed batch select."""
    orgs, names = (
        family_arrays
        if family_arrays is not None
        else (
            text_array(org for org, _ in families),
            text_array(name for _, name in families),
        )
    )
    version = aliased(Task)
    visibility = job_visibility
    if shared_jobs is not None:
        visibility = sa.and_(
            job_evidence_allowed(None),
            sa.or_(job_visibility, shared_jobs.c.job_id.is_not(None)),
        )
    # A shared read asks evidence of every job, which no import has. One arm per rule,
    # not one OR, which was 36% slower over 362 synthetic families (2026-12-22).
    rules = (
        (completed_graded_run(),) if shared_jobs is not None else listed_graded_rules()
    )
    arms: list[sa.Select[Any]] = []
    for rule in rules:
        graded = (
            JobSubmission.kind == HARBOR_RUN_KIND,
            rule,
            JobSubmission.purged_at.is_(None),
            visibility,
            ~replaced_by_retry(),
        )
        version_jobs = (
            sa.select(version.org, version.name, JobSubmission.job_id)
            .join_from(version, JobSubmission, JobSubmission.task_id == version.task_id)
            .where(in_arrays((version.org, version.name), orgs, names), *graded)
        )
        fork_jobs = (
            sa.select(
                TaskRunReturn.parent_org,
                TaskRunReturn.parent_name,
                JobSubmission.job_id,
            )
            .join_from(
                TaskRunReturn,
                JobSubmission,
                JobSubmission.task_id == TaskRunReturn.fork_task_id,
            )
            .where(
                in_arrays(
                    (TaskRunReturn.parent_org, TaskRunReturn.parent_name), orgs, names
                ),
                *graded,
            )
        )
        if shared_jobs is not None:
            version_jobs = version_jobs.outerjoin(
                shared_jobs, shared_jobs.c.job_id == JobSubmission.job_id
            )
            fork_jobs = fork_jobs.outerjoin(
                shared_jobs, shared_jobs.c.job_id == JobSubmission.job_id
            )
        arms += [version_jobs, fork_jobs]
    jobs = sa.union_all(*arms).cte(f"{cte_prefix}graded_jobs")
    if shared_jobs is not None:
        trial_visibility = sa.and_(
            trial_evidence_allowed(None),
            sa.or_(
                trial_visibility,
                Trial.job_id.in_(sa.select(shared_jobs.c.job_id)),
            ),
        )
    family = (jobs.c.org, jobs.c.name)
    runs = (
        sa.select(*family, sa.func.count(jobs.c.job_id).label("counted"))
        .group_by(*family)
        .subquery(f"{cte_prefix}graded_runs")
    )
    trials = (
        sa.select(*family, sa.func.count(Trial.trial_id).label("counted"))
        .join_from(jobs, Trial, Trial.job_id == jobs.c.job_id)
        .where(
            authoritative_trial(Trial),
            counted_trial(Trial),
            trial_visibility,
        )
        .group_by(*family)
        .subquery(f"{cte_prefix}graded_trials")
    )
    cols: list[Any] = (
        [sa.literal(viewer_id).label("viewer_id")] if viewer_id is not None else []
    )
    cols.extend(
        [
            runs.c.org,
            runs.c.name,
            runs.c.counted,
            sa.func.coalesce(trials.c.counted, 0),
        ]
    )
    return sa.select(*cols).outerjoin(
        trials,
        sa.and_(trials.c.org == runs.c.org, trials.c.name == runs.c.name),
    )


async def _graded_counts_for_clauses(
    session: AsyncSession,
    families: Sequence[tuple[str, str]],
    job_visibility: sa.ColumnElement[bool],
    trial_visibility: sa.ColumnElement[bool],
    *,
    shared_jobs: Any | None = None,
) -> dict[tuple[str, str], tuple[int, int]]:
    """Aggregate `(org, name) -> (run_count, graded_trial_count)` under explicit
    job and trial visibility clauses in one statement."""
    if not families:
        return {}
    # Its generic plan is slower than its custom plan, and `auto` moves it there from a
    # connection's sixth run (timings: okf/runbooks/cloud-sql-database-cutover.md).
    async with plan_as(session, "force_custom_plan"):
        rows = await session.execute(
            _graded_counts_select(
                families,
                job_visibility,
                trial_visibility,
                shared_jobs=shared_jobs,
            )
        )
    return {(org, name): (run, trial) for org, name, run, trial in rows.all()}


async def audience_graded_counts(
    session: AsyncSession,
    audience: Audience,
    families: Iterable[tuple[str, str]],
) -> dict[tuple[str, str], tuple[int, int]]:
    """Shared graded run and trial counts for an explicit audience (`public`,
    `signed_in`, or `evidence`), matching a baseline viewer of that audience."""
    ordered = sorted(set(families))
    if not ordered:
        return {}
    shared_jobs = None
    if audience == "public":
        job_clause = job_visible_to(None)
        trial_clause = public_task_trial_clause()
    elif audience == "signed_in":
        shared_jobs = _shared_job_ids(
            None, benchmark_id=sa.null(), families=ordered
        ).cte("shared_job_ids")
        job_clause = _public_task_runs()
        trial_clause = public_task_trial_clause()
    else:
        job_clause = AUDIENCES["evidence"]()
        trial_clause = trial_evidence_allowed(None)
    return await _graded_counts_for_clauses(
        session,
        ordered,
        job_clause,
        trial_clause,
        shared_jobs=shared_jobs,
    )


class _TaskFamily(Protocol):
    """Task family fields used by graded-count queries."""

    @property
    def org(self) -> str:
        """Return the task family's organization."""
        ...

    @property
    def name(self) -> str:
        """Return the task family's name."""
        ...


async def task_graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[_TaskFamily]
) -> dict[tuple[str, str], tuple[int, int]]:
    """Visible graded or imported runs and their counted trials per `org/name`, on
    any version or returned fork, in one statement; a family with no run is absent."""
    families = sorted({(task.org, task.name) for task in tasks})
    return await _graded_counts_for_clauses(
        session,
        families,
        job_visible_to(principal),
        trial_visible_to(principal) if principal else public_task_trial_clause(),
    )


async def all_audience_graded_counts(
    session: AsyncSession,
    families: Iterable[tuple[str, str]],
) -> tuple[
    dict[tuple[str, str], tuple[int, int]],
    dict[tuple[str, str], tuple[int, int]],
    dict[tuple[str, str], tuple[int, int]],
    dict[tuple[str, str], list[UUID]],
]:
    """Compute `public`, `signed_in`, and `evidence` counts plus all unpurged
    non-superseded candidate jobs (including private/owner-only) in one query."""
    ordered = sorted(set(families))
    if not ordered:
        return {}, {}, {}, {}
    orgs = text_array(org for org, _ in ordered)
    names = text_array(name for _, name in ordered)
    version = aliased(Task)
    raw_arms: list[sa.Select[Any]] = []
    for is_completed, rule in zip((True, False), listed_graded_rules(), strict=True):
        graded = (
            JobSubmission.kind == HARBOR_RUN_KIND,
            rule,
            JobSubmission.purged_at.is_(None),
        )
        raw_arms.append(
            sa.select(
                version.org.label("org"),
                version.name.label("name"),
                JobSubmission.job_id.label("job_id"),
                sa.literal(is_completed).label("is_completed"),
            )
            .join_from(version, JobSubmission, JobSubmission.task_id == version.task_id)
            .where(in_arrays((version.org, version.name), orgs, names), *graded)
        )
        raw_arms.append(
            sa.select(
                TaskRunReturn.parent_org.label("org"),
                TaskRunReturn.parent_name.label("name"),
                JobSubmission.job_id.label("job_id"),
                sa.literal(is_completed).label("is_completed"),
            )
            .join_from(
                TaskRunReturn,
                JobSubmission,
                JobSubmission.task_id == TaskRunReturn.fork_task_id,
            )
            .where(
                in_arrays(
                    (TaskRunReturn.parent_org, TaskRunReturn.parent_name), orgs, names
                ),
                *graded,
            )
        )
    raw_jobs = sa.union_all(*raw_arms).cte("audience_raw_jobs")
    raw_ids = sa.select(raw_jobs.c.job_id).distinct()
    superseded = superseded_among(raw_ids).cte("audience_superseded")
    shared = _shared_job_ids(
        None,
        benchmark_id=sa.null(),
        families=ordered,
        candidate_job_ids=raw_ids,
        only_candidates=True,
    ).cte("audience_shared_jobs")
    regraded = aliased(Trial, name="audience_regraded_trial")
    ev_allowed = job_evidence_allowed(None)
    is_shared = shared.c.job_id.is_not(None)
    is_public = sa.and_(
        raw_jobs.c.is_completed,
        visitor_task_clause(),
        ev_allowed,
        *_not_unreviewed_or_draft(),
    )
    is_signed_in = sa.and_(
        raw_jobs.c.is_completed,
        ev_allowed,
        sa.or_(_public_task_runs(), is_shared),
    )
    live_jobs = (
        sa.select(
            raw_jobs.c.org,
            raw_jobs.c.name,
            raw_jobs.c.job_id,
            is_public.label("is_public"),
            is_signed_in.label("is_signed_in"),
            ev_allowed.label("is_evidence"),
            is_shared.label("is_shared"),
        )
        .select_from(raw_jobs)
        .join(JobSubmission, JobSubmission.job_id == raw_jobs.c.job_id)
        .outerjoin(regraded, regraded.trial_id == JobSubmission.retry_of_trial_id)
        .outerjoin(shared, shared.c.job_id == raw_jobs.c.job_id)
        .where(
            sa.func.coalesce(regraded.job_id, JobSubmission.job_id).not_in(
                sa.select(superseded.c.job_id)
            )
        )
        .cte("audience_live_jobs")
    )
    trial_ev = trial_evidence_allowed(None)
    pub_trial = public_task_trial_clause()
    trials = (
        sa.select(
            Trial.job_id,
            sa.func.count(Trial.trial_id).label("total_trials"),
            sa.func.count(Trial.trial_id).filter(pub_trial).label("public_trials"),
            sa.func.count(Trial.trial_id)
            .filter(sa.and_(trial_ev, pub_trial))
            .label("signed_in_public_trials"),
            sa.func.count(Trial.trial_id).filter(trial_ev).label("evidence_trials"),
        )
        .where(
            Trial.job_id.in_(sa.select(live_jobs.c.job_id)),
            authoritative_trial(Trial),
            counted_trial(Trial),
        )
        .group_by(Trial.job_id)
        .subquery("audience_trial_counts")
    )
    signed_in_trials = sa.case(
        (live_jobs.c.is_shared, sa.func.coalesce(trials.c.evidence_trials, 0)),
        else_=sa.func.coalesce(trials.c.signed_in_public_trials, 0),
    )
    stmt = (
        sa.select(
            live_jobs.c.org,
            live_jobs.c.name,
            live_jobs.c.job_id,
            live_jobs.c.is_public,
            live_jobs.c.is_signed_in,
            live_jobs.c.is_evidence,
            sa.func.coalesce(trials.c.public_trials, 0),
            signed_in_trials,
            sa.func.coalesce(trials.c.evidence_trials, 0),
            sa.func.coalesce(trials.c.total_trials, 0),
        )
        .select_from(live_jobs)
        .outerjoin(trials, trials.c.job_id == live_jobs.c.job_id)
    )
    async with plan_as(session, "force_custom_plan"):
        rows = (await session.execute(stmt)).all()
    public: dict[tuple[str, str], tuple[int, int]] = {}
    signed_in: dict[tuple[str, str], tuple[int, int]] = {}
    evidence: dict[tuple[str, str], tuple[int, int]] = {}
    totals: dict[tuple[str, str], tuple[int, int]] = {}
    all_candidates: dict[tuple[str, str], list[UUID]] = {}
    for org, name, job_id, pub, si, ev, pub_t, si_t, ev_t, tot_t in rows:
        fam = (org, name)
        all_candidates.setdefault(fam, []).append(job_id)
        tr, tt = totals.get(fam, (0, 0))
        totals[fam] = (tr + 1, tt + int(tot_t or 0))
        if pub:
            r, t = public.get(fam, (0, 0))
            public[fam] = (r + 1, t + int(pub_t or 0))
        if si:
            r, t = signed_in.get(fam, (0, 0))
            signed_in[fam] = (r + 1, t + int(si_t or 0))
        if ev:
            r, t = evidence.get(fam, (0, 0))
            evidence[fam] = (r + 1, t + int(ev_t or 0))
    # Any family whose signed-in baseline already equals all unpurged graded jobs &
    # counted trials can produce zero viewer overrides (signed_in <= viewer <= total).
    override_candidates = {
        fam: jids
        for fam, jids in all_candidates.items()
        if signed_in.get(fam, (0, 0)) != totals.get(fam, (0, 0))
    }
    return public, signed_in, evidence, override_candidates


def _candidate_graded_counts_select(
    candidate_rows: Any,
    candidate_ids: Any,
    principal: Principal,
    *,
    viewer_id: str | None = None,
    cte_prefix: str = "",
) -> sa.Select[Any]:
    """Build viewer-scoped graded counts over pre-filtered *candidate_rows*, sharing
    one candidate-scoped `_shared_job_ids` CTE between job and trial visibility."""
    if principal.is_admin:
        job_clause = job_evidence_allowed(principal)
        trial_clause = trial_evidence_allowed(principal)
    else:
        cand_shared = _shared_job_ids(
            principal,
            candidate_job_ids=candidate_ids,
            only_candidates=True,
        ).cte(f"{cte_prefix}cand_shared")
        shared_ids = sa.select(cand_shared.c.job_id)
        job_clause = _job_visible_with(
            principal,
            job_evidence_allowed(principal),
            JobSubmission.job_id.in_(shared_ids),
            candidate_job_ids=candidate_ids,
        )
        trial_clause = _trial_readable_with(
            principal,
            trial_evidence_allowed(principal),
            Trial.job_id.in_(shared_ids),
            candidate_job_ids=candidate_ids,
        )
    jobs = (
        sa.select(
            candidate_rows.c.org,
            candidate_rows.c.name,
            candidate_rows.c.job_id,
        )
        .select_from(candidate_rows)
        .join(JobSubmission, JobSubmission.job_id == candidate_rows.c.job_id)
        .where(JobSubmission.purged_at.is_(None), job_clause)
        .cte(f"{cte_prefix}cand_graded_jobs")
    )
    family = (jobs.c.org, jobs.c.name)
    runs = (
        sa.select(*family, sa.func.count(jobs.c.job_id).label("counted"))
        .group_by(*family)
        .subquery(f"{cte_prefix}cand_graded_runs")
    )
    trials = (
        sa.select(*family, sa.func.count(Trial.trial_id).label("counted"))
        .join_from(jobs, Trial, Trial.job_id == jobs.c.job_id)
        .where(
            authoritative_trial(Trial),
            counted_trial(Trial),
            trial_clause,
        )
        .group_by(*family)
        .subquery(f"{cte_prefix}cand_graded_trials")
    )
    cols: list[Any] = (
        [sa.literal(viewer_id).label("viewer_id")] if viewer_id is not None else []
    )
    cols.extend(
        [
            runs.c.org,
            runs.c.name,
            runs.c.counted,
            sa.func.coalesce(trials.c.counted, 0),
        ]
    )
    return sa.select(*cols).outerjoin(
        trials,
        sa.and_(trials.c.org == runs.c.org, trials.c.name == runs.c.name),
    )


async def batch_task_graded_counts(
    session: AsyncSession,
    principals: Sequence[Principal],
    tasks: Iterable[_TaskFamily],
    *,
    candidate_jobs: Mapping[tuple[str, str], Sequence[UUID]] | None = None,
) -> dict[str, dict[tuple[str, str], tuple[int, int]]]:
    """Compute `task_graded_counts` for all *principals* in one database query."""
    families = sorted({(task.org, task.name) for task in tasks})
    out: dict[str, dict[tuple[str, str], tuple[int, int]]] = {
        p.user_id: {} for p in principals
    }
    if not families or not principals:
        return out
    if candidate_jobs is not None:
        pairs = [
            (org, name, job_id)
            for org, name in families
            for job_id in candidate_jobs.get((org, name), ())
        ]
        if not pairs:
            return out
        cand_rows = (
            sa.func.unnest(
                text_array(org for org, _, _ in pairs),
                text_array(name for _, name, _ in pairs),
                uuid_array(job_id for _, _, job_id in pairs),
            )
            .table_valued("org", "name", "job_id")
            .render_derived()
        )
        cand_cte = sa.select(cand_rows.c.org, cand_rows.c.name, cand_rows.c.job_id).cte(
            "batch_candidate_jobs"
        )
        cand_ids = sa.select(cand_cte.c.job_id).distinct()
        if len(principals) == 1:
            p = principals[0]
            stmt = _candidate_graded_counts_select(cand_cte, cand_ids, p)
            async with plan_as(session, "force_custom_plan"):
                rows = (await session.execute(stmt)).all()
            out[p.user_id] = {
                (org, name): (run_count, trial_count)
                for org, name, run_count, trial_count in rows
            }
            return out
        union_stmt = sa.union_all(
            *(
                _candidate_graded_counts_select(
                    cand_cte,
                    cand_ids,
                    p,
                    viewer_id=p.user_id,
                    cte_prefix=f"v{idx}_",
                )
                for idx, p in enumerate(principals)
            )
        )
        async with plan_as(session, "force_custom_plan"):
            rows = (await session.execute(union_stmt)).all()
        for viewer_id, org, name, run_count, trial_count in rows:
            out.setdefault(viewer_id, {})[(org, name)] = (run_count, trial_count)
        return out
    if len(principals) == 1:
        p = principals[0]
        out[p.user_id] = await _graded_counts_for_clauses(
            session, families, job_visible_to(p), trial_visible_to(p)
        )
        return out
    family_arrays = (
        text_array(org for org, _ in families),
        text_array(name for _, name in families),
    )
    fallback_stmt = sa.union_all(
        *(
            _graded_counts_select(
                families,
                job_visible_to(p),
                trial_visible_to(p),
                family_arrays=family_arrays,
                viewer_id=p.user_id,
                cte_prefix=f"v{idx}_",
            )
            for idx, p in enumerate(principals)
        )
    )
    async with plan_as(session, "force_custom_plan"):
        rows = (await session.execute(fallback_stmt)).all()
    for viewer_id, org, name, run_count, trial_count in rows:
        out.setdefault(viewer_id, {})[(org, name)] = (run_count, trial_count)
    return out


def withheld_runs(
    principal: Principal | None,
    keys: Sequence[str],
    live: Sequence[UUID],
    preference_keys: Sequence[str] = (),
) -> sa.Select:
    """Asked runs withheld until the pass: a refused run, a narrowed reward, or an
    unlocked preference whose source the reader can no longer read."""
    # Review finding (no production caller) shown invalid: stored REST pages call this
    # rule via run_list_reads.
    # Review finding (`keyed` used twice) shown invalid: both uses predate the lateral,
    # and this change added neither.
    keyed = (
        sa.exists()
        .where(
            RunListKey.job_id == RunListRow.job_id,
            RunListKey.key == sa.any_(text_array(keys)),
        )
        .correlate(RunListRow)
    )
    reached = sa.or_(keyed, RunListRow.job_id == sa.any_(uuid_array(live)))
    refused = sa.and_(keyed, job_visible_to(principal).is_not(True))
    asked = sa.select(RunListAsk.job_id).distinct().subquery("asked")
    # `limit(1)` keeps Postgres from pulling this lateral up into a filter that hashes
    # the rule over every trial. It reads `asked`, so a run's ask joins before it runs.
    rule = (
        sa.select(
            sa.and_(
                asked.c.job_id == RunListRow.job_id,
                sa.or_(
                    refused,
                    narrowed_row(),
                    stale_preference(principal, [*keys, *preference_keys], live),
                ),
            ).label("withheld")
        )
        .correlate(asked, RunListRow, JobSubmission)
        .limit(1)
        .lateral("withheld_rule")
    )
    return (
        sa.select(RunListRow.job_id)
        .select_from(asked)
        .join(RunListRow, RunListRow.job_id == asked.c.job_id)
        .join(JobSubmission, JobSubmission.job_id == RunListRow.job_id)
        .join(rule, sa.true())
        .where(reached, rule.c.withheld)
        .correlate(None)
    )


def stale_preference(
    principal: Principal | None, keys: Sequence[str], live: Sequence[UUID]
) -> sa.ColumnElement[bool]:
    """An unlocked preference part whose source the reader can no longer read."""
    part = aliased(RunListPart, name="preference_part")
    regrade = aliased(Trial, name="preference_regrade")
    # OFFSET 0 keeps each lookup tied to this part and regrade rather than scanning
    # every trial or grade when the planner has stale cardinality estimates.
    regrades = (
        sa.select(regrade.trial_id)
        .where(regrade.job_id == part.job_id)
        .correlate(part)
        .offset(0)
        .lateral("preference_regrades")
    )
    grades = (
        sa.select(TrialGrade.run_trial_id)
        .where(
            TrialGrade.grade_trial_id == regrades.c.trial_id,
            TrialGrade.run_trial_id != TrialGrade.grade_trial_id,
        )
        .correlate(regrades)
        .offset(0)
        .lateral("preference_grades")
    )
    held = [*keys, *(f"live:{job_id}" for job_id in live)]
    readable = trial_visible_to(principal) if principal else public_task_trial_clause()
    return sa.exists(
        sa.select(1)
        .select_from(part)
        .join(regrades, sa.true())
        .join(grades, sa.true())
        .join(Trial, Trial.trial_id == grades.c.run_trial_id)
        .where(
            part.job_id == RunListRow.job_id,
            part.has_preference.is_(True),
            part.key == sa.any_(text_array(held)),
            readable.is_not(True),
        )
        .correlate(RunListRow)
    )


def narrowed_row() -> sa.ColumnElement[bool]:
    """Whether the stored `RunListRow` shows any reader more than the live rule gives:
    a reward or a part's reward not all its readers read, or a hidden preference."""
    shown = sa.select(
        sa.cast(sa.func.jsonb_object_keys(RunListRow.row["trial_rewards"]), sa.Uuid)
    ).correlate(RunListRow)
    ran = aliased(JobSubmission, name="trial_job")
    purged = sa.exists().where(ran.job_id == Trial.job_id, ran.purged_at.is_not(None))
    # `run_list_rows._readers` is None, so the row holds the reward, only while this is.
    everyone_reads = sa.and_(public_task_trial_clause(), ~purged)
    # Review finding (`hidden_reward` needs `.correlate(RunListRow)`) shown invalid: it
    # names no `RunListRow` column, and `shown` correlates itself, so no FROM is added.
    hidden_reward = sa.exists().where(Trial.trial_id.in_(shown), ~everyone_reads)
    # A part's reward is stale once `run_list_rows._readers` drops its part: share and
    # evidence parts on an owner-only trial, share and submitter parts on a purge.
    part = aliased(RunListPart, name="held_part")
    held = sa.select(
        sa.cast(sa.func.jsonb_object_keys(part.body["trial_rewards"]), sa.Uuid)
    ).correlate(part)
    stale_part = (
        sa.exists()
        .where(
            part.job_id == RunListRow.job_id,
            Trial.trial_id.in_(held),
            sa.or_(
                sa.and_(part.part != "submitter_part", Trial.owner_only),
                sa.and_(part.part != "evidence_part", purged),
            ),
        )
        .correlate(RunListRow)
    )
    # A regrade's row holds its source run's preference while that trial is everyone's.
    regrade = aliased(Trial, name="regrade_trial")
    hidden_preference = (
        sa.exists()
        .where(
            regrade.job_id == RunListRow.job_id,
            TrialGrade.grade_trial_id == regrade.trial_id,
            TrialGrade.run_trial_id != regrade.trial_id,
            Trial.trial_id == TrialGrade.run_trial_id,
            RunListRow.row["human_preference"].as_string().is_not(None),
            ~everyone_reads,
        )
        .correlate(RunListRow)
    )
    return sa.or_(hidden_reward, stale_part, hidden_preference)
