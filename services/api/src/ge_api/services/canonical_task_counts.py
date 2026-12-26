"""Stored per-task run/graded counts and readiness for Zero benchmark Tasks pages,
on canonical and custom benchmark member rows alike."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CanonicalDatasetTaskMember,
    CanonicalTaskViewerCount,
    CustomBenchmark,
    CustomBenchmarkTaskMember,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTask,
    ScoreRefreshQueue,
    Task,
    TaskKey,
    TaskRunReturn,
    TaskShare,
    Trial,
    User,
)
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmarkShare,
    CustomBenchmarkTask,
)
from ge_api.db.tables.identity import OrganizationMember
from ge_api.services.benchmark_access import (
    lineage_parent,
    organization_runs,
    same_task_step,
)
from ge_api.services.organization_access import shared_organization
from ge_api.services.run_admission import run_readiness
from ge_api.services.run_visibility import (
    AUDIENCES,
    EVIDENCE_KEY,
    HARBOR_RUN_KIND,
    all_audience_graded_counts,
    batch_task_graded_counts,
    run_family,
)
from ge_api.services.startup_reconcile import run_startup_reconcile_pass
from ge_core.ports.identity import ADMIN_ROLES, Principal

Family = tuple[str, str]
CountPair = tuple[int, int]
type Member = CanonicalDatasetTaskMember | CustomBenchmarkTaskMember
type MemberModel = type[CanonicalDatasetTaskMember] | type[CustomBenchmarkTaskMember]


@dataclass(frozen=True)
class _MemberTable:
    """A member table: its model, the id its rows lock by before `ordinal`, and whether
    its projection locks the task's operator key row before writing a row."""

    model: MemberModel
    owner: InstrumentedAttribute[UUID]
    key_first: bool


#: The tables whose rows carry their family's counts and task's readiness, in the order
#: a transaction locks them (`refresh_custom_benchmark_member_tasks` locks keys first).
MEMBER_TABLES = (
    _MemberTable(
        CanonicalDatasetTaskMember, CanonicalDatasetTaskMember.dataset_id, False
    ),
    _MemberTable(
        CustomBenchmarkTaskMember, CustomBenchmarkTaskMember.benchmark_id, True
    ),
)
#: Custom families repaired per startup transaction: on 2026-12-04 production read the
#: signed-in counts of 10 families in 2.4 s and of one 362-family benchmark in 120 s.
CUSTOM_REPAIR_FAMILIES = 10


@dataclass(frozen=True)
class _FamilyRef:
    """Lightweight `(org, name)` carrier for `task_graded_counts`."""

    org: str
    name: str


async def _resolve_target_families(
    session: AsyncSession,
    *,
    families: Iterable[Family] = (),
    task_ids: Iterable[UUID] = (),
    dataset_ids: Iterable[UUID] = (),
    run_job_ids: Iterable[UUID] = (),
) -> list[Family]:
    """Resolve affected canonical `(org, name)` families, expanding returned forks."""
    return await _member_families(
        session,
        await _expand_families(
            session,
            families=families,
            task_ids=task_ids,
            dataset_ids=dataset_ids,
            run_job_ids=run_job_ids,
        ),
    )


async def _expand_families(
    session: AsyncSession,
    *,
    families: Iterable[Family] = (),
    task_ids: Iterable[UUID] = (),
    dataset_ids: Iterable[UUID] = (),
    run_job_ids: Iterable[UUID] = (),
) -> list[Family]:
    """The families these name, with returned forks' parents and children, whether or
    not they hold member rows yet."""
    seed: set[Family] = set(families)
    task_list = sorted(set(task_ids))
    if task_list:
        rows = await session.execute(
            sa.select(Task.org, Task.name)
            .where(Task.task_id == sa.any_(uuid_array(task_list)))
            .distinct()
        )
        seed.update((org, name) for org, name in rows.all())

    dataset_list = sorted(set(dataset_ids))
    if dataset_list:
        member_rows = await session.execute(
            sa.select(CanonicalDatasetTaskMember.org, CanonicalDatasetTaskMember.name)
            .where(
                CanonicalDatasetTaskMember.dataset_id
                == sa.any_(uuid_array(dataset_list))
            )
            .distinct()
        )
        seed.update((org, name) for org, name in member_rows.all())
        task_rows = await session.execute(
            sa.select(Task.org, Task.name)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == sa.any_(uuid_array(dataset_list)))
            .distinct()
        )
        seed.update((org, name) for org, name in task_rows.all())

    run_job_list = sorted(set(run_job_ids))
    if run_job_list:
        target_runs = (
            sa.select(RunGroupAttemptExecution.group_id)
            .where(RunGroupAttemptExecution.job_id == sa.any_(uuid_array(run_job_list)))
            .distinct()
        )
        run_fam_rows = await session.execute(
            sa.select(Task.org, Task.name)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.task_id == Task.task_id,
            )
            .where(RunGroupAttemptExecution.group_id.in_(target_runs))
            .distinct()
        )
        seed.update((org, name) for org, name in run_fam_rows.all())

    if not seed:
        return []

    ordered = sorted(seed)
    orgs = text_array(org for org, _ in ordered)
    names = text_array(name for _, name in ordered)
    fork = sa.orm.aliased(Task)
    expanded: set[Family] = set(ordered)

    via_fork = await session.execute(
        sa.select(TaskRunReturn.parent_org, TaskRunReturn.parent_name)
        .join(fork, fork.task_id == TaskRunReturn.fork_task_id)
        .where(in_arrays((fork.org, fork.name), orgs, names))
        .distinct()
    )
    expanded.update((org, name) for org, name in via_fork.all())

    via_child = await session.execute(
        sa.select(fork.org, fork.name)
        .join(TaskRunReturn, TaskRunReturn.fork_task_id == fork.task_id)
        .where(
            in_arrays(
                (TaskRunReturn.parent_org, TaskRunReturn.parent_name), orgs, names
            )
        )
        .distinct()
    )
    expanded.update((org, name) for org, name in via_child.all())
    return sorted(expanded)


