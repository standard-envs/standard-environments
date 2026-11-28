"""Shared visibility predicate for persisted run jobs.

Kept separate from ``services.runs`` so dataset aggregates can use the exact
same audience rule without creating a runs <-> dataset_reads import cycle.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.plan_mode import plan_as
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunListAsk,
    RunListFloor,
    RunListHold,
    RunListKey,
    RunListPart,
    RunListRow,
    Task,
    TaskRunReturn,
    Trial,
    TrialGrade,
    User,
    ViewerKey,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkTask
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.benchmark_access import (
    benchmark_access,
    lineage_parent,
    private_group,
    same_task_step,
    shared_job,
    unapproved_group,
)
from ge_api.services.trial_policy import (
    authoritative_trial,
    completed_graded_run,
    counted_trial,
)
from ge_api.services.visibility import (
    job_evidence_allowed,
    public_task_trial_clause,
    ran_a_draft,
    returned_fork,
    trial_visible_to,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role

HARBOR_RUN_KIND = "harbor_run"
#: The run-list lock class: the pass, the hold triggers and every `viewer_keys` writer
#: take `(RUN_LIST_LOCK, 0)` before any `vk:` lock, so all of them keep one order.
RUN_LIST_LOCK = 1526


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


def _visitor_runs() -> sa.ColumnElement[bool]:
    """What a visitor sees: completed, graded, unpurged runs of a benchmark task or a
    returned fork, with no private evidence."""
    return sa.and_(
        _on_task(sa.or_(Task.visibility == TaskVisibility.BENCHMARK, returned_fork())),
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


def job_visible_to(
    principal: Principal | None, *, benchmark_id: Any | None = None
) -> sa.ColumnElement[bool]:
    """Jobs their audience reaches (`AUDIENCES`), their own, or shared with them through
    a benchmark, in the statement shape the hot count and list reads were tuned on."""
    if principal is None and benchmark_id is None:
        return _visitor_runs()
    evidence = job_evidence_allowed(principal)
    if principal is not None and principal.is_admin:
        return evidence
    shared = shared_job(principal, JobSubmission.job_id, benchmark_id=benchmark_id)
    if principal is None:
        # An identity-free benchmark reader opens shared or public-task jobs,
        # as `trial_readable_to` does for trials.
        return sa.and_(evidence, sa.or_(shared, _public_task_runs()))
    own = JobSubmission.submitted_by == principal.user_id
    return sa.and_(evidence, sa.or_(own, shared, _public_task_runs()))


def run_audience() -> sa.ColumnElement[str]:
    """The first audience in `AUDIENCES` the job reaches; NULL for private evidence."""
    return sa.case(
        *((build(), sa.literal(name)) for name, build in AUDIENCES.items()),
        else_=sa.null(),
    )


def run_lineage() -> sa.CTE:
    """Each job naming a parent and every job its lineage reaches (`lineage_parent`),
    with `changed` set once a step leaves the task, after which shares are live."""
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
            sa.false().label("changed"),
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
    return walk.union(
        sa.select(
            walk.c.root,
            parent.job_id,
            parent.task_id,
            parent.retry_of_job_id,
            parent.source_agent_job_id,
            parent.retry_of_trial_id,
            # IS NOT TRUE: a step to a task-less parent with no source trial is unknown,
            # and `shared_job` follows it only for a reader of the task, so it is live.
            sa.or_(walk.c.changed, step.is_not(True)),
        )
        .select_from(walk)
        .outerjoin(source_trial, source_trial.trial_id == walk.c.retry_of_trial_id)
        .join(parent, lineage_parent(walk.c, parent, source_trial))
    )


def run_audience_keys(lineage: sa.CTE | None = None) -> sa.CTE:
    """Every job's audience keys, one row each: `audience:<name>`, `user:<submitter>`,
    and `bench:<id>` (`bench_owner:<id>` for an unapproved group) per shared run."""
    # Review finding (pre-push, stored keys go stale) shown invalid: `store_runs` in
    # services/run_list_rows.py writes these keys to `run_list_keys`, and rewrites a
    # run's keys after any commit that changes a row or column its `ASK_TABLES` lists.
    walk = run_lineage() if lineage is None else lineage
    # A slot job on another task than its slot's gives no benchmark key: its live check
    # (`run_live_checks`) has `shared_job` ask each reader about that version.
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
    # The runs a job counts in: its own, and those its task-keeping lineage reaches.
    held_by = sa.union(
        sa.select(member.c.job_id.label("root"), member.c.group_id),
        sa.select(walk.c.root, member.c.group_id)
        .join(member, member.c.job_id == walk.c.job_id)
        .where(walk.c.changed.is_(False)),
    ).subquery("held_by")
    benchmark = sa.cast(RunGroup.custom_benchmark_id, sa.Text)
    reached = sa.select(
        JobSubmission.job_id, run_audience().label("audience")
    ).subquery()
    return sa.union(
        sa.select(
            reached.c.job_id,
            (sa.literal("audience:") + reached.c.audience).label("key"),
        ).where(reached.c.audience.is_not(None)),
        sa.select(
            JobSubmission.job_id,
            (sa.literal("user:") + JobSubmission.submitted_by).label("key"),
        ).where(JobSubmission.submitted_by.is_not(None)),
        # Shares reached through task-keeping steps; `run_live_checks` has the rest.
        sa.select(
            JobSubmission.job_id,
            sa.case(
                (unapproved_group(), sa.literal("bench_owner:") + benchmark),
                else_=sa.literal("bench:") + benchmark,
            ).label("key"),
        )
        .join(held_by, held_by.c.root == JobSubmission.job_id)
        .join(RunGroup, RunGroup.group_id == held_by.c.group_id)
        .where(
            RunGroup.custom_benchmark_id.is_not(None),
            ~private_group(),
            AUDIENCES["evidence"](),
        ),
    ).cte()


def run_live_checks(lineage: sa.CTE | None = None) -> sa.Select:
    """Jobs whose lineage leaves their task, where `shared_job` asks per reader whether
    they may read the task: their share is answered live, not by key."""
    walk = run_lineage() if lineage is None else lineage
    return sa.select(walk.c.root).where(walk.c.changed.is_(True)).distinct()


async def viewer_run_keys(
    session: AsyncSession,
    principal: Principal | None,
    *,
    include_filter_keys: bool = True,
    live: Iterable[UUID] | None = None,
) -> list[str]:
    """The keys *principal* holds: its audience and each narrower one, its own runs,
    live shares (*live*, when the caller read them), and benchmarks it reads or owns."""
    keys, readable_query, owned_query, live_query = _viewer_run_key_plan(
        principal, include_filter_keys=include_filter_keys
    )
    readable = (
        set(await session.scalars(readable_query))
        if readable_query is not None
        else set()
    )
    owned = (
        set(await session.scalars(owned_query)) if owned_query is not None else set()
    )
    if live is None:
        live = list(await session.scalars(live_query)) if live_query is not None else []
    return _assemble_viewer_run_keys(
        principal, keys, readable, owned, live, include_filter_keys
    )


def _viewer_run_key_plan(
    principal: Principal | None, *, include_filter_keys: bool
) -> tuple[list[str], sa.Select | None, sa.Select | None, sa.Select | None]:
    """The viewer-key inputs shared by async writers and the migration backfill."""
    # Review finding (pre-push, the list grows with published benchmarks) shown invalid:
    # a publication or archive rebuilds no run (runs plan §5.2), so it is a viewer key.
    # The test corpus publishes at most 1 of 4; the plan's M8 found 1 in production on
    # 2026-11-14 (under about 35 keys a viewer), not re-measured here.
    names = list(AUDIENCES)
    reach = names[: names.index(viewer_audience(principal)) + 1]
    keys = [f"audience:{name}" for name in reach]
    if principal is None:
        return keys, None, None, None
    keys.append(f"user:{principal.user_id}")
    if principal.is_admin and not include_filter_keys:
        return keys, None, None, None
    readable = sa.select(CustomBenchmark.benchmark_id).where(
        benchmark_access(principal)
    )
    if principal.is_admin:
        return keys, readable, None, None
    owned = sa.select(CustomBenchmark.benchmark_id).where(
        CustomBenchmark.owner_id == principal.user_id
    )
    live = sa.select(JobSubmission.job_id).where(
        live_shared_runs(principal, stored=True)
    )
    return keys, readable, owned, live


def _assemble_viewer_run_keys(
    principal: Principal | None,
    keys: list[str],
    readable: Iterable[UUID],
    owned: Iterable[UUID],
    live: Iterable[UUID],
    include_filter_keys: bool,
) -> list[str]:
    """Assemble one viewer's rows from the shared queries' results."""
    if principal is None:
        return keys
    readable_ids = set(readable)
    if include_filter_keys:
        keys += [f"cb:{benchmark}" for benchmark in sorted(readable_ids)]
    if principal.is_admin:
        return keys
    owned_ids = set(owned)
    keys += [f"bench_owner:{benchmark}" for benchmark in sorted(owned_ids)]
    keys += [f"bench:{benchmark}" for benchmark in sorted(owned_ids | readable_ids)]
    keys += [f"live:{job_id}" for job_id in sorted(live)]
    return keys


async def store_viewer_keys(
    session: AsyncSession, viewers: Iterable[str] | None = None
) -> None:
    """Make each viewer's `viewer_keys` rows `viewer_run_keys` (none once disabled),
    writing only the difference; *viewers* None is every account."""
    from ge_api.services.identity import DatabasePrincipalRepository

    # A pass or hold already holding it takes it again; a request waits for theirs.
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(RUN_LIST_LOCK, 0)))
    if viewers is None:
        viewers = await session.scalars(sa.select(User.user_id))
    # Locked in order, then read: a writer committing first is seen, not overwritten.
    for viewer in sorted(set(viewers)):
        await session.execute(
            sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(f"vk:{viewer}")))
        )
        principal = await DatabasePrincipalRepository.read_principal(session, viewer)
        want = set(await viewer_run_keys(session, principal)) if principal else set()
        held = set(
            await session.scalars(
                sa.select(ViewerKey.key).where(ViewerKey.viewer == viewer)
            )
        )
        if held - want:
            await session.execute(
                sa.delete(ViewerKey).where(
                    ViewerKey.viewer == viewer, ViewerKey.key.in_(held - want)
                )
            )
        if want - held:
            rows = [{"viewer": viewer, "key": key} for key in sorted(want - held)]
            await session.execute(
                insert(ViewerKey).values(rows).on_conflict_do_nothing()
            )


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
    principal: Principal,
    lineage: sa.CTE | None = None,
    *,
    stored: bool = False,
    reader: sa.ColumnElement[str] | None = None,
) -> sa.ColumnElement[bool]:
    """Live-checked jobs (`run_live_checks`, or the *stored* flag) that allow evidence
    and that `shared_job` lends *principal* (or *reader*): the clause no key answers."""
    candidates = stored_live_checks() if stored else run_live_checks(lineage)
    return sa.and_(
        JobSubmission.job_id.in_(candidates),
        AUDIENCES["evidence"](),
        shared_job(principal, JobSubmission.job_id, reader=reader),
    )


#: The role decisions of an account that is no operator, for the bulk `reader` form:
#: the SQL reads the `users` column, and a stray read of this empty id matches nobody.
_ANY_READER = Principal(user_id="", role=Role.LAB)


def live_pairs(jobs: sa.Select) -> sa.Select:
    """`(viewer, live:<job>)` for each run *jobs* selects that `live_shared_runs` lends
    an account that can sign in and is no operator, for every account in one query."""
    from ge_api.services.identity import can_sign_in

    key = sa.func.concat("live:", sa.cast(JobSubmission.job_id, sa.Text))
    return (
        sa.select(User.user_id.label("viewer"), key.label("key"))
        .select_from(User)
        .join(JobSubmission, JobSubmission.job_id.in_(jobs))
        .where(
            can_sign_in(),
            User.role.not_in(ADMIN_ROLES),
            live_shared_runs(_ANY_READER, stored=True, reader=User.user_id.expression),
        )
    )


def live_runs_reaching(
    tasks: sa.Select | sa.CompoundSelect | None = None,
    groups: sa.Select | None = None,
) -> sa.Select:
    """The stored live runs whose lineage holds a task *tasks* selects or a job in a run
    *groups* selects: the runs whose `live:` pairs a change to those can move."""
    walk = run_lineage()
    reached = []
    if tasks is not None:
        reached.append(walk.c.task_id.in_(tasks))
    if groups is not None:
        reached.append(walk.c.job_id.in_(_jobs_of(groups)))
    return (
        sa.select(walk.c.root)
        .where(walk.c.root.in_(stored_live_checks()), sa.or_(sa.false(), *reached))
        .distinct()
    )


def _jobs_of(groups: sa.Select) -> sa.CompoundSelect:
    """The jobs the runs *groups* selects launched or hold as replacements."""
    return sa.union(
        sa.select(RunGroupJob.job_id).where(RunGroupJob.group_id.in_(groups)),
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.group_id.in_(groups)
        ),
    )


def benchmark_live_runs(benchmark_id: UUID) -> sa.Select:
    """The stored live runs a benchmark can lend: those reaching a job of its runs, and
    those crossing a member, which `shared_task` and `public_member` read."""
    return live_runs_reaching(
        tasks=sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id
        ),
        groups=sa.select(RunGroup.group_id).where(
            RunGroup.custom_benchmark_id == benchmark_id
        ),
    )


def task_live_runs(task_ids: Iterable[UUID]) -> sa.Select:
    """The stored live runs crossing these tasks or a fork returned to one, whose read
    `returned_fork` takes from its parent's visibility."""
    named = listed_ids(task_ids)
    returned = sa.select(TaskRunReturn.fork_task_id).where(
        TaskRunReturn.parent_task_id.in_(named)
    )
    return live_runs_reaching(tasks=sa.union(named, returned))


