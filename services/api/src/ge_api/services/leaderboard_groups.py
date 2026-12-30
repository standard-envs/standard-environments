"""Saved comparison filters project eligible evidence without changing its source."""

import json
from collections import Counter, defaultdict
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, overload
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    LeaderboardGroup,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    Trial,
    TrialOutcome,
)
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    BenchmarkLeaderboardSettings,
    HarnessModels,
    LeaderboardComparisonGroup,
    LeaderboardGroupPartition,
    LeaderboardGroupRunChoice,
    LeaderboardGroupsRead,
    LeaderboardGroupsSummary,
    LeaderboardGroupsWrite,
    LeaderboardGroupTaskChoice,
)
from ge_api.services.benchmark_access import (
    benchmark_evaluation_access,
    ran_a_draft,
    shared_group,
    shared_job_exists,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
)
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    eligible_round_trials,
    public_team_score,
)
from ge_api.services.effective_effort import (
    effective_effort,
    logged_levels,
    mixed_label,
)
from ge_api.services.evaluation_config import (
    public_evaluation_configuration_digest,
    round_model_parameters,
)
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_facets import FacetFilter, filtered_rows
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    incomplete_rows,
    leaderboard_row,
    rank_rows,
    sample_roots,
    score_samples,
)
from ge_api.services.leaderboard_settings import read_settings
from ge_api.services.leaderboard_sort import SortKey, order_page
from ge_api.services.leaderboard_sources import fetch_rows
from ge_api.services.leaderboard_workflows import scored_workflows, workflow_descriptor
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.run_visibility import HARBOR_RUN_KIND, pinned_version_of
from ge_api.services.score_state import scores_state
from ge_api.services.task_access import (
    QueryViewer,
    is_live_public,
    public_benchmark,
    public_task,
)
from ge_api.services.task_access import visible_to as task_visible_to
from ge_api.services.visibility import (
    public_task_trial_clause,
    run_group_evidence_allowed,
    run_group_evidence_for,
    trial_evidence_allowed,
    visible_to,
)
from ge_core.ports.identity import Principal

LEGACY_GROUP_ID = UUID(int=0)
#: Why a saved group has no page: its build and the stored read both refuse it.
GROUP_UNAVAILABLE = (
    "saved tasks or runs are unavailable; edit the group to choose evidence"
)
#: A partition id the group no longer has: its build and the stored read refuse it.
UNKNOWN_PARTITION = "unknown comparison partition; reload group settings"


TaskVersionVector = dict[str, list[tuple[int, str]]]


def saved_groups(stored: list[dict[str, Any]]) -> list[LeaderboardComparisonGroup]:
    """Represent an untouched benchmark with its exact legacy comparison."""
    # Review finding (PR 1259, an emptied list brings Group 1 back) does not hold: a
    # save keeps one group (`LeaderboardGroupsWrite` min_length=1), and on 2026-10-28
    # no production benchmark stored `[]` (5 untouched, 1 listed), so only an
    # untouched benchmark has no rows.
    return (
        [LeaderboardComparisonGroup.model_validate(g) for g in stored]
        if stored
        else [
            LeaderboardComparisonGroup(
                group_id=LEGACY_GROUP_ID, name="Group 1", legacy=True
            )
        ]
    )


def attempted_benchmarks(benchmark_ids: Sequence[UUID]) -> sa.Select[tuple[UUID]]:
    """Benchmark IDs with a candidate attempt in a shared group when live public,
    otherwise in a group open to the owner under the owner-only rule."""
    launched = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.custom_benchmark_id == sa.any_(uuid_array(benchmark_ids))
        )
    )
    return (
        sa.select(CustomBenchmark.benchmark_id)
        .select_from(launched)
        .join(RunGroup, RunGroup.group_id == launched.c.group_id)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
        )
        .join(TrialOutcome, TrialOutcome.root_agent_job_id == launched.c.job_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .where(
            TrialOutcome.eligible,
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.purged_at.is_(None),
            sa.or_(
                sa.and_(
                    ~public_benchmark(),
                    run_group_evidence_for(CustomBenchmark.owner_id),
                ),
                shared_group(None, RunGroup),
            ),
        )
        .distinct()
    )


def is_public_benchmark(benchmark_id: UUID | sa.BindParameter[UUID]) -> sa.Exists:
    """Whether *benchmark_id* is live and published (`public_benchmark`)."""
    return (
        sa.exists()
        .where(CustomBenchmark.benchmark_id == benchmark_id, public_benchmark())
        .correlate_except(CustomBenchmark)
    )


def counted_private_group(
    principal: QueryViewer, group: Any = RunGroup
) -> tuple[sa.ColumnElement[bool], ...]:
    """A group of a benchmark not live published that *principal*'s leaderboard counts:
    their own, or one a grant or organization opens, never another's owner-only one."""
    return (
        benchmark_evaluation_access(principal, group),
        run_group_evidence_allowed(principal, group),
    )


def visible_benchmark_runs(
    benchmark_id: UUID,
    principal: Principal,
    group: Any = RunGroup,
    *,
    benchmark: CustomBenchmark | None = None,
) -> tuple[sa.ColumnElement[bool], ...]:
    """Run groups counted for *benchmark_id*: shared-reader scope when live published,
    else *principal*'s own or shared non-private groups."""
    match = group.custom_benchmark_id == benchmark_id
    public = shared_group(None, group)
    if benchmark is not None and is_live_public(benchmark):
        return (match, public)
    private = counted_private_group(principal, group)
    if benchmark is not None:
        return (match, *private)
    live = is_public_benchmark(benchmark_id)
    return (match, sa.or_(sa.and_(live, public), sa.and_(~live, *private)))


def visible_run_scope(
    benchmark: CustomBenchmark, principal: Principal | None
) -> tuple[sa.ColumnElement[bool], ...]:
    """The benchmark's runs a principal's leaderboard counts: shared-reader scope when
    live published, else their own or shared runs; with none, its ordinary readers'."""
    if principal is None:
        return (
            RunGroup.custom_benchmark_id == benchmark.benchmark_id,
            shared_group(None, RunGroup, benchmark_id=benchmark.benchmark_id),
        )
    return visible_benchmark_runs(
        benchmark.benchmark_id, principal, benchmark=benchmark
    )


async def benchmark_group_evidence(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
) -> tuple[sa.CTE, list[Any], list[Any]]:
    """Read visible runs and pinned task families, and return the stored eligible
    lineage leaves as a CTE that each reader filters and counts in SQL."""
    slots, runs = await _group_inputs(session, benchmark, principal)
    return benchmark_evidence(benchmark, principal), slots, runs