async def publication_trial_families(
    session: AsyncSession, digests: Sequence[str]
) -> tuple[set[Family], set[Family]]:
    """Return the families the membership trigger queues and those their runs lock."""
    if not digests:
        return set(), set()
    # Match canonical_dataset_tasks.score_refresh_insert (20261028_reward_is_a_mean).
    # The queue itself cannot show these trials until after membership insertion.
    # A deleted root can still have forks when ingest restores it.
    tree = sa.select(sa.func.unnest(text_array(digests)).label("digest")).cte(
        "tree", recursive=True
    )
    tree = tree.union(
        sa.select(Task.digest).join(tree, Task.forked_from_digest == tree.c.digest)
    )
    rows = (
        await session.execute(
            sa.select(Task.org, Task.name, Trial.job_id)
            .join(tree, Task.digest == tree.c.digest)
            .join(Trial, Trial.task_id == Task.task_id)
            .distinct()
        )
    ).all()
    queued = {(org, name) for org, name, _ in rows}
    jobs = {job for _, _, job in rows if job is not None}
    return queued, set(await _expand_families(session, run_job_ids=jobs))


async def _member_families(
    session: AsyncSession, expanded: Sequence[Family]
) -> list[Family]:
    """The *expanded* families with a row in either member table."""
    if not expanded:
        return []
    # Review (defer custom-only families on every request path) does not hold: a score
    # change counts its families inline at the per-family cost canonical families pay
    # there; only an account's refresh, which changes no count, defers them.
    exp_ordered = sorted(expanded)
    exp_orgs = text_array(org for org, _ in exp_ordered)
    exp_names = text_array(name for _, name in exp_ordered)
    member_rows = await session.execute(
        sa.union(
            *(
                sa.select(table.model.org, table.model.name).where(
                    in_arrays((table.model.org, table.model.name), exp_orgs, exp_names)
                )
                for table in MEMBER_TABLES
            )
        )
    )
    return sorted({(org, name) for org, name in member_rows.all()})


def _family_rows(families: Sequence[Family]) -> Callable[[MemberModel], Any]:
    """Pick each member table's rows of *families*."""
    orgs = text_array(org for org, _ in families)
    names = text_array(name for _, name in families)
    return lambda model: in_arrays((model.org, model.name), orgs, names)


async def _lock_member_rows(
    session: AsyncSession,
    pick: Callable[[MemberModel], Any],
    *,
    load: bool = True,
    key_tasks: Sequence[UUID] = (),
) -> list[Member]:
    """Lock the member rows *pick* chooses, table by table, loading them when *load*; a
    custom row's task key (and each of *key_tasks*') goes first, as the projection's."""
    # The order every member lock takes (`lock_order.py`): canonical rows, task keys,
    # custom rows; a writer takes them all once, before it writes (`lock_task_writes`).
    locked: list[Member] = []
    for table in MEMBER_TABLES:
        model = table.model
        if table.key_first:
            keyed: sa.ColumnElement[bool] = TaskKey.task_id.in_(
                sa.select(model.task_id).where(pick(model))
            )
            if key_tasks:
                keyed = sa.or_(keyed, TaskKey.task_id == sa.any_(uuid_array(key_tasks)))
            await session.execute(
                sa.select(TaskKey.task_id)
                .where(TaskKey.key == EVIDENCE_KEY, keyed)
                .order_by(TaskKey.task_id.asc())
                .with_for_update()
            )
        columns = (model,) if load else (table.owner, model.ordinal)
        rows = (
            sa.select(*columns)
            .where(pick(model))
            .order_by(table.owner.asc(), model.ordinal.asc())
            .with_for_update()
        )
        if load:
            locked.extend((await session.scalars(rows)).all())
        else:
            await session.execute(rows)
    return locked


def _family_task_ids_select(
    families: Sequence[Family],
) -> sa.CompoundSelect[tuple[UUID]]:
    """Select all task IDs belonging directly or via returned fork to *families*."""
    orgs = text_array(org for org, _ in families)
    names = text_array(name for _, name in families)
    direct = sa.select(Task.task_id).where(
        in_arrays((Task.org, Task.name), orgs, names)
    )
    returned = sa.select(TaskRunReturn.fork_task_id).where(
        in_arrays((TaskRunReturn.parent_org, TaskRunReturn.parent_name), orgs, names)
    )
    return sa.union(direct, returned)


def _member_run_tasks(*columns: Any) -> sa.Select[Any]:
    """*columns* for each shared organization's members and each of its tasks that a
    retry or regrade moved a run onto, since membership lets them read that run."""
    run, parent = sa.orm.aliased(JobSubmission), sa.orm.aliased(JobSubmission)
    source = sa.orm.aliased(Trial)
    return (
        sa.select(*columns)
        .select_from(OrganizationMember)
        .join(Task, Task.organization_id == OrganizationMember.organization_id)
        .join(run, run.task_id == Task.task_id)
        .outerjoin(source, source.trial_id == run.retry_of_trial_id)
        .join(parent, lineage_parent(run, parent, source))
        .where(
            shared_organization(Task.organization_id),
            ~same_task_step(run, parent, source),
        )
    )


def _opened_run_tasks(*columns: Any, candidate_job_ids: Any = None) -> sa.Select[Any]:
    """*columns* for each shared organization's members and the task of each run that
    membership opens to them and the signed-in count leaves out."""
    runs = organization_runs(
        shared_organization, candidate_job_ids=candidate_job_ids
    ).subquery("opened")
    return (
        sa.select(*columns)
        .select_from(OrganizationMember)
        .join(runs, runs.c.organization_id == OrganizationMember.organization_id)
        .join(JobSubmission, JobSubmission.job_id == runs.c.job_id)
        .join(Task, Task.task_id == JobSubmission.task_id)
        .where(~AUDIENCES["signed_in"]())
    )