def listed_ids(ids: Iterable[UUID]) -> sa.Select:
    """*ids* as a one-column select, rows since deleted included, so a pair write also
    drops the `live:` rows of a run that is gone."""
    return sa.select(sa.func.unnest(uuid_array(sorted(ids))).label("id"))


def _benchmark_families(
    benchmark_id: UUID,
) -> list[tuple[str, sa.ColumnElement[bool]]]:
    """Each benchmark key and who holds it, as `_assemble_viewer_run_keys` gives it:
    operators every `cb:`, others what `benchmark_access` reads, owners their own."""
    operator = User.role.in_(ADMIN_ROLES)
    reads = benchmark_access(_ANY_READER, reader=User.user_id.expression)
    return [
        (f"cb:{benchmark_id}", sa.or_(operator, reads)),
        (f"bench:{benchmark_id}", sa.and_(~operator, reads)),
        (
            f"bench_owner:{benchmark_id}",
            sa.and_(~operator, CustomBenchmark.owner_id == User.user_id),
        ),
    ]


def benchmark_pairs(benchmark_id: UUID) -> sa.CompoundSelect:
    """`(viewer, key)` for the benchmark's `cb:`, `bench:` and `bench_owner:` keys, for
    every account that can sign in; none once the benchmark row is gone."""
    from ge_api.services.identity import can_sign_in

    return sa.union_all(
        *(
            sa.select(User.user_id.label("viewer"), sa.literal(key).label("key"))
            .select_from(User)
            .join(CustomBenchmark, CustomBenchmark.benchmark_id == benchmark_id)
            .where(can_sign_in(), holds)
            for key, holds in _benchmark_families(benchmark_id)
        )
    )