async def _group_inputs(
    session: AsyncSession, benchmark: CustomBenchmark, principal: Principal | None
) -> tuple[list[Any], list[Any]]:
    """Read slots and runs under the same access as the group's evidence."""
    scope = visible_run_scope(benchmark, principal)
    runs = await fetch_rows(
        session,
        sa.select(RunGroup)
        .where(*scope)
        .order_by(RunGroup.created_at, RunGroup.group_id),
    )
    slots = await fetch_rows(
        session,
        sa.select(
            RunGroupTask.group_id,
            Task,
            sa.func.coalesce(
                RunGroupTaskRevision.revision_digest, RunGroupTask.task_digest
            ),
        )
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .outerjoin(
            RunGroupTaskRevision,
            sa.and_(
                RunGroupTaskRevision.group_id == RunGroupTask.group_id,
                RunGroupTaskRevision.task_id == RunGroupTask.task_id,
            ),
        )
        .where(*scope),
    )
    return slots, runs


def private_group_scope(
    benchmark_id: UUID, owner_id: str, principal: Principal
) -> RoundScope:
    """Authorized run groups of one benchmark: a trial joins by its lineage root job,
    which is a launched child or a slot replacement; the group id pools its rounds."""
    return _group_round_scope(benchmark_id, principal)


def shared_group_scope(benchmark_id: UUID) -> RoundScope:
    """The published benchmark's round pool any signed-in reader can see."""
    return _group_round_scope(benchmark_id, None)


def reader_group_scope(benchmark_id: UUID) -> RoundScope:
    """The rounds the benchmark's ordinary readers see, built with no account from its
    committed groups under its own read context (ADR-0056)."""
    return _group_round_scope(benchmark_id, None, granted=True)


def _group_round_scope(
    benchmark_id: UUID | sa.BindParameter[UUID],
    principal: QueryViewer | None,
    *,
    granted: bool = False,
) -> RoundScope:
    """Select the benchmark's slots and roots under the chosen audience's access; a
    *granted* audience also opens groups through the benchmark's grant."""
    shared_benchmark = benchmark_id
    group_context = benchmark_id if principal is None and granted else None
    live = None if principal is None else is_public_benchmark(benchmark_id)

    def group_access(group: Any) -> tuple[sa.ColumnElement[bool], ...]:
        """Apply the same audience to each join of a run group."""
        public = shared_group(None, group, benchmark_id=group_context)
        if principal is None:
            return (public,)
        private = sa.and_(*counted_private_group(principal, group))
        assert live is not None
        return (sa.or_(sa.and_(live, public), sa.and_(~live, private)),)

    group = sa.orm.aliased(RunGroup, name="scored_group")
    member = sa.orm.aliased(RunGroupTask, name="scored_group_task")
    launched = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.custom_benchmark_id == benchmark_id
        )
    )
    slot_task = sa.orm.aliased(Task, name="newer_slot_task")
    # Each slot's newer versions this reader may read: a counted regrade grades on the
    # newest one, and a changed task's evidence needs that task's own access.
    newer = (
        sa.select(
            RunGroupTask.group_id,
            RunGroupTask.task_id.label("slot_task_id"),
            Task.task_id,
            Task.digest.label("task_digest"),
        )
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .join(slot_task, slot_task.task_id == RunGroupTask.task_id)
        .join(Task, pinned_version_of(ran=slot_task, pinned=Task))
        .where(
            RunGroup.custom_benchmark_id == benchmark_id,
            *group_access(RunGroup),
            Task.task_id != slot_task.task_id,
            task_visible_to(None, benchmark_id=shared_benchmark)
            if live is None
            else sa.or_(
                sa.and_(live, task_visible_to(None, benchmark_id=shared_benchmark)),
                sa.and_(~live, task_visible_to(principal)),
            ),
        )
        .cte("newer_versions")
        .prefix_with("MATERIALIZED")
    )

    def ran_in_slot(group_id: Any, slot: Any) -> sa.ColumnElement[bool]:
        """The trial ran the slot's committed version or its group's recorded draft."""
        drafted = (
            sa.select(1)
            .where(
                RunGroupTaskRevision.group_id == group_id,
                RunGroupTaskRevision.task_id == Trial.task_id,
                RunGroupTaskRevision.revision_digest == Trial.task_digest,
            )
            .correlate_except(RunGroupTaskRevision)
            .exists()
        )
        return sa.and_(
            slot.task_id == Trial.task_id,
            sa.or_(slot.task_digest == Trial.task_digest, drafted),
        )

    def lineage(statement: sa.Select[Any]) -> sa.Select[Any]:
        """Keep trials of a task some group of this benchmark selected, or of a newer
        version of it the reader may read; `rounds` keys each to its root's slot."""
        # One EXISTS over both sets keeps main's semi-join; an OR of two EXISTS ran
        # per harbor trial (RandomBench, 2026-11-03: 0.08 s to 1.4 s).
        slots = sa.union_all(
            sa.select(
                RunGroupTask.group_id, RunGroupTask.task_id, RunGroupTask.task_digest
            )
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.custom_benchmark_id == benchmark_id,
                *group_access(RunGroup),
            ),
            sa.select(newer.c.group_id, newer.c.task_id, newer.c.task_digest),
        ).subquery("lineage_slots")
        pinned = (
            sa.select(1)
            .select_from(slots)
            .where(ran_in_slot(slots.c.group_id, slots.c))
            .correlate(Trial)
            .exists()
        )
        public_trial = sa.and_(trial_evidence_allowed(None), ~ran_a_draft(Trial.job_id))
        trial_access = (
            public_trial
            if live is None
            else sa.or_(
                sa.and_(live, public_trial),
                sa.and_(~live, trial_evidence_allowed(principal)),
            )
        )
        return statement.where(pinned, trial_access)

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """Join the group that launched the lineage root and the slot it launched in."""
        regraded = (
            sa.select(1)
            .select_from(newer)
            .where(
                newer.c.group_id == member.group_id,
                newer.c.slot_task_id == member.task_id,
                newer.c.task_id == Trial.task_id,
                newer.c.task_digest == Trial.task_digest,
            )
            .correlate(member, Trial)
            .exists()
        )
        direct_slot = sa.and_(
            ran_in_slot(group.group_id, member),
            Trial.job_id == root_agent_job.job_id,
            root_agent_job.task_id.is_not_distinct_from(member.task_id),
        )
        cand_out = sa.orm.aliased(TrialOutcome, name="candidate_outcome")
        cand_job = sa.orm.aliased(JobSubmission, name="candidate_job")
        non_direct = (
            sa.select(cand_out.job_id)
            .select_from(cand_out)
            .join(launched, launched.c.job_id == cand_out.root_agent_job_id)
            .where(cand_out.job_id != cand_out.root_agent_job_id)
        )
        crossed_root = (
            sa.select(cand_out.job_id)
            .select_from(cand_out)
            .join(launched, launched.c.job_id == cand_out.root_agent_job_id)
            .join(cand_job, cand_job.job_id == cand_out.job_id)
            .where(cand_job.task_id.is_distinct_from(launched.c.task_id))
        )
        if live is not None:
            non_direct = non_direct.where(live)
            crossed_root = crossed_root.where(live)
        # Anchor lineage walk to non-direct jobs; direct slots skip it (3b).
        shared_ok = sa.or_(
            direct_slot,
            public_task_trial_clause(),
            shared_job_exists(
                None,
                Trial.job_id,
                non_direct.union(crossed_root),
                benchmark_id=shared_benchmark,
            ),
        )
        lineage_ok = shared_ok if live is None else sa.or_(~live, shared_ok)
        admission = public_team_score()
        if principal is not None or granted:
            admission = sa.or_(~is_public_benchmark(benchmark_id), admission)
        return (
            statement.join(launched, launched.c.job_id == root_agent_job.job_id)
            .join(
                group,
                sa.and_(
                    group.group_id == launched.c.group_id,
                    group.custom_benchmark_id == benchmark_id,
                    *group_access(group),
                ),
            )
            .join(
                member,
                sa.and_(
                    member.group_id == group.group_id,
                    member.task_id == launched.c.task_id,
                ),
            )
            .where(
                sa.or_(ran_in_slot(group.group_id, member), regraded),
                lineage_ok,
                admission,
            )
        )

    return RoundScope(
        restrict_lineage=lineage,
        restrict_rounds=rounds,
        round_pool=sa.cast(group.group_id, sa.Text),
        slot_task_id=member.task_id,
    )