async def _candidate_user_ids(
    session: AsyncSession, families: Sequence[Family]
) -> set[str]:
    """Return every user who owns/authors/shares a non-baseline run, trial, or
    canonical task on *families*, or currently holds an override row for *families*."""
    orgs = text_array(org for org, _ in families)
    names = text_array(name for _, name in families)
    family_tasks = _family_task_ids_select(families).cte("family_task_ids")
    family_tids = sa.select(family_tasks.c.task_id)

    non_public_submitters = sa.select(
        JobSubmission.submitted_by.label("user_id")
    ).where(
        JobSubmission.kind == HARBOR_RUN_KIND,
        JobSubmission.task_id.in_(family_tids),
        JobSubmission.submitted_by.is_not(None),
        ~AUDIENCES["signed_in"](),
    )
    owner_only_trial_submitters = sa.select(Trial.submitted_by.label("user_id")).where(
        Trial.task_id.in_(family_tids),
        Trial.submitted_by.is_not(None),
        Trial.owner_only.is_(True),
    )
    parent_trial = sa.orm.aliased(Trial)
    regraded_owners = (
        sa.select(parent_trial.submitted_by.label("user_id"))
        .join(JobSubmission, JobSubmission.retry_of_trial_id == parent_trial.trial_id)
        .where(
            JobSubmission.adds_grade.is_(True),
            JobSubmission.task_id.in_(family_tids),
            parent_trial.submitted_by.is_not(None),
        )
    )
    task_sharees = sa.select(TaskShare.user_id.label("user_id")).where(
        TaskShare.task_id.in_(family_tids)
    )
    task_authors = sa.select(Task.contributor_id.label("user_id")).where(
        Task.task_id.in_(family_tids),
        Task.contributor_id.is_not(None),
    )

    family_benchmarks = _benchmark_task_edges(task_ids=family_tids).subquery(
        "family_benchmark_ids"
    )
    benchmark_owners = sa.select(CustomBenchmark.owner_id.label("user_id")).where(
        CustomBenchmark.benchmark_id.in_(sa.select(family_benchmarks.c.benchmark_id))
    )
    benchmark_sharees = sa.select(CustomBenchmarkShare.user_id.label("user_id")).where(
        CustomBenchmarkShare.benchmark_id.in_(
            sa.select(family_benchmarks.c.benchmark_id)
        )
    )
    members = _member_run_tasks(OrganizationMember.user_id).where(
        Task.task_id.in_(family_tids)
    )
    teammates = _opened_run_tasks(
        OrganizationMember.user_id,
        candidate_job_ids=sa.select(JobSubmission.job_id).where(
            JobSubmission.task_id.in_(family_tids)
        ),
    )
    existing_overrides = sa.select(
        sa.func.substr(CanonicalTaskViewerCount.key, 6).label("user_id")
    ).where(
        CanonicalTaskViewerCount.key.like("user:%"),
        in_arrays(
            (CanonicalTaskViewerCount.task_org, CanonicalTaskViewerCount.task_name),
            orgs,
            names,
        ),
    )
    rows = await session.scalars(
        sa.union(
            non_public_submitters,
            owner_only_trial_submitters,
            regraded_owners,
            task_sharees,
            task_authors,
            benchmark_owners,
            benchmark_sharees,
            members,
            teammates,
            existing_overrides,
        )
    )
    return {uid for uid in rows.all() if uid}


def _readiness_payload(read: Any) -> dict[str, Any]:
    """Serialize RunReadinessRead to JSONB shape."""
    return {
        "runnable": bool(read.runnable),
        "admission": str(getattr(read.admission, "value", read.admission)),
        "reason": read.reason,
    }


async def _update_member_rows(
    session: AsyncSession,
    members: Sequence[Member],
    signed_in_counts: dict[Family, CountPair],
    public_counts: dict[Family, CountPair],
    readiness_by_task: dict[UUID, dict[str, Any]] | None,
) -> int:
    """Apply changed shared count and readiness values onto locked member rows."""
    changed = 0
    for member in members:
        fam = (member.org, member.name)
        si_runs, si_trials = signed_in_counts.get(fam, (0, 0))
        pub_runs, pub_trials = public_counts.get(fam, (0, 0))
        next_readiness = (
            readiness_by_task.get(member.task_id)
            if readiness_by_task is not None
            else member.run_readiness
        )
        if (
            member.signed_in_run_count == si_runs
            and member.signed_in_graded_trial_count == si_trials
            and member.public_run_count == pub_runs
            and member.public_graded_trial_count == pub_trials
            and member.run_readiness == next_readiness
        ):
            continue
        member.signed_in_run_count = si_runs
        member.signed_in_graded_trial_count = si_trials
        member.public_run_count = pub_runs
        member.public_graded_trial_count = pub_trials
        if readiness_by_task is not None:
            member.run_readiness = next_readiness
        changed += 1
    return changed


async def _viewer_access_signatures(
    session: AsyncSession, user_rows: Sequence[tuple[str, Any]]
) -> dict[str, tuple[Any, ...]]:
    """Map active users to visibility-equivalence keys to coalesce shared counts."""
    uids = text_array(sorted(uid for uid, _ in user_rows))
    own_jobs = (
        sa.select(
            sa.literal("own").label("kind"),
            JobSubmission.submitted_by.label("uid"),
            sa.literal("").label("ref"),
        )
        .where(JobSubmission.submitted_by == sa.any_(uids))
        .distinct()
    )
    own_trials = (
        sa.select(
            sa.literal("own").label("kind"),
            Trial.submitted_by.label("uid"),
            sa.literal("").label("ref"),
        )
        .where(Trial.submitted_by == sa.any_(uids))
        .distinct()
    )
    authored_tasks = (
        sa.select(
            sa.literal("own").label("kind"),
            Task.contributor_id.label("uid"),
            sa.literal("").label("ref"),
        )
        .where(Task.contributor_id == sa.any_(uids))
        .distinct()
    )
    task_shares = sa.select(
        sa.literal("task").label("kind"),
        TaskShare.user_id.label("uid"),
        sa.cast(TaskShare.task_id, sa.Text).label("ref"),
    ).where(TaskShare.user_id == sa.any_(uids))
    bm_own = sa.select(
        sa.literal("bm_own").label("kind"),
        CustomBenchmark.owner_id.label("uid"),
        sa.cast(CustomBenchmark.benchmark_id, sa.Text).label("ref"),
    ).where(CustomBenchmark.owner_id == sa.any_(uids))
    bm_share = sa.select(
        sa.literal("bm_share").label("kind"),
        CustomBenchmarkShare.user_id.label("uid"),
        sa.cast(CustomBenchmarkShare.benchmark_id, sa.Text).label("ref"),
    ).where(CustomBenchmarkShare.user_id == sa.any_(uids))
    member = sa.select(
        sa.literal("member").label("kind"),
        OrganizationMember.user_id.label("uid"),
        sa.cast(OrganizationMember.organization_id, sa.Text).label("ref"),
    ).where(
        OrganizationMember.user_id == sa.any_(uids),
        shared_organization(OrganizationMember.organization_id),
    )
    grant_rows: Sequence[Any] = (
        await session.execute(
            sa.union_all(
                own_jobs,
                own_trials,
                authored_tasks,
                task_shares,
                bm_own,
                bm_share,
                member,
            )
        )
    ).all()
    by_user: dict[str, dict[str, set[str]]] = {}
    for kind, uid, ref in grant_rows:
        if uid is not None:
            by_user.setdefault(uid, {}).setdefault(kind, set()).add(ref)
    sigs: dict[str, tuple[Any, ...]] = {}
    for uid, role in user_rows:
        info = by_user.get(uid, {})
        is_admin = role in ADMIN_ROLES
        own_key = uid if info.get("own") else ""
        sigs[uid] = (
            is_admin,
            own_key,
            tuple(sorted(info.get("task", ()))),
            tuple(sorted(info.get("bm_own", ()))),
            tuple(sorted(info.get("bm_share", ()))),
            tuple(sorted(info.get("member", ()))),
        )
    return sigs