async def _store_pairs(
    session: AsyncSession,
    keys: sa.Select | Sequence[str],
    want: sa.Select | sa.CompoundSelect,
) -> None:
    """Make the `viewer_keys` rows holding one of *keys* equal *want*, in two set-based
    statements, under the run-list lock."""
    # Every `viewer_keys` writer takes this first, so none commits between the reads
    # below and these writes, and no `vk:` lock is needed here.
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(RUN_LIST_LOCK, 0)))
    await session.execute(
        sa.delete(ViewerKey).where(
            ViewerKey.key.in_(keys),
            sa.tuple_(ViewerKey.viewer, ViewerKey.key).not_in(want),
        )
    )
    await session.execute(
        insert(ViewerKey).from_select(["viewer", "key"], want).on_conflict_do_nothing()
    )


async def store_live_pairs(session: AsyncSession, jobs: sa.Select) -> None:
    """Make the `live:` rows of the runs *jobs* selects equal `live_pairs`; a run no
    longer live loses every holder."""
    listed = jobs.subquery()
    held = sa.select(sa.func.concat("live:", sa.cast(listed.c[0], sa.Text)))
    await _store_pairs(session, held, live_pairs(jobs))


async def store_benchmark_keys(session: AsyncSession, benchmark_id: UUID) -> None:
    """Make every account's `cb:`, `bench:` and `bench_owner:` rows for the benchmark
    equal `benchmark_pairs`, after a publication change or the row's delete."""
    keys = [key for key, _holds in _benchmark_families(benchmark_id)]
    await _store_pairs(session, keys, benchmark_pairs(benchmark_id))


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