def benchmark_evidence(benchmark: CustomBenchmark, principal: Principal) -> sa.CTE:
    """The benchmark's eligible attempts as a CTE; building it reads nothing."""
    return group_evidence(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal)
    )


def group_evidence(scope: RoundScope) -> sa.CTE:
    """The stored eligible attempts in *scope* with each one's executed task family and
    version, as a CTE that each group reader filters and counts in SQL."""
    eligible = eligible_round_trials(
        scope, rank_samples=True, include_run_metrics=False
    )
    return (
        sa.select(
            eligible,
            Trial.task_digest,
            Trial.job_id,
            Trial.task_name,
            Task.org.label("task_org"),
            Task.name.label("family_name"),
            Task.version.label("executed_version"),
        )
        .join(Trial, Trial.trial_id == eligible.c.trial_id)
        .join(Task, Task.task_id == Trial.task_id)
        .cte("group_evidence")
    )


def stored_definition(
    group: LeaderboardComparisonGroup, tasks: list[LeaderboardGroupTaskChoice]
) -> dict[str, Any]:
    """What a save stores for *group*: the group, and each chosen task's family, so the
    choice survives the task's id leaving the viewer's list."""
    families = {str(t.task_id): [t.org, t.task_name] for t in tasks}
    return {
        **group.model_dump(mode="json"),
        "task_families": {
            str(task_id): families[str(task_id)] for task_id in group.task_ids
        },
    }


def _group_task_access(
    benchmark: CustomBenchmark, principal: Principal | None
) -> sa.ColumnElement[bool]:
    """Apply the benchmark's task visibility to both choices and saved aliases."""
    if principal is None:
        return task_visible_to(None, benchmark_id=benchmark.benchmark_id)
    return public_task() if is_live_public(benchmark) else visible_to(principal)


async def visible_benchmark_group_tasks(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    saved_ids: Collection[UUID] = (),
) -> list[Task]:
    """Include readable saved versions of families with a visible member or run."""
    members = _member_families(benchmark).subquery()
    ran = (
        sa.select(RunGroupTask.task_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .where(*visible_run_scope(benchmark, principal))
    )
    current = sa.select(CustomBenchmarkTask.task_id).where(
        CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
    )
    query = (
        sa.select(Task)
        .join(members, sa.and_(Task.org == members.c.org, Task.name == members.c.name))
        .where(_group_task_access(benchmark, principal))
        .order_by(members.c.ordinal, Task.version, Task.task_id)
    )
    if not saved_ids:
        tasks = await fetch_rows(
            session, query.where(Task.task_id.in_(ran) | Task.task_id.in_(current))
        )
        return [r[0] for r in tasks]
    active = ran.union(current).subquery()
    offered = active.c.task_id.is_not(None)
    rows = await fetch_rows(
        session,
        query.outerjoin(active, Task.task_id == active.c.task_id)
        .add_columns(offered)
        .where(offered | (Task.task_id == sa.any_(uuid_array(saved_ids)))),
    )
    families = {(t.org, t.name) for t, visible in rows if visible}
    return [t for t, _ in rows if (t.org, t.name) in families]


def _member_families(benchmark: CustomBenchmark) -> sa.Select[Any]:
    """Each current member's (org, name) family, hidden ones included, with its first
    place in the member list."""
    member = aliased(Task)
    return (
        sa.select(
            member.org,
            member.name,
            sa.func.min(CustomBenchmarkTask.ordinal).label("ordinal"),
        )
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == member.task_id)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        .group_by(member.org, member.name)
    )


async def benchmark_member_families(
    session: AsyncSession, benchmark: CustomBenchmark
) -> frozenset[tuple[str, str]]:
    """Every current member's family; saved groups and setups count only these."""
    rows = await session.execute(_member_families(benchmark))
    return frozenset((org, name) for org, name, _ordinal in rows)


def without_removed_members(
    group: LeaderboardComparisonGroup,
    selected: dict[UUID, tuple[str, str]],
    members: frozenset[tuple[str, str]] | None,
) -> LeaderboardComparisonGroup:
    """*group* without saved tasks whose family left the benchmark (None: a dataset);
    a task with no known family stays, so `group_unavailable` still refuses it."""
    if members is None or group.legacy:
        return group
    kept = [t for t in group.task_ids if t not in selected or selected[t] in members]
    return group.model_copy(update={"task_ids": kept})