async def _reconcile_viewer_overrides(
    session: AsyncSession,
    families: Sequence[Family],
    signed_in_counts: dict[Family, CountPair],
    evidence_counts: dict[Family, CountPair],
    *,
    user_ids: Iterable[str] | None = None,
    candidate_jobs: Mapping[Family, Sequence[UUID]] | None = None,
) -> int:
    """Recompute and reconcile `canonical_task_viewer_counts` for *families*."""
    orgs = text_array(org for org, _ in families)
    names = text_array(name for _, name in families)
    scoped_users = None if user_ids is None else sorted(set(user_ids))

    existing_stmt = (
        sa.select(CanonicalTaskViewerCount)
        .where(
            in_arrays(
                (CanonicalTaskViewerCount.task_org, CanonicalTaskViewerCount.task_name),
                orgs,
                names,
            )
        )
        .order_by(
            CanonicalTaskViewerCount.key.asc(),
            CanonicalTaskViewerCount.task_org.asc(),
            CanonicalTaskViewerCount.task_name.asc(),
        )
        .with_for_update()
    )
    if scoped_users is not None:
        scoped_keys = [f"user:{uid}" for uid in scoped_users]
        if not scoped_keys:
            return 0
        existing_stmt = existing_stmt.where(
            CanonicalTaskViewerCount.key == sa.any_(text_array(scoped_keys))
        )

    existing_rows = list((await session.scalars(existing_stmt)).all())
    existing_map: dict[tuple[str, str, str], CountPair] = {
        (r.key, r.task_org, r.task_name): (r.run_count, r.graded_trial_count)
        for r in existing_rows
    }

    desired: dict[tuple[str, str, str], CountPair] = {}
    if scoped_users is None:
        for fam in families:
            ev_pair = evidence_counts.get(fam, (0, 0))
            if ev_pair != signed_in_counts.get(fam, (0, 0)):
                desired[(EVIDENCE_KEY, fam[0], fam[1])] = ev_pair
    override_families = (
        list(families)
        if candidate_jobs is None
        else [fam for fam in families if candidate_jobs.get(fam)]
    )
    candidate_ids: set[str] = set()
    if override_families:
        if scoped_users is None:
            candidate_ids = await _candidate_user_ids(session, override_families)
        else:
            candidate_ids = set(scoped_users)

    if candidate_ids:
        user_rows = (
            await session.execute(
                sa.select(User.user_id, User.role).where(
                    User.user_id == sa.any_(text_array(sorted(candidate_ids))),
                    User.is_active.is_(True),
                )
            )
        ).all()
        active_users = sorted(
            ((uid, role) for uid, role in user_rows), key=lambda row: row[0]
        )
        if active_users:
            sigs = await _viewer_access_signatures(session, active_users)
            principals_by_id = {
                uid: Principal(user_id=uid, role=role) for uid, role in active_users
            }
            groups: dict[tuple[Any, ...], list[str]] = {}
            for uid, _role in active_users:
                groups.setdefault(sigs[uid], []).append(uid)
            reps = [principals_by_id[uids[0]] for uids in groups.values()]
            sample_tasks = [
                _FamilyRef(org=org, name=name) for org, name in override_families
            ]
            batched = (
                await batch_task_graded_counts(
                    session, reps, sample_tasks, candidate_jobs=candidate_jobs
                )
                if candidate_jobs is not None
                else await batch_task_graded_counts(session, reps, sample_tasks)
            )
            for uids in groups.values():
                rep = principals_by_id[uids[0]]
                viewer_counts = batched.get(rep.user_id, {})
                baseline = evidence_counts if rep.is_admin else signed_in_counts
                for fam in override_families:
                    actual = viewer_counts.get(fam, (0, 0))
                    if actual != baseline.get(fam, (0, 0)):
                        for uid in uids:
                            desired[(f"user:{uid}", fam[0], fam[1])] = actual

    changed = 0
    to_delete = sorted(set(existing_map) - set(desired))
    if to_delete:
        delete_result = await session.execute(
            sa.delete(CanonicalTaskViewerCount).where(
                in_arrays(
                    (
                        CanonicalTaskViewerCount.key,
                        CanonicalTaskViewerCount.task_org,
                        CanonicalTaskViewerCount.task_name,
                    ),
                    text_array(k for k, _o, _n in to_delete),
                    text_array(o for _k, o, _n in to_delete),
                    text_array(n for _k, _o, n in to_delete),
                )
            )
        )
        changed += int(getattr(delete_result, "rowcount", 0) or 0)

    to_upsert = [
        {
            "key": k[0],
            "task_org": k[1],
            "task_name": k[2],
            "run_count": pair[0],
            "graded_trial_count": pair[1],
        }
        for k, pair in sorted(desired.items())
        if existing_map.get(k) != pair
    ]
    # Five bind parameters per row: batch under asyncpg's 32,767-argument limit.
    upsert_batch_size = 5000
    for start in range(0, len(to_upsert), upsert_batch_size):
        chunk = to_upsert[start : start + upsert_batch_size]
        stmt = pg_insert(CanonicalTaskViewerCount).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["key", "task_org", "task_name"],
            set_={
                "run_count": stmt.excluded.run_count,
                "graded_trial_count": stmt.excluded.graded_trial_count,
            },
        )
        await session.execute(stmt)
        changed += len(chunk)
    return changed