def counted_trials(builder: Principal | None) -> sa.ColumnElement[bool]:
    """The trials a board built as *builder* counts: those it may read, or the community
    pool's (`public_task_trial_clause`) for a public board (None)."""
    if builder is None:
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


async def graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[Task]
) -> dict[tuple[str, str], tuple[int, int]]:
    """`run_list_reads.graded_counts`, the one entry the counting reads call."""
    # Review finding (a module above both, or one import edge fewer) shown invalid:
    # `run_list_rows` reaches `dataset_reads` by 10 import paths and `custom_benchmarks`
    # by 4, and `run_list_reads` imports it: import here.
    from ge_api.services.run_list_reads import graded_counts as stored

    return await stored(session, principal, tasks)


async def task_graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[Task]
) -> dict[tuple[str, str], tuple[int, int]]:
    """Visible completed graded runs and their authoritative trials per `org/name`, on
    any version or returned fork, in one statement; a family with no run is absent."""
    families = sorted({(task.org, task.name) for task in tasks})
    if not families:
        return {}
    version = aliased(Task)
    graded = (
        JobSubmission.kind == HARBOR_RUN_KIND,
        completed_graded_run(),
        JobSubmission.purged_at.is_(None),
        job_visible_to(principal),
        ~replaced_by_retry(),
    )
    jobs = sa.union_all(
        sa.select(version.org, version.name, JobSubmission.job_id)
        .join_from(version, JobSubmission, JobSubmission.task_id == version.task_id)
        .where(sa.tuple_(version.org, version.name).in_(families), *graded),
        sa.select(
            TaskRunReturn.parent_org, TaskRunReturn.parent_name, JobSubmission.job_id
        )
        .join_from(
            TaskRunReturn,
            JobSubmission,
            JobSubmission.task_id == TaskRunReturn.fork_task_id,
        )
        .where(
            sa.tuple_(TaskRunReturn.parent_org, TaskRunReturn.parent_name).in_(
                families
            ),
            *graded,
        ),
    ).cte("graded_jobs")
    family = (jobs.c.org, jobs.c.name)
    runs = (
        sa.select(*family, sa.func.count(jobs.c.job_id).label("counted"))
        .group_by(*family)
        .subquery("graded_runs")
    )
    trials = (
        sa.select(*family, sa.func.count(Trial.trial_id).label("counted"))
        .join_from(jobs, Trial, Trial.job_id == jobs.c.job_id)
        .where(
            authoritative_trial(Trial),
            counted_trial(Trial),
            trial_visible_to(principal) if principal else public_task_trial_clause(),
        )
        .group_by(*family)
        .subquery("graded_trials")
    )
    # Its generic plan is slower than its custom plan, and `auto` moves it there from a
    # connection's sixth run (timings: okf/runbooks/cloud-sql-database-cutover.md).
    async with plan_as(session, "force_custom_plan"):
        rows = await session.execute(
            sa.select(
                runs.c.org,
                runs.c.name,
                runs.c.counted,
                sa.func.coalesce(trials.c.counted, 0),
            ).outerjoin(
                trials,
                sa.and_(trials.c.org == runs.c.org, trials.c.name == runs.c.name),
            )
        )
    return {(org, name): (run, trial) for org, name, run, trial in rows.all()}