def saved_definitions(stored: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each stored group definition by its `group_id`, read once per owner so a pass
    over its groups looks each one up rather than scanning them all per group."""
    # Review finding answered: first- and last-wins agree, as an owner stores each
    # group_id once (LeaderboardGroup's unique owner and group_id) and every stored
    # definition carries the group_id its row is keyed by.
    return {g["group_id"]: g for g in stored}


def group_rows(
    group: LeaderboardComparisonGroup, by_task: Mapping[UUID, Any]
) -> list[Any]:
    """The task rows in *by_task* that *group* lists, so a pass over many groups hands
    each only its own rows rather than every group's."""
    return [by_task[t] for t in group.task_ids if t in by_task]


def selected_families(
    definitions: Mapping[str, dict[str, Any]],
    group: LeaderboardComparisonGroup,
    tasks: list[Any],
) -> dict[UUID, tuple[str, str]]:
    """Resolve saved family identities, falling back to older UUID-only settings."""
    retained = definitions.get(str(group.group_id), {})
    # A set, as every saved identity and task row is checked against the group's tasks.
    listed = set(group.task_ids)
    identities = {
        UUID(task_id): (family[0], family[1])
        for task_id, family in retained.get("task_families", {}).items()
        if UUID(task_id) in listed
    }
    return {
        r[0].task_id: (r[0].org, r[0].name) for r in tasks if r[0].task_id in listed
    } | identities


def _visible_aliases(
    selected: dict[UUID, tuple[str, str]], tasks: list[Task], saved: list[Any]
) -> dict[tuple[str, str], str]:
    """Replace only explicitly unreadable aliases; retain deleted saved identities."""
    unreadable = {row[0].task_id for row in saved if not row[1]}
    visible: dict[tuple[str, str], str] = {}
    for task in tasks:
        visible.setdefault((task.org, task.name), str(task.task_id))
    return {
        family: visible[family]
        if task_id in unreadable and family in visible
        else str(task_id)
        for task_id, family in selected.items()
    }


def group_unavailable(
    group: LeaderboardComparisonGroup,
    selected: dict[UUID, tuple[str, str]],
    visible: set[tuple[str, str]],
    run_ids: set[UUID],
) -> bool:
    """Apply one family/run availability rule to editor masking and score reads."""
    if group.legacy:
        return False
    families = [selected.get(task_id) for task_id in group.task_ids]
    # Dropping unavailable required tasks could rank an incomplete comparison.
    # The same rule masks private identifiers before serializing editor settings.
    return (
        # Saves refuse an empty group, so only removed members can empty one.
        not group.task_ids
        or None in families
        or len(set(families)) != len(group.task_ids)
        or not set(families) <= visible
        or (group.run_group_ids is not None and not set(group.run_group_ids) <= run_ids)
    )


@overload
async def read_groups(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    summary_only: Literal[False] = False,
    legacy: BenchmarkLeaderboardSettings | None = None,
) -> LeaderboardGroupsRead:
    """Read editor choices and their optimistic write token."""
    ...


@overload
async def read_groups(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    summary_only: Literal[True],
    legacy: BenchmarkLeaderboardSettings | None = None,
) -> LeaderboardGroupsSummary:
    """Read visible group metadata without scoring or editor choices."""
    ...


async def read_groups(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    summary_only: bool = False,
    legacy: BenchmarkLeaderboardSettings | None = None,
) -> LeaderboardGroupsRead | LeaderboardGroupsSummary:
    """Expose visible task families and observed allowed-value choices with a token."""
    _slots, runs = await _group_inputs(session, benchmark, principal)
    families: dict[tuple[str, str], dict[str, Any]] = {}
    stored = await benchmark_owner(benchmark).definitions(session)
    groups = saved_groups(stored)
    saved_ids = {tid for group in groups for tid in group.task_ids}
    visible_tasks = await visible_benchmark_group_tasks(session, benchmark, principal)
    visible_families = {(task.org, task.name) for task in visible_tasks}
    saved_rows = (
        await fetch_rows(
            session,
            sa.select(
                Task,
                _group_task_access(benchmark, principal),
            ).where(Task.task_id == sa.any_(uuid_array(saved_ids))),
        )
        if saved_ids
        else []
    )
    saved = [
        r for r in saved_rows if r[1] and (r[0].org, r[0].name) in visible_families
    ]
    definitions = saved_definitions(stored)
    by_task = {row[0].task_id: row for row in saved_rows}
    chosen_families = {
        task_id: family
        for group in groups
        for task_id, family in selected_families(
            definitions, group, group_rows(group, by_task)
        ).items()
    }
    members = await benchmark_member_families(session, benchmark)
    # Review finding (PR 1472, a save made while a member is out drops its id, so
    # re-adding it does not re-select it) is the owner's rule: a removed task behaves as
    # if it was never there, so a save stores what the editor shows.
    groups = [without_removed_members(g, chosen_families, members) for g in groups]
    aliases = _visible_aliases(chosen_families, visible_tasks, saved_rows)
    visible_groups = [
        g.model_copy(
            update={
                "task_ids": [],
                "run_group_ids": [],
                "harness_versions": {},
                "harness_models": {},
                "unavailable": True,
            }
        )
        if group_unavailable(
            g, chosen_families, visible_families, {r[0].group_id for r in runs}
        )
        else g.model_copy(
            update={
                "task_ids": [
                    UUID(aliases[chosen_families[task_id]]) for task_id in g.task_ids
                ]
            }
        )
        for g in groups
    ]
    choices = visible_tasks + [r[0] for r in saved]
    if summary_only:
        return LeaderboardGroupsSummary(
            archived=benchmark.archived_at is not None,
            groups=visible_groups,
            workflows=workflow_descriptor(choices),
        )
    # Built only here: every open reader takes the summary after a group save.
    evidence = benchmark_evidence(benchmark, principal)
    # Members first, in member order; a saved row only adds versions to its family.
    for task in choices:
        family = families.setdefault(
            (task.org, task.name),
            {
                "task_id": aliases.get((task.org, task.name), str(task.task_id)),
                "task_name": task.name,
                "org": task.org,
                "versions": [],
            },
        )
        family["versions"] = sorted(set(family["versions"]) | {task.version})
    counted = sa.select(evidence.c.round_pool, sa.func.count()).group_by(
        evidence.c.round_pool
    )
    eligible_counts = {
        pool: count for pool, count in (await session.execute(counted)).all()
    }
    harness_versions, harness_models = await observed_harness_choices(session, evidence)
    legacy = legacy or await read_settings(session, benchmark, principal)
    return LeaderboardGroupsRead(
        version=canonical_run_group_digest(
            {
                "groups": [g.model_dump(mode="json") for g in groups],
                "legacy": legacy.version,
            }
        ),
        archived=benchmark.archived_at is not None,
        groups=visible_groups,
        tasks=[LeaderboardGroupTaskChoice.model_validate(f) for f in families.values()],
        run_groups=[
            LeaderboardGroupRunChoice(
                group_id=r[0].group_id,
                created_at=r[0].created_at,
                eligible_trials=eligible_counts.get(str(r[0].group_id), 0),
            )
            for r in runs
        ],
        task_versions=sorted({v for f in families.values() for v in f["versions"]}),
        harness_versions=harness_versions,
        harness_models=harness_models,
        workflows=workflow_descriptor(choices),
    )


async def observed_configurations(
    session: AsyncSession, evidence: sa.CTE
) -> Sequence[sa.Row[Any]]:
    """Each distinct harness, version, model, effort and digest *evidence* ran."""
    config = evidence.c.config
    rows = await session.execute(
        sa.select(
            config["harness"].astext.label("harness"),
            config["harness_version"].astext.label("harness_version"),
            config["model_provider"].astext.label("model_provider"),
            config["model_name"].astext.label("model_name"),
            config["reasoning_effort"].astext.label("reasoning_effort"),
            evidence.c.config_digest.label("config_digest"),
        ).distinct()
    )
    return rows.all()


async def observed_harness_choices(
    session: AsyncSession, evidence: sa.CTE
) -> tuple[dict[str, list[str]], HarnessModels]:
    """The choices `harness_choices` names, read from *evidence*."""
    return harness_choices(await observed_configurations(session, evidence))


def harness_choices(
    configurations: Sequence[sa.Row[Any]],
) -> tuple[dict[str, list[str]], HarnessModels]:
    """The harness versions and [provider, model] pairs run on each, which the editor
    offers and `validate_groups` checks saved lists against."""
    versions: dict[str, set[str]] = defaultdict(set)
    models: dict[str, dict[str, set[tuple[str, str]]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for harness, version, provider, model, *_ in configurations:
        versions[harness].add(version)
        if provider is not None and model is not None:
            models[harness][version].add((provider, model))
    return {h: sorted(v) for h, v in sorted(versions.items())}, {
        h: {v: sorted(pairs) for v, pairs in sorted(by_version.items())}
        for h, by_version in sorted(models.items())
    }


async def write_groups(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    body: LeaderboardGroupsWrite,
) -> LeaderboardGroupsRead:
    """Validate and replace comparison settings under the benchmark row lock."""
    current = await read_groups(session, benchmark, principal)
    if current.version != body.version:
        raise CustomBenchmarkConflict(
            "leaderboard settings changed; reload settings and try again"
        )
    validate_groups(current, body.groups)
    owner = benchmark_owner(benchmark)
    rows = {
        row.group_id: row
        for row in await session.scalars(
            sa.select(LeaderboardGroup).where(owner.holds())
        )
    }
    changed = False
    for position, g in enumerate(body.groups):
        definition = stored_definition(g, current.tasks)
        row = rows.pop(g.group_id, None)
        if row is None:
            session.add(owner.row(g.group_id, position, definition))
            changed = True
            continue
        changed |= row.position != position or (
            not g.unavailable and row.definition != definition
        )
        row.position = position
        # An unavailable group keeps its stored definition, which the viewer cannot see.
        if not g.unavailable:
            row.definition = definition
    for row in rows.values():
        await session.delete(row)
        changed = True
    benchmark.updated_at = datetime.now(UTC)
    await session.flush()
    if changed:
        from ge_api.services.live_changes import notify_comparison_definition

        await notify_comparison_definition(
            session, benchmark.benchmark_id, benchmark=benchmark
        )
    return await read_groups(session, benchmark, principal)


def _shared(group: LeaderboardComparisonGroup | None) -> dict[str, Any] | None:
    """*group*'s comparison fields alone, whatever subclass carries them."""
    if group is None:
        return None
    return group.model_dump(include=set(LeaderboardComparisonGroup.model_fields))


def validate_groups(
    current: LeaderboardGroupsRead, groups: list[LeaderboardComparisonGroup]
) -> None:
    """Refuse foreign choices and malformed comparisons without changing evidence."""
    # Case-insensitive names keep the group dropdown unambiguous.
    if len({g.group_id for g in groups}) != len(groups) or len(
        {g.name.strip().casefold() for g in groups}
    ) != len(groups):
        raise CustomBenchmarkInvalid("use unique group names and identities")
    prior = {g.group_id: g for g in current.groups}
    visible_runs = {str(r.group_id) for r in current.run_groups}
    tasks = {str(t.task_id) for t in current.tasks}
    allowed = {
        harness: set(versions) for harness, versions in current.harness_versions.items()
    }
    for saved in current.groups:
        if not saved.unavailable:
            for harness, versions in saved.harness_versions.items():
                allowed.setdefault(harness, set()).update(versions)
    observed_models: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for listed in (current.harness_models, *(s.harness_models for s in current.groups)):
        for harness, by_version in listed.items():
            for version, pairs in by_version.items():
                observed_models[harness, version].update(pairs)
    for group in groups:
        group.name = group.name.strip()
        if group.unavailable:
            # Compared by the shared fields: a dataset's saved group is a subclass the
            # body is not, and pydantic models of two classes never compare equal.
            if _shared(prior.get(group.group_id)) == _shared(group):
                continue
            raise CustomBenchmarkInvalid(
                "group evidence is unavailable; choose visible tasks and runs"
            )
        if not group.name:
            raise CustomBenchmarkInvalid("group name must not be blank")
        if group.legacy:
            # The legacy flag selects the old scorer, which ignores explicit filters.
            # Customizing replaces the flag so edited filters take effect.
            if not any(
                group.model_dump(exclude={"name", "group_id"})
                == before.model_dump(exclude={"name", "group_id"})
                for before in current.groups
                if before.legacy
            ):
                raise CustomBenchmarkInvalid(
                    "legacy comparisons must preserve their original settings"
                )
            continue
        if (
            not group.task_ids
            or len(set(group.task_ids)) != len(group.task_ids)
            or not set(map(str, group.task_ids)) <= tasks
        ):
            raise CustomBenchmarkInvalid("select unique visible task families")
        if group.task_version_from > group.task_version_to:
            raise CustomBenchmarkInvalid("task version From must not exceed To")
        if group.run_group_ids is not None and (
            not group.run_group_ids
            or len(set(group.run_group_ids)) != len(group.run_group_ids)
            or not set(map(str, group.run_group_ids)) <= visible_runs
        ):
            raise CustomBenchmarkInvalid("select visible contributing run groups")
        if not group.harness_versions or any(
            not versions or len(set(versions)) != len(versions)
            for versions in group.harness_versions.values()
        ):
            raise CustomBenchmarkInvalid(
                "select allowed harnesses and at least one version per harness"
            )
        for harness, versions in group.harness_versions.items():
            if not set(versions) <= allowed.get(harness, set()):
                raise CustomBenchmarkInvalid("select observed harness versions")
        group.harness_models = _allowed_model_lists(group)
        if any(
            not pairs or not set(pairs) <= observed_models[harness, version]
            for harness, by_version in group.harness_models.items()
            for version, pairs in by_version.items()
        ):
            raise CustomBenchmarkInvalid(
                "select observed models, at least one per listed harness version"
            )


def _allowed_model_lists(group: LeaderboardComparisonGroup) -> HarnessModels:
    """*group*'s model lists for the versions it allows, each model once; a list for a
    version the group does not allow is dropped."""
    lists = {
        harness: {
            version: list(dict.fromkeys(pairs))
            for version, pairs in by_version.items()
            if version in group.harness_versions.get(harness, [])
        }
        for harness, by_version in group.harness_models.items()
    }
    return {harness: by_version for harness, by_version in lists.items() if by_version}


async def _version_vectors(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    slots: list[Any],
    runs: list[Any],
    families: dict[tuple[str, str], str],
) -> dict[str, TaskVersionVector]:
    """Reconstruct full selected revision sets, then apply matching slot overrides."""
    revisions: dict[str, dict[UUID, tuple[str, int, str]]] = defaultdict(dict)
    snapshots = await fetch_rows(
        session,
        sa.select(BenchmarkMembershipSnapshot).where(
            BenchmarkMembershipSnapshot.benchmark_id == benchmark.benchmark_id,
            BenchmarkMembershipSnapshot.digest.in_(
                {r[0].benchmark_snapshot_digest for r in runs}
            ),
        ),
    )
    snapshot_members = {r[0].digest: r[0].members for r in snapshots}
    snapshot_ids = {
        UUID(m["task_id"]) for snapshot in snapshot_members.values() for m in snapshot
    }
    snapshot_tasks = (
        {
            str(r[0].task_id): r[0]
            for r in await fetch_rows(
                session,
                sa.select(Task).where(
                    Task.task_id == sa.any_(uuid_array(snapshot_ids))
                ),
            )
        }
        if snapshot_ids
        else {}
    )
    for run_record in runs:
        run = run_record[0]
        for member in snapshot_members.get(run.benchmark_snapshot_digest, []):
            task = snapshot_tasks.get(member["task_id"])
            if task and (task.org, task.name) in families:
                revisions[str(run.group_id)][task.task_id] = (
                    families[(task.org, task.name)],
                    task.version,
                    member["task_digest"],
                )
    for slot_record in slots:
        gid, task, digest = slot_record[:3]
        if (task.org, task.name) in families:
            revisions[str(gid)][task.task_id] = (
                families[(task.org, task.name)],
                task.version,
                digest,
            )
    vectors: dict[str, TaskVersionVector] = defaultdict(dict)
    for gid, members in revisions.items():
        families_versions: dict[str, set[tuple[int, str]]] = defaultdict(set)
        for family, version, digest in members.values():
            families_versions[family].add((version, digest))
        vectors[gid] = {
            family: sorted(versions) for family, versions in families_versions.items()
        }
    return vectors


#: The exclusions that count what lies outside a group's own tasks, whose change marks
#: no board of the group; every other one is of its own tasks' attempts.
RUN_NOT_SELECTED = "Run group not selected"
FAMILY_NOT_SELECTED = "Task family not selected"
RUNS_UNGRADED = "Runs without eligible graded attempts"
OUTSIDE = frozenset({RUN_NOT_SELECTED, FAMILY_NOT_SELECTED, RUNS_UNGRADED})


def outside_exclusions(
    attempts: Iterable[tuple[str, tuple[str, str] | None, int]],
    families: Collection[tuple[str, str]],
    selected_runs: Collection[str] | None,
    *,
    run_pools: bool = True,
) -> dict[str, int]:
    """The `OUTSIDE` counts over each pool's *attempts* per family that ran (None for a
    run with none), in the order `_exclusion` tests them and as `group_page` counts."""
    counts: Counter[str] = Counter({RUNS_UNGRADED: 0} if run_pools else {})
    for pool, family, count in attempts:
        if selected_runs is not None and pool not in selected_runs:
            if family is not None:
                counts[RUN_NOT_SELECTED] += count
        elif family is None:
            counts[RUNS_UNGRADED] += 1
        elif family not in families:
            counts[FAMILY_NOT_SELECTED] += count
    return dict(counts)


def _exclusion(
    evidence: sa.FromClause,
    families: sa.FromClause,
    group: LeaderboardComparisonGroup,
    selected_runs: set[str] | None,
    *,
    automatic: bool = False,
) -> sa.ColumnElement[str | None]:
    """The saved run, task, version, harness and model boundaries one execution fails
    first, in this order, or NULL when admitted; a missing value fails its boundary."""
    allowed = sa.literal(group.harness_versions, JSONB)
    harness = evidence.c.config["harness"].astext
    version = evidence.c.config["harness_version"].astext
    # The version's pairs as {provider, model} objects, NULL when it lists none; object
    # containment matches both fields, where array containment admits a repeated string.
    pairs = {
        name: {
            release: [{"provider": p, "model": m} for p, m in entries]
            for release, entries in by_version.items()
        }
        for name, by_version in group.harness_models.items()
    }
    listed = sa.type_coerce(
        sa.type_coerce(
            sa.literal(pairs, JSONB).op("->", return_type=JSONB)(harness),
            JSONB,
        ).op("->", return_type=JSONB)(version),
        JSONB,
    )
    model = sa.func.jsonb_build_array(
        sa.func.jsonb_build_object(
            "provider",
            evidence.c.config["model_provider"].astext,
            "model",
            evidence.c.config["model_name"].astext,
        )
    )

    def fails(admits: sa.ColumnElement[bool]) -> sa.ColumnElement[bool]:
        """A NULL run, version, harness or listed model fails; no list holds one."""
        return sa.func.coalesce(admits, False).is_(False)

    cases: list[tuple[sa.ColumnElement[bool], str]] = [
        (
            sa.literal(selected_runs is not None)
            & fails(evidence.c.round_pool.in_(sorted(selected_runs or [""]))),
            RUN_NOT_SELECTED,
        ),
        (families.c.alias.is_(None), FAMILY_NOT_SELECTED),
        (
            fails(
                evidence.c.executed_version.between(
                    group.task_version_from, group.task_version_to
                )
            ),
            "Task version outside range",
        ),
    ]
    if automatic:
        return sa.case(*cases)
    return sa.case(
        *cases,
        (fails(allowed.has_key(harness)), "Harness not allowed"),
        (
            fails(
                sa.type_coerce(
                    allowed.op("->", return_type=JSONB)(harness), JSONB
                ).has_key(version)
            ),
            "Harness version not allowed",
        ),
        (fails(listed.is_(None) | listed.contains(model)), "Model not allowed"),
    )


def selected_family_rows(families: dict[tuple[str, str], str]) -> sa.TableValuedAlias:
    """Bind a selected-family relation once without expanding per-family parameters."""
    return (
        sa.func.jsonb_to_recordset(
            sa.literal(
                [
                    {"org": org, "name": name, "alias": alias}
                    for (org, name), alias in families.items()
                ],
                JSONB,
            )
        )
        .table_valued(
            sa.column("org", sa.Text),
            sa.column("name", sa.Text),
            sa.column("alias", sa.Text),
        )
        .render_derived(name="selected_families", with_types=True)
    )


def classify_executions(
    evidence: sa.FromClause,
    families: dict[tuple[str, str], str],
    group: LeaderboardComparisonGroup,
    selected_runs: set[str] | None,
    *,
    family_rows: sa.FromClause | None = None,
    automatic: bool = False,
) -> sa.Select[Any]:
    """`evidence` (task_org, family_name, executed_version, round_pool, config) with
    each row's `task_key` and the boundary it fails first as `exclusion`."""
    if family_rows is None:
        family_rows = selected_family_rows(families)
    return (
        sa.select(
            evidence,
            family_rows.c.alias.label("task_key"),
            _exclusion(
                evidence, family_rows, group, selected_runs, automatic=automatic
            ).label("exclusion"),
        )
        .select_from(evidence)
        .outerjoin(
            family_rows,
            sa.and_(
                family_rows.c.org == evidence.c.task_org,
                family_rows.c.name == evidence.c.family_name,
            ),
        )
    )


def _partitions(
    group: LeaderboardComparisonGroup,
    vectors: dict[str, TaskVersionVector],
    runs: list[Any],
) -> dict[str, tuple[str, str]]:
    """Each visible run group's partition id and label: one partition, or one per
    revision set when the group keeps task versions separate."""
    partitions = {}
    for run in runs:
        dimensions: dict[str, Any] = {}
        parts = []
        if group.task_versions == "separate":
            vector = vectors.get(str(run[0].group_id), {})
            dimensions["task_versions"] = vector
            numeric_versions = {
                version for revisions in vector.values() for version, _ in revisions
            }
            version_label = (
                f"Task v{next(iter(numeric_versions))}"
                if len(numeric_versions) == 1
                else "Mixed task versions"
            )
            revision_label = canonical_run_group_digest(vector)[7:15]
            parts.append(f"{version_label} · revision set {revision_label}")
        pid = canonical_run_group_digest(
            {"group_id": str(group.group_id), **dimensions}
        )
        partitions[str(run[0].group_id)] = (
            pid,
            " · ".join(parts) or "All allowed values combined",
        )
    return partitions


def projected_configuration_id(config_key: str) -> str:
    """The comparison configuration id of a (provider, model, effort) key."""
    provider, model, effort = json.loads(config_key)
    return canonical_run_group_digest(
        {"model_provider": provider, "model_name": model, "reasoning_effort": effort}
    )


def merged_field_label(
    documents: Sequence[Mapping[str, Any]], field: str
) -> str | None:
    """Single value when every document agrees on *field*, else `Mixed (...)`."""
    values = {document.get(field) for document in documents}
    if len(values) == 1:
        value = next(iter(values))
        return None if value is None else str(value)
    return mixed_label(str(value or "Unspecified") for value in values)


def merge_original_configurations(
    row: BenchmarkLeaderboardRow,
    configs: list[Any],
    observed: Mapping[str, Sequence[str]],
) -> None:
    """Show the originals one projected identity merges, and mark what differs; each
    shows the level its own digest ran at (`observed`, by digest)."""
    originals = {digest: config for digest, config in configs}
    row.original_configurations = [
        {
            "configuration_id": key,
            **public_configuration(
                value,
                [],
                levels=logged_levels(
                    value.get("harness"), value.get("model_name"), observed.get(key, ())
                ),
                # Display only: the digest below drops it (`_DISPLAY_ONLY_FIELDS`).
            ).model_dump(mode="json"),
        }
        for key, value in sorted(originals.items())
    ]
    documents = list(originals.values())
    for field in ("harness", "harness_version", "model_quantization"):
        if len({document.get(field) for document in documents}) > 1:
            setattr(row.configuration, field, merged_field_label(documents, field))
    included_digests = {
        e.configuration_id or row.configuration_id for e in row.evidence if e.included
    }
    included_docs = {
        digest: doc for digest, doc in originals.items() if digest in included_digests
    }
    if included_docs:
        included_levels = {
            level
            for digest, doc in included_docs.items()
            for level in logged_levels(
                doc.get("harness"), doc.get("model_name"), observed.get(digest, ())
            )
        }
        row.with_included_effort(
            effective_effort(row.configuration.reasoning_effort, included_levels)
        )
    parameters = [round_model_parameters(document) for document in documents]
    if parameters:
        row.configuration.model_parameters = (
            parameters[0]
            if all(value == parameters[0] for value in parameters)
            else None
        )
    variants = [document.get("model_load_settings") for document in documents]
    if any(value != variants[0] for value in variants[1:]):
        row.configuration.model_load_settings = None
    # Review finding shown invalid (2026-11-12): continuation is never "Mixed" here by
    # design. It is each task's own setting, outside a round's identity
    # (`ROUND_EXCLUDED_PATHS`), so a row names none and each run shows its own note.
    agent_options = [document["agent_options"] for document in documents]
    row.configuration.agent_options = {
        key: agent_options[0][key]
        if all(
            key in option and option[key] == agent_options[0].get(key)
            for option in agent_options
        )
        else "Mixed"
        for key in set().union(*(option.keys() for option in agent_options))
    }
    row.configuration.digest = public_evaluation_configuration_digest(
        row.configuration.model_dump(
            mode="json",
            exclude={"digest", "judges"}
            | {
                field
                for field in ("model_parameters", "model_load_settings")
                if getattr(row.configuration, field) is None
            },
        )
    )


async def comparison_leaderboard(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    group: LeaderboardComparisonGroup,
    partition_id: str | None,
    limit: int,
    offset: int,
    *,
    include_usage: bool = True,
    sort: Sequence[SortKey] = (),
    evidence: sa.CTE | None = None,
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage:
    """Filter *evidence* (stored eligible attempts when None) in SQL and score the
    chosen partition there, keeping each attempt's configuration as provenance."""
    if principal is None:
        # Review (PR 4132, -O): store_reader_group_pages returns before scoring
        # without a fold. _group_pages passes that fold to every partition.
        assert evidence is not None
        slots, runs = await _group_inputs(session, benchmark, None)
    else:
        live, slots, runs = await benchmark_group_evidence(
            session, benchmark, principal
        )
        if evidence is None:
            evidence = live

    async def partitions(families: dict[tuple[str, str], str]) -> dict[str, Any]:
        """One partition per run, or per revision set for `separate` versions."""
        vectors = await _version_vectors(session, benchmark, slots, runs, families)
        return _partitions(group, vectors, runs)

    return await group_page(
        session,
        principal,
        group,
        GroupEvidence(
            owner_id=benchmark.benchmark_id,
            evidence=evidence,
            runs=runs,
            visible_tasks=await visible_benchmark_group_tasks(
                session, benchmark, principal
            ),
            stored=await benchmark_owner(benchmark).definitions(session),
            partitions=partitions,
            members=await benchmark_member_families(session, benchmark),
            task_access=_group_task_access(benchmark, principal),
        ),
        partition_id,
        limit,
        offset,
        include_usage=include_usage,
        sort=sort,
        filters=filters,
    )


@dataclass(frozen=True, slots=True)
class GroupEvidence:
    """What one owner's group scores: its eligible attempts, the runs that are its
    pools (none for a dataset, whose pool is shared), and the tasks its viewer sees."""

    owner_id: UUID
    evidence: sa.CTE
    runs: list[Any]
    visible_tasks: list[Task]
    stored: list[dict[str, Any]]
    #: Each pool's partition id and label, given the chosen families' aliases.
    partitions: Callable[[dict[tuple[str, str], str]], Awaitable[dict[str, Any]]]
    #: Whether each pool is a run, which the run-only boundaries and counts name.
    run_pools: bool = True
    #: Member families; a saved task outside them is dropped. None for a dataset.
    members: frozenset[tuple[str, str]] | None = None
    #: Benchmark task access for saved aliases. Datasets use the principal.
    task_access: sa.ColumnElement[bool] | None = None
    #: The automatic dataset group admits every harness, version and model.
    automatic: bool = False


async def group_page(
    session: AsyncSession,
    principal: Principal | None,
    group: LeaderboardComparisonGroup,
    source: GroupEvidence,
    partition_id: str | None,
    limit: int,
    offset: int,
    *,
    include_usage: bool = True,
    sort: Sequence[SortKey] = (),
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage:
    """Score the chosen partition, keeping each attempt's configuration. With no
    principal a benchmark uses its ordinary audience and a dataset uses public tasks."""
    evidence, runs = source.evidence, source.runs
    chosen = await fetch_rows(
        session,
        sa.select(
            Task,
            source.task_access
            if source.task_access is not None
            else visible_to(principal),
        ).where(Task.task_id == sa.any_(uuid_array(group.task_ids))),
    )
    definitions = saved_definitions(source.stored)
    group = without_removed_members(
        group, selected_families(definitions, group, chosen), source.members
    )
    chosen_families = selected_families(definitions, group, chosen)
    visible_families = {(task.org, task.name) for task in source.visible_tasks}
    if group_unavailable(
        group, chosen_families, visible_families, {r[0].group_id for r in runs}
    ):
        raise BenchmarkRevisionNotFound(GROUP_UNAVAILABLE)
    aliases = _visible_aliases(chosen_families, source.visible_tasks, chosen)
    # In saved order, for custom and dataset groups alike, so the keys, a round's
    # missing tasks and each row's evidence come out in the same order on every build.
    families = {
        chosen_families[task_id]: aliases[chosen_families[task_id]]
        for task_id in group.task_ids
        if task_id in chosen_families
    }
    task_keys = list(dict.fromkeys(families.values()))
    updating, stale = await scores_state(session, [UUID(key) for key in task_keys])
    selected_runs = (
        None if group.run_group_ids is None else set(map(str, group.run_group_ids))
    )
    partitions = await source.partitions(families)
    partition_ids = sa.literal(
        {pool: pid for pool, (pid, _label) in partitions.items()}, JSONB
    )
    filtered = (
        classify_executions(
            evidence, families, group, selected_runs, automatic=source.automatic
        )
        .add_columns(partition_ids[evidence.c.round_pool].astext.label("partition_id"))
        .cte("group_filtered_evidence")
    )
    excluded = (
        sa.select(filtered.c.exclusion, sa.func.count())
        .where(filtered.c.exclusion.is_not(None))
        .group_by(filtered.c.exclusion)
    )
    exclusions: Counter[str] = Counter(
        {reason: count for reason, count in (await session.execute(excluded)).all()}
    )
    admitted = filtered.c.exclusion.is_(None)
    labels = {pid: label for pid, label in partitions.values()}
    options = sorted(
        (
            LeaderboardGroupPartition(
                partition_id=pid,
                label=labels[pid],
                run_group_ids=(
                    sorted(UUID(pool) for pool in pools) if source.run_pools else []
                ),
                covered_tasks=covered,
                task_count=len(task_keys),
                eligible_trials=count,
            )
            for pid, pools, covered, count in await session.execute(
                sa.select(
                    filtered.c.partition_id,
                    sa.func.array_agg(sa.distinct(filtered.c.round_pool)),
                    sa.func.count(sa.distinct(filtered.c.task_key)),
                    sa.func.count(),
                )
                .where(admitted)
                .group_by(filtered.c.partition_id)
            )
        ),
        key=lambda option: option.label,
    )
    selected = partition_id or (options[0].partition_id if options else None)
    if partition_id and partition_id not in {o.partition_id for o in options}:
        raise BenchmarkRevisionNotFound(UNKNOWN_PARTITION)
    config = filtered.c.config
    samples = (
        sa.select(
            filtered,
            sa.cast(
                sa.func.jsonb_build_array(
                    config["model_provider"],
                    config["model_name"],
                    config["reasoning_effort"],
                ),
                sa.Text,
            ).label("config_key"),
            filtered.c.task_id.label("executed_task_id"),
            filtered.c.config_digest.label("original_config_digest"),
            sa.literal(0).label("match_order"),
        )
        .where(admitted, filtered.c.partition_id == (selected or ""))
        .cte("group_samples")
    )
    scored = await score_samples(session, samples, task_keys)
    merged: dict[str, list[Any]] = defaultdict(list)
    for key, digest, document in await session.execute(
        sa.select(
            samples.c.config_key, samples.c.original_config_digest, samples.c.config
        ).distinct()
    ):
        merged[key].append((digest, document))
    aggregated = []
    for key, configuration in scored.items():
        row = leaderboard_row(
            projected_configuration_id(key),
            configuration,
            task_keys,
            include_pass_at_1=True,
            # A shared pool is no run: every attempt's round is the owner's pool.
            round_group=None if source.run_pools else source.owner_id,
        )
        # Review finding (PR 1140, a vanished provenance key indexes an empty list) is
        # invalid: with no rows both lists are empty, so neither `[0]` is evaluated and
        # the row keeps its own configuration; the status read first marks it updating.
        merge_original_configurations(row, merged[key], configuration.observed)
        aggregated.append(row)
    ranked = rank_rows(aggregated)
    progress = incomplete_rows(aggregated)
    visible = [*source.visible_tasks, *(task for task, allowed in chosen if allowed)]
    keys = set(task_keys)
    roots = sample_roots(scored)
    workflows = await scored_workflows(
        session,
        (t for t in visible if str(t.task_id) in keys),
        [*ranked, *progress],
        roots,
    )
    ranked = filtered_rows(ranked, filters)
    progress = filtered_rows(progress, filters)
    page = await order_page(
        session,
        ranked,
        roots,
        sort,
        offset=offset,
        limit=limit,
        include_usage=include_usage,
        incomplete=progress,
    )
    # Review finding (each statement re-reads the stored CTE) answered by measurement:
    # on Cloud SQL, c01beb85's three group pages read 1.65/0.91/1.14 s against main's
    # 2.09/2.61/1.45 s with identical output; the reads stay apart until one is slow.
    if source.run_pools:
        eligible_run_ids = set(
            await session.scalars(sa.select(evidence.c.round_pool).distinct())
        )
        exclusions[RUNS_UNGRADED] = sum(
            str(run[0].group_id) not in eligible_run_ids
            for run in runs
            if selected_runs is None or str(run[0].group_id) in selected_runs
        )
    return BenchmarkLeaderboardPage(
        items=page,
        total=len(ranked),
        limit=limit,
        offset=offset,
        benchmark_id=source.owner_id,
        group_id=group.group_id,
        partition_id=selected,
        partitions=options,
        exclusions=dict(exclusions),
        revision=canonical_run_group_digest(group.model_dump(mode="json")),
        revisions=[],
        incomplete=progress,
        unresolved_group_ids=[],
        ignore_task_versions=group.task_versions == "combine",
        scores_updating=updating,
        scores_stale=stale,
        workflows=workflows,
    ).with_scored(
        [*ranked, *progress],
        task_keys,
        [
            pool
            for pool, (pid, _label) in partitions.items()
            if pid == selected and (selected_runs is None or pool in selected_runs)
        ]
        if source.run_pools
        else None,
    )