async def _delete_orphan_viewer_counts(
    session: AsyncSession, families: Sequence[Family]
) -> int:
    """Delete viewer counts for *families* absent from both member tables at snapshot;
    a concurrent member insert queues its own refresh."""
    # Review (PR 3589 Gitar, check source tables): invalid under MVCC — another tx's
    # mid-repin DELETE is uncommitted and invisible; only the in-tx trigger needs it.
    if not families:
        return 0
    deleted = await session.execute(
        sa.delete(CanonicalTaskViewerCount).where(
            in_arrays(
                (
                    CanonicalTaskViewerCount.task_org,
                    CanonicalTaskViewerCount.task_name,
                ),
                text_array(org for org, _ in families),
                text_array(name for _, name in families),
            ),
            *(
                ~sa.exists().where(
                    table.model.org == CanonicalTaskViewerCount.task_org,
                    table.model.name == CanonicalTaskViewerCount.task_name,
                )
                for table in MEMBER_TABLES
            ),
        )
    )
    return int(getattr(deleted, "rowcount", 0) or 0)


async def refresh_canonical_task_counts(
    session: AsyncSession,
    *,
    families: Iterable[Family] = (),
    task_ids: Iterable[UUID] = (),
    dataset_ids: Iterable[UUID] = (),
    include_readiness: bool = True,
    user_ids: Iterable[str] | None = None,
) -> int:
    """Recompute and store shared counts, readiness, and viewer overrides."""
    requested_families = sorted(set(families))
    target_families = await _resolve_target_families(
        session, families=requested_families, task_ids=task_ids, dataset_ids=dataset_ids
    )
    if user_ids is not None:
        target_families = await _defer_custom_only(session, target_families)
    if not target_families:
        if requested_families and user_ids is None:
            return await _delete_orphan_viewer_counts(session, requested_families)
        return 0

    _reach_members(session, target_families, ())
    locked_members = await _lock_member_rows(session, _family_rows(target_families))
    present_set = {(member.org, member.name) for member in locked_members}
    orphan_families = sorted(
        (set(requested_families) | set(target_families)) - present_set
    )
    changed = 0
    if orphan_families and user_ids is None:
        changed += await _delete_orphan_viewer_counts(session, orphan_families)
    if not locked_members:
        return changed
    active_families = [fam for fam in target_families if fam in present_set]

    (
        public_counts,
        signed_in_counts,
        evidence_counts,
        candidate_jobs,
    ) = await all_audience_graded_counts(session, active_families)
    if user_ids is None:
        readiness_by_task: dict[UUID, dict[str, Any]] | None = None
        if include_readiness:
            member_task_ids = sorted({m.task_id for m in locked_members})
            tasks = list(
                (
                    await session.scalars(
                        sa.select(Task).where(
                            Task.task_id == sa.any_(uuid_array(member_task_ids))
                        )
                    )
                ).all()
            )
            readiness_map = await run_readiness(session, tasks)
            readiness_by_task = {
                tid: _readiness_payload(read) for tid, read in readiness_map.items()
            }
        changed += await _update_member_rows(
            session, locked_members, signed_in_counts, public_counts, readiness_by_task
        )

    changed += await _reconcile_viewer_overrides(
        session,
        active_families,
        signed_in_counts,
        evidence_counts,
        user_ids=user_ids,
        candidate_jobs=candidate_jobs,
    )
    return changed


def _reach_members(
    session: AsyncSession, families: Sequence[Family], tasks: Sequence[UUID]
) -> None:
    """Record the member locks of *families* and written *tasks*, stage by stage, so
    `reach` refuses one asked for after this transaction's member locks were taken."""
    from ge_api.services.lock_order import reach_all

    reach_all(session, "rows", [f"canonical_members:{o}/{n}" for o, n in families])
    reach_all(
        session,
        "keys",
        [
            *(f"task_keys:{org}/{name}" for org, name in families),
            *(f"task_keys:task:{t}" for t in tasks),
        ],
    )
    reach_all(session, "members", [f"custom_members:{o}/{n}" for o, n in families])


async def _queued_jobs(session: AsyncSession, families: Sequence[Family]) -> set[UUID]:
    """The jobs of score-refresh rows queued on *families*."""
    if not families:
        return set()
    rows = await session.execute(
        sa.select(ScoreRefreshQueue.job_id)
        .where(
            in_arrays(
                (ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name),
                text_array(org for org, _ in families),
                text_array(name for _, name in families),
            ),
            ScoreRefreshQueue.job_id.is_not(None),
        )
        .distinct()
    )
    return {job for (job,) in rows.all()}


# The modes a task row is held in, weakest first, as their held-key prefix and
# `with_for_update` arguments; a row held in its mode or a later one is not asked again.
# Review (2026-12-05, #3585): for a written row `key_share=True` renders `FOR NO KEY
# UPDATE`, not `FOR KEY SHARE`; it conflicts with the taxonomy trigger's same lock, so
# both serialize, and passes the key checks `FOR UPDATE` blocks.
_ROW_MODES: tuple[tuple[str, dict[str, bool]], ...] = (
    ("task-ref", {"read": True, "key_share": True}),
    ("task", {"key_share": True}),
    ("task-del", {}),
)