def withheld_runs(
    principal: Principal | None,
    keys: Sequence[str],
    live: Sequence[UUID],
    preference_keys: Sequence[str] = (),
) -> sa.Select:
    """Asked or held runs withheld until the pass: a hold, a refused run, a narrowed
    reward, or an unlocked preference whose source the reader can no longer read."""
    # Review finding (no production caller) shown invalid: Zero's authorization and
    # stored REST pages both call this rule via readable_run_lists and run_list_reads.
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
    held_keyed = (
        sa.exists()
        .where(
            RunListHold.job_id == RunListRow.job_id,
            RunListHold.keys.op("&&")(text_array(keys)),
        )
        .correlate(RunListRow)
    )
    keyed_or_held = sa.or_(keyed, held_keyed)
    reached = sa.or_(keyed_or_held, RunListRow.job_id == sa.any_(uuid_array(live)))
    held = has_run_hold(RunListRow.job_id)
    refused = sa.and_(keyed_or_held, job_visible_to(principal).is_not(True))
    asked = sa.union(
        sa.select(RunListAsk.job_id), sa.select(RunListHold.job_id)
    ).subquery("asked")
    # `limit(1)` keeps Postgres from pulling this lateral up into a filter that hashes
    # the rule over every trial. It reads `asked`, so a run's ask joins before it runs.
    rule = (
        sa.select(
            sa.and_(
                asked.c.job_id == RunListRow.job_id,
                sa.or_(
                    held,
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


def has_run_hold(job_id: Any) -> sa.ColumnElement[bool]:
    """Whether a run is held out of every page until its access pass finishes."""
    return sa.exists().where(RunListHold.job_id == job_id).correlate_except(RunListHold)


def run_floors(keys: Sequence[str], live: Sequence[UUID]) -> sa.Select:
    """Each run whose old row a holder of *keys* or a reader of *live* shares read, and
    the time of the last pass that narrowed it (`RunListFloor`)."""
    # Review finding (a later key holder learns old run ids) stands as accepted: an id
    # is opaque and opens nothing, as `run_withheld` already sends unreadable ids, and
    # every by-id read re-checks the live rule; tracking past holders buys nothing.
    return (
        sa.select(RunListFloor.job_id, sa.func.max(RunListFloor.floor_at))
        .where(
            sa.or_(
                RunListFloor.key == sa.any_(text_array(keys)),
                RunListFloor.job_id == sa.any_(uuid_array(live)),
            )
        )
        .group_by(RunListFloor.job_id)
        .order_by(RunListFloor.job_id)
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