async def lock_task_rows(
    session: AsyncSession,
    *,
    tasks: Iterable[UUID] = (),
    referenced: Iterable[UUID] = (),
    deleted: Iterable[UUID] = (),
) -> None:
    """The task stage in one id-ordered pass: *deleted* rows `FOR UPDATE`, written
    *tasks*, and rows *referenced* by foreign key in that check's `FOR KEY SHARE`."""
    from ge_api.services.lock_order import held, reach_all

    asked = dict.fromkeys(referenced, 0) | dict.fromkeys(tasks, 1)
    asked |= dict.fromkeys(deleted, 2)
    names = [f"{prefix}:{t}" for t, m in asked.items() for prefix, _ in _ROW_MODES[m:]]
    have = held(session, "tasks", names)
    rowkeys = {
        f"{_ROW_MODES[m][0]}:{t}": (t, m)
        for t, m in asked.items()
        if not any(f"{prefix}:{t}" in have for prefix, _ in _ROW_MODES[m:])
    }
    new = sorted(rowkeys[k] for k in reach_all(session, "tasks", list(rowkeys)))
    for mode, run in groupby(new, key=itemgetter(1)):
        await session.execute(
            sa.select(Task.task_id)
            .where(Task.task_id == sa.any_(uuid_array([t for t, _ in run])))
            .order_by(Task.task_id)
            .with_for_update(**_ROW_MODES[mode][1])
        )


# Review (2026-12-05, #3585): kept beside the count refresh, not in its own module.
# `lock_canonical_members` and this entry point take one order through the same
# `_expand_families`, `_reach_members` and `_lock_member_rows`; a split would import
# those back across modules.
async def lock_task_writes(
    session: AsyncSession,
    *,
    tasks: Iterable[UUID] = (),
    referenced: Iterable[UUID] = (),
    keys: Iterable[UUID] = (),
    families: Iterable[Family] = (),
    # Review (2026-12-05, #3585): these family seeds keep the names the module's four
    # other selectors give them, so renaming them here alone would split one vocabulary;
    # only `tasks` and `referenced` lock task rows.
    task_ids: Iterable[UUID] = (),
    dataset_ids: Iterable[UUID] = (),
    follow_runs: bool = True,
) -> list[Family]:
    """Before the first trigger-firing write, lock the *tasks* it writes or *referenced*
    by foreign key, then each member row and task key (*keys* too) its writes lock."""
    from ge_api.db.session import SETTLED_KEY
    from ge_api.services.lock_order import record_member_plan, unplanned_jobs

    written = sorted(set(tasks))  # Read once: a caller may pass a one-shot result.
    await lock_task_rows(session, tasks=written, referenced=referenced)
    # A written task's statement trigger also rewrites the keys of forks returned to it.
    keyed = {*written, *keys}
    if written:
        returned = await session.execute(
            sa.select(TaskRunReturn.fork_task_id).where(
                TaskRunReturn.parent_task_id == sa.any_(uuid_array(written))
            )
        )
        keyed.update(fork for (fork,) in returned.all())
    run_jobs: set[UUID] = set()
    expanded = await _expand_families(
        session,
        families=families,
        task_ids=[*task_ids, *written],
        dataset_ids=dataset_ids,
    )
    settled = set(session.info.get(SETTLED_KEY) or ())
    # A score commit follows no run, since a run's other tasks keep their counts, and
    # so closes the member plan with no job: a later lock in it adopts none either.
    late = unplanned_jobs(session, set())
    # Follow runs and fork returns until no family is added. Only the first lock
    # can adopt new queue jobs, but settled asks always count.
    while follow_runs:
        queued = await _queued_jobs(session, expanded)
        late = unplanned_jobs(session, queued)
        if late:
            queued = queued - late
        jobs = (settled | queued) - run_jobs
        grown = await _expand_families(session, families=expanded, run_job_ids=jobs)
        run_jobs |= jobs
        if set(grown) <= set(expanded):
            break
        expanded = grown
    _reach_members(session, expanded, sorted(keyed))
    if late is None and expanded:
        record_member_plan(session, run_jobs)
    target_families = await _member_families(session, expanded)
    if target_families or keyed:
        await _lock_member_rows(
            session, _family_rows(target_families), load=False, key_tasks=sorted(keyed)
        )
    return target_families


async def lock_benchmark_writes(
    session: AsyncSession, benchmark_id: UUID, adding: Sequence[UUID] = ()
) -> list[Family]:
    """`lock_task_writes` for a membership write: the families the benchmark's members
    and runs touch, which its commit drains, and the rows and keys of tasks it adds."""
    rows = (await session.execute(_benchmark_families_select(benchmark_id))).all()
    return await lock_task_writes(
        session,
        referenced=adding,
        keys=adding,
        families=[(org, name) for org, name in rows],
        task_ids=adding,
    )


async def lock_canonical_members(
    session: AsyncSession,
    *,
    families: Iterable[Family] = (),
    task_ids: Iterable[UUID] = (),
    dataset_ids: Iterable[UUID] = (),
    follow_runs: bool = True,
) -> list[Family]:
    """`lock_task_writes` for a path that writes no task row. Without *follow_runs* it
    leaves out the runs' other tasks, and no later lock here adopts a queued job."""
    return await lock_task_writes(
        session,
        families=families,
        task_ids=task_ids,
        dataset_ids=dataset_ids,
        follow_runs=follow_runs,
    )


async def refresh_canonical_member_readiness(
    session: AsyncSession, task_ids: Iterable[UUID]
) -> int:
    """Refresh stored `run_readiness` JSONB for member rows of *task_ids*."""
    ordered_ids = sorted(set(task_ids))
    if not ordered_ids:
        return 0
    await lock_canonical_members(session, task_ids=ordered_ids)
    members = await _lock_member_rows(
        session, lambda model: model.task_id == sa.any_(uuid_array(ordered_ids))
    )
    if not members:
        return 0
    tasks = list(
        (
            await session.scalars(
                sa.select(Task).where(
                    Task.task_id
                    == sa.any_(uuid_array(sorted({m.task_id for m in members})))
                )
            )
        ).all()
    )
    readiness_map = await run_readiness(session, tasks)
    changed = 0
    for member in members:
        # A pending row's readiness would mark its zero counts filled; the family
        # refresh that fills it (startup, drain) writes both together.
        if member.run_readiness is None:
            continue
        if (read := readiness_map.get(member.task_id)) is None:
            continue
        payload = _readiness_payload(read)
        if member.run_readiness != payload:
            member.run_readiness = payload
            changed += 1
    return changed


def _benchmark_task_edges(
    *,
    benchmark_ids: sa.Select[tuple[UUID]] | UUID | None = None,
    task_ids: sa.Select[tuple[UUID]] | None = None,
) -> sa.CompoundSelect[tuple[UUID, UUID]]:
    """Return `(benchmark_id, task_id)` links across membership and runs."""

    def _preds(
        bm_col: InstrumentedAttribute[Any], task_col: InstrumentedAttribute[Any]
    ) -> list[sa.ColumnElement[bool]]:
        """Filter directly per association branch so scans stay indexed."""
        clauses: list[sa.ColumnElement[bool]] = []
        if isinstance(benchmark_ids, UUID):
            clauses.append(bm_col == benchmark_ids)
        elif benchmark_ids is not None:
            clauses.append(bm_col.in_(benchmark_ids))
        else:
            clauses.append(bm_col.is_not(None))
        if task_ids is not None:
            clauses.append(task_col.in_(task_ids))
        return clauses

    from_tasks = sa.select(
        CustomBenchmarkTask.benchmark_id.label("benchmark_id"),
        CustomBenchmarkTask.task_id.label("task_id"),
    ).where(*_preds(CustomBenchmarkTask.benchmark_id, CustomBenchmarkTask.task_id))
    from_group_tasks = (
        sa.select(
            RunGroup.custom_benchmark_id.label("benchmark_id"),
            RunGroupTask.task_id.label("task_id"),
        )
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(*_preds(RunGroup.custom_benchmark_id, RunGroupTask.task_id))
    )
    from_group_jobs = (
        sa.select(
            RunGroup.custom_benchmark_id.label("benchmark_id"),
            JobSubmission.task_id.label("task_id"),
        )
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .join(JobSubmission, JobSubmission.job_id == RunGroupJob.job_id)
        .where(*_preds(RunGroup.custom_benchmark_id, JobSubmission.task_id))
    )
    from_executions = (
        sa.select(
            RunGroup.custom_benchmark_id.label("benchmark_id"),
            RunGroupAttemptExecution.task_id.label("task_id"),
        )
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.group_id == RunGroup.group_id,
        )
        .where(*_preds(RunGroup.custom_benchmark_id, RunGroupAttemptExecution.task_id))
    )
    return sa.union(from_tasks, from_group_tasks, from_group_jobs, from_executions)


def _benchmark_families_select(
    benchmark_ids: sa.Select[tuple[UUID]] | UUID,
) -> sa.Select[tuple[str, str]]:
    """Select `(org, name)` families touched by members or runs of *benchmark_ids*."""
    edges = _benchmark_task_edges(benchmark_ids=benchmark_ids).subquery(
        "benchmark_task_edges"
    )
    return (
        sa.select(Task.org.label("org"), Task.name.label("name"))
        .join(edges, edges.c.task_id == Task.task_id)
        .distinct()
    )


async def benchmark_families(session: AsyncSession, benchmark_id: UUID) -> list[Family]:
    """Return `(org, name)` families touched by members or runs of *benchmark_id*."""
    rows = (await session.execute(_benchmark_families_select(benchmark_id))).all()
    return [(org, name) for org, name in rows]


async def invalidate_viewer_overrides(
    session: AsyncSession,
    user_id: str,
    *,
    benchmark_id: UUID | None = None,
    families: Sequence[Family] = (),
) -> int:
    """Lock canonical members then delete `user:<id>` overrides on revoked scope."""
    target_families: list[Family]
    if benchmark_id is not None:
        target_families = await benchmark_families(session, benchmark_id)
    else:
        target_families = list(families)
    locked = await lock_canonical_members(session, families=target_families)
    if not locked:
        return 0
    result = await session.execute(
        sa.delete(CanonicalTaskViewerCount).where(
            CanonicalTaskViewerCount.key == f"user:{user_id}",
            in_arrays(
                (CanonicalTaskViewerCount.task_org, CanonicalTaskViewerCount.task_name),
                text_array(org for org, _ in locked),
                text_array(name for _, name in locked),
            ),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def queue_imported_member_counts(session: AsyncSession) -> int:
    """Refresh imported families and returned forks after a run-list rebuild."""
    family = run_family("imported_family")
    families = (
        sa.select(family.c.org, family.c.name)
        .join_from(family, JobSubmission, JobSubmission.task_id == family.c.task_id)
        .where(JobSubmission.imported_history.is_not(None))
        .distinct()
    )
    return await _queue_families(session, families.subquery())


async def queue_benchmark_families(
    session: AsyncSession,
    benchmark_id: UUID,
    *,
    families: Sequence[Family] | None = None,
) -> int:
    """Queue `(org, name)` families touched by runs or members of *benchmark_id*."""
    if families is not None:
        ordered = sorted(set(families))
        if not ordered:
            return 0
        fams = sa.select(
            sa.func.unnest(text_array(org for org, _ in ordered)).label("org"),
            sa.func.unnest(text_array(name for _, name in ordered)).label("name"),
        ).subquery("benchmark_families")
        return await _queue_families(session, fams)
    return await _queue_families(
        session, _benchmark_families_select(benchmark_id).subquery("benchmark_families")
    )


async def _queue_families(session: AsyncSession, fams: sa.Subquery) -> int:
    """Queue the `(org, name)` rows of *fams* for the drain as reader-access changes,
    once per transaction."""
    already_queued_in_tx = sa.exists().where(
        ScoreRefreshQueue.task_org == fams.c.org,
        ScoreRefreshQueue.task_name == fams.c.name,
        ScoreRefreshQueue.job_id.is_(None),
        ScoreRefreshQueue.failed_at.is_(None),
        ScoreRefreshQueue.xact_id == sa.func.txid_current(),
    )
    stmt = sa.insert(ScoreRefreshQueue).from_select(
        ("task_org", "task_name", "queued_by_insert", "drain_only"),
        sa.select(fams.c.org, fams.c.name, sa.literal(True), sa.literal(True)).where(
            ~already_queued_in_tx
        ),
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def _defer_custom_only(
    session: AsyncSession, families: Sequence[Family]
) -> list[Family]:
    """*families* a canonical member holds; the rest are queued for the drain, since an
    account's refresh runs in an admin's request (362 took 120 s on 2026-12-04)."""
    canonical = CanonicalDatasetTaskMember
    held = {
        (org, name)
        for org, name in (
            await session.execute(
                sa.select(canonical.org, canonical.name)
                .where(_family_rows(families)(canonical))
                .distinct()
            )
        ).all()
    }
    if custom_only := [family for family in families if family not in held]:
        await _queue_families(
            session,
            sa.select(
                sa.func.unnest(text_array(org for org, _ in custom_only)).label("org"),
                sa.func.unnest(text_array(name for _, name in custom_only)).label(
                    "name"
                ),
            ).subquery("custom_only_families"),
        )
    return [family for family in families if family in held]


async def refresh_user_canonical_task_counts(
    session: AsyncSession, user_id: str
) -> int:
    """Recompute stored `user:<user_id>` overrides when account role changes."""
    from_existing = sa.select(
        CanonicalTaskViewerCount.task_org.label("org"),
        CanonicalTaskViewerCount.task_name.label("name"),
    ).where(CanonicalTaskViewerCount.key == f"user:{user_id}")
    from_jobs = (
        sa.select(Task.org.label("org"), Task.name.label("name"))
        .join(JobSubmission, JobSubmission.task_id == Task.task_id)
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.submitted_by == user_id,
        )
    )
    from_trials = (
        sa.select(Task.org.label("org"), Task.name.label("name"))
        .join(Trial, Trial.task_id == Task.task_id)
        .where(Trial.submitted_by == user_id)
    )
    parent_trial = sa.orm.aliased(Trial)
    from_regraded_trials = (
        sa.select(Task.org.label("org"), Task.name.label("name"))
        .join(JobSubmission, JobSubmission.task_id == Task.task_id)
        .join(parent_trial, parent_trial.trial_id == JobSubmission.retry_of_trial_id)
        .where(
            JobSubmission.adds_grade.is_(True),
            parent_trial.submitted_by == user_id,
        )
    )
    from_task_shares = (
        sa.select(Task.org.label("org"), Task.name.label("name"))
        .join(TaskShare, TaskShare.task_id == Task.task_id)
        .where(TaskShare.user_id == user_id)
    )
    from_authored_tasks = sa.select(
        Task.org.label("org"), Task.name.label("name")
    ).where(Task.contributor_id == user_id)
    user_benchmarks = sa.select(CustomBenchmark.benchmark_id).where(
        sa.or_(
            CustomBenchmark.owner_id == user_id,
            CustomBenchmark.benchmark_id.in_(
                sa.select(CustomBenchmarkShare.benchmark_id).where(
                    CustomBenchmarkShare.user_id == user_id
                )
            ),
        )
    )
    rows = (
        await session.execute(
            sa.union(
                from_existing,
                from_jobs,
                from_trials,
                from_regraded_trials,
                from_task_shares,
                from_authored_tasks,
                _member_run_tasks(Task.org, Task.name).where(
                    OrganizationMember.user_id == user_id
                ),
                _opened_run_tasks(Task.org, Task.name).where(
                    OrganizationMember.user_id == user_id
                ),
                _benchmark_families_select(user_benchmarks),
            )
        )
    ).all()
    if not rows:
        return 0
    return await refresh_canonical_task_counts(
        session,
        families={(org, name) for org, name in rows},
        include_readiness=False,
        user_ids=[user_id],
    )


async def refresh_all_canonical_task_counts(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Reconcile pending (`run_readiness IS NULL`) member rows at startup through
    their partial indexes, one dataset or `CUSTOM_REPAIR_FAMILIES` per tx."""
    # Review (STA-441 PR 1): `_private_family` and orphan sweep are removed by design;
    # durable `score_refresh_queue` drains on start and PR 2 closes trigger gaps.
    from ge_api.services.lock_order import lock_families
    from ge_api.services.publication_ranking import returned_fork_families

    member = CanonicalDatasetTaskMember
    drift_stmt = (
        sa.select(member.dataset_id)
        .where(member.run_readiness.is_(None))
        .distinct()
        .order_by(member.dataset_id.asc())
    )

    async def _lock(session: AsyncSession, families: set[Family]) -> None:
        """Lock member rows then score families in canonical order."""
        if families:
            fork_families = await returned_fork_families(session, families)
            await lock_canonical_members(session, families=families | fork_families)
            await lock_families(session, families | fork_families)

    async def _repair_dataset(session: AsyncSession, dataset_id: UUID) -> int:
        """Lock one dataset's families and refresh them."""
        fam_rows = (
            await session.execute(
                sa.select(member.org, member.name)
                .where(member.dataset_id == dataset_id)
                .distinct()
            )
        ).all()
        await _lock(session, {(org, name) for org, name in fam_rows})
        return await refresh_canonical_task_counts(session, dataset_ids=[dataset_id])

    async def _repair_custom(session: AsyncSession, chunk: list[list[str]]) -> int:
        """Lock one chunk of pending custom families and refresh them."""
        families = {(org, name) for org, name in chunk}
        await _lock(session, families)
        return await refresh_canonical_task_counts(session, families=families)

    repaired = await run_startup_reconcile_pass(
        sessions,
        caller="refresh_all_canonical_task_counts",
        lock_name="ge.canonical_task_counts.startup",
        drift_stmt=drift_stmt,
        repair=_repair_dataset,
    )
    # Last, so a failing custom chunk cannot stop the canonical pass.
    custom = CustomBenchmarkTaskMember
    due = (
        sa.select(custom.org, custom.name)
        .where(custom.run_readiness.is_(None))
        .distinct()
        .subquery("due_custom_families")
    )
    numbered = sa.select(
        due.c.org,
        due.c.name,
        (
            (sa.func.row_number().over(order_by=(due.c.org, due.c.name)) - 1)
            // CUSTOM_REPAIR_FAMILIES
        ).label("chunk"),
    ).subquery("numbered_custom_families")
    repaired += await run_startup_reconcile_pass(
        sessions,
        caller="refresh_all_canonical_task_counts",
        lock_name="ge.custom_member_counts.startup",
        drift_stmt=sa.select(
            sa.func.jsonb_agg(
                sa.func.jsonb_build_array(numbered.c.org, numbered.c.name)
            )
        )
        .group_by(numbered.c.chunk)
        .order_by(numbered.c.chunk),
        repair=_repair_custom,
    )
    return repaired
