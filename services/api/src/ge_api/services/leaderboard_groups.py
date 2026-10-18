"""Saved comparison filters project eligible evidence without changing its source."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any, Literal, overload
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CustomBenchmark,
    CustomBenchmarkTask,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    Trial,
)
from ge_api.leaderboard_budget import MAX_AGGREGATION_CELLS, ReadBudget, capacity_error
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardSettings,
    LeaderboardComparisonGroup,
    LeaderboardGroupPartition,
    LeaderboardGroupRunChoice,
    LeaderboardGroupsRead,
    LeaderboardGroupsSummary,
    LeaderboardGroupsWrite,
    LeaderboardGroupTaskChoice,
)
from ge_api.services.benchmark_access import benchmark_evaluation_access
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
)
from ge_api.services.dataset_leaderboard import (
    eligible_round_trials,
)
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    aggregate_configuration,
    rank_rows,
)
from ge_api.services.leaderboard_settings import read_settings
from ge_api.services.leaderboard_usage import populate_usage
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.visibility import run_group_evidence_allowed, visible_to
from ge_core.ports.identity import Principal

LEGACY_GROUP_ID = UUID(int=0)
TaskVersionVector = dict[str, list[tuple[int, str]]]


def saved_groups(benchmark: CustomBenchmark) -> list[LeaderboardComparisonGroup]:
    """Represent an untouched benchmark with its exact legacy comparison."""
    return (
        [
            LeaderboardComparisonGroup.model_validate(g)
            for g in benchmark.leaderboard_groups
        ]
        if benchmark.leaderboard_groups is not None
        else [
            LeaderboardComparisonGroup(
                group_id=LEGACY_GROUP_ID, name="Group 1", legacy=True
            )
        ]
    )


async def _evidence(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    budget: ReadBudget,
    *,
    include_trials: bool = True,
) -> tuple[list[dict[str, Any]], list[Any], list[Any]]:
    """Read visible runs, pinned task families and eligible lineage leaves."""
    scope = (
        RunGroup.custom_benchmark_id == benchmark.benchmark_id,
        benchmark_evaluation_access(principal),
        run_group_evidence_allowed(principal),
    )
    runs = await budget.read(
        session,
        sa.select(RunGroup)
        .where(*scope)
        .order_by(RunGroup.created_at, RunGroup.group_id),
    )
    slots = await budget.read(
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
    if not include_trials:
        return [], slots, runs
    eligible = eligible_round_trials(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal),
        rank_samples=True,
        include_run_metrics=False,
    )
    rows = [
        dict(r._mapping)
        for r in await budget.read(
            session,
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
            .join(Task, Task.task_id == Trial.task_id),
        )
    ]
    return rows, slots, runs


async def _visible_tasks(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    slots: list[Any],
    budget: ReadBudget,
) -> list[Task]:
    """Read the task families visible through current membership or authorized slots."""
    tasks = await budget.read(
        session,
        sa.select(Task).where(
            visible_to(principal),
            sa.or_(
                Task.task_id.in_({r[1].task_id for r in slots}),
                Task.task_id.in_(
                    sa.select(CustomBenchmarkTask.task_id).where(
                        CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
                    )
                ),
            ),
        ),
    )
    return [r[0] for r in tasks]


def _selected_families(
    benchmark: CustomBenchmark, group: LeaderboardComparisonGroup, tasks: list[Any]
) -> dict[UUID, tuple[str, str]]:
    """Resolve saved family identities, falling back to older UUID-only settings."""
    retained = next(
        (
            g
            for g in benchmark.leaderboard_groups or []
            if g["group_id"] == str(group.group_id)
        ),
        {},
    )
    identities = {
        UUID(task_id): (family[0], family[1])
        for task_id, family in retained.get("task_families", {}).items()
        if UUID(task_id) in group.task_ids
    }
    return {
        r[0].task_id: (r[0].org, r[0].name)
        for r in tasks
        if r[0].task_id in group.task_ids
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
        None in families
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
    budget: ReadBudget | None = None,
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
    budget: ReadBudget | None = None,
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
    budget: ReadBudget | None = None,
    legacy: BenchmarkLeaderboardSettings | None = None,
) -> LeaderboardGroupsRead | LeaderboardGroupsSummary:
    """Expose visible task families and observed allowed-value choices with a token."""
    budget = budget or ReadBudget()
    rows, slots, runs = await _evidence(
        session, benchmark, principal, budget, include_trials=not summary_only
    )
    eligible_counts = Counter(row["round_pool"] for row in rows)
    families: dict[tuple[str, str], dict[str, Any]] = {}
    saved_ids = {tid for group in saved_groups(benchmark) for tid in group.task_ids}
    visible_tasks = await _visible_tasks(session, benchmark, principal, slots, budget)
    visible_families = {(task.org, task.name) for task in visible_tasks}
    saved_rows = (
        await budget.read(
            session,
            sa.select(Task, visible_to(principal)).where(Task.task_id.in_(saved_ids)),
        )
        if saved_ids
        else []
    )
    saved = [
        r for r in saved_rows if r[1] and (r[0].org, r[0].name) in visible_families
    ]
    selected_families = {
        task_id: family
        for group in saved_groups(benchmark)
        for task_id, family in _selected_families(benchmark, group, saved_rows).items()
    }
    aliases = _visible_aliases(selected_families, visible_tasks, saved_rows)
    visible_groups = [
        g.model_copy(
            update={
                "task_ids": [],
                "run_group_ids": [],
                "harness_versions": {},
                "unavailable": True,
            }
        )
        if group_unavailable(
            g, selected_families, visible_families, {r[0].group_id for r in runs}
        )
        else g.model_copy(
            update={
                "task_ids": [
                    UUID(aliases[selected_families[task_id]]) for task_id in g.task_ids
                ]
            }
        )
        for g in saved_groups(benchmark)
    ]
    if summary_only:
        return LeaderboardGroupsSummary(
            archived=benchmark.archived_at is not None, groups=visible_groups
        )
    for task in [r[0] for r in saved] + visible_tasks:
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
    harnesses: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        harnesses[row["config"]["harness"]].add(row["config"]["harness_version"])
    legacy = legacy or await read_settings(session, benchmark, principal, budget)
    groups = saved_groups(benchmark)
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
                eligible_trials=eligible_counts[str(r[0].group_id)],
            )
            for r in runs
        ],
        task_versions=sorted({v for f in families.values() for v in f["versions"]}),
        harness_versions={h: sorted(v) for h, v in sorted(harnesses.items())},
    )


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
    retained = {g["group_id"]: g for g in benchmark.leaderboard_groups or []}
    tasks = {str(t.task_id): t for t in current.tasks}
    benchmark.leaderboard_groups = [
        retained[str(g.group_id)]
        if g.unavailable
        else {
            **g.model_dump(mode="json"),
            "task_families": {
                str(task_id): [
                    tasks[str(task_id)].org,
                    tasks[str(task_id)].task_name,
                ]
                for task_id in g.task_ids
            },
        }
        for g in body.groups
    ]
    benchmark.updated_at = datetime.now(UTC)
    await session.flush()
    return await read_groups(session, benchmark, principal)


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
    for group in groups:
        group.name = group.name.strip()
        if group.unavailable:
            if prior.get(group.group_id) == group:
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


async def _version_vectors(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    slots: list[Any],
    runs: list[Any],
    families: dict[tuple[str, str], str],
    budget: ReadBudget,
) -> dict[str, TaskVersionVector]:
    """Reconstruct full selected revision sets, then apply matching slot overrides."""
    revisions: dict[str, dict[UUID, tuple[str, int, str]]] = defaultdict(dict)
    snapshots = await budget.read(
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
            for r in await budget.read(
                session, sa.select(Task).where(Task.task_id.in_(snapshot_ids))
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


def comparison_exclusion(
    source: dict[str, Any],
    families: dict[tuple[str, str], str],
    group: LeaderboardComparisonGroup,
    selected_runs: set[str] | None,
) -> str | None:
    """Apply the saved task, version, harness and run boundaries to one execution."""
    family = (source["task_org"], source["family_name"])
    config = source["config"]
    if selected_runs is not None and source["round_pool"] not in selected_runs:
        return "Run group not selected"
    if family not in families:
        return "Task family not selected"
    if (
        not group.task_version_from
        <= source["executed_version"]
        <= group.task_version_to
    ):
        return "Task version outside range"
    if config["harness"] not in group.harness_versions:
        return "Harness not allowed"
    if config["harness_version"] not in group.harness_versions[config["harness"]]:
        return "Harness version not allowed"
    return None


def _partition_rows(
    rows: list[dict[str, Any]],
    families: dict[tuple[str, str], str],
    group: LeaderboardComparisonGroup,
    vectors: dict[str, TaskVersionVector],
    selected_runs: set[str] | None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str], Counter[str]]:
    """Filter allowed evidence and project each original row into one partition."""
    partitions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    labels: dict[str, str] = {}
    exclusions: Counter[str] = Counter()
    for source in rows:
        family = (source["task_org"], source["family_name"])
        config = source["config"]
        reason = comparison_exclusion(source, families, group, selected_runs)
        if reason:
            exclusions[reason] += 1
            continue
        dimensions: dict[str, Any] = {}
        parts = []
        if group.task_versions == "separate":
            vector = vectors[source["round_pool"]]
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
        labels[pid] = " · ".join(parts) or "All allowed values combined"
        projected = {
            key: config[key]
            for key in ("model_provider", "model_name", "reasoning_effort")
        }
        record = {
            **source,
            "executed_task_id": source["task_id"],
            "task_id": UUID(families[family]),
            "task_version": source["executed_version"],
            "original_config_digest": source["config_digest"],
            "config_digest": canonical_run_group_digest(projected),
        }
        partitions[pid].append(record)
    return partitions, labels, exclusions


async def comparison_leaderboard(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    group: LeaderboardComparisonGroup,
    partition_id: str | None,
    limit: int,
    offset: int,
    *,
    include_usage: bool = True,
) -> BenchmarkLeaderboardPage:
    """Filter eligible attempts and score partitions with original provenance."""
    budget = ReadBudget()
    rows, slots, runs = await _evidence(session, benchmark, principal, budget)
    chosen = await budget.read(
        session,
        sa.select(Task, visible_to(principal)).where(Task.task_id.in_(group.task_ids)),
    )
    selected_families = _selected_families(benchmark, group, chosen)
    visible_tasks = await _visible_tasks(session, benchmark, principal, slots, budget)
    visible_families = {(task.org, task.name) for task in visible_tasks}
    if group_unavailable(
        group, selected_families, visible_families, {r[0].group_id for r in runs}
    ):
        raise BenchmarkRevisionNotFound(
            "saved tasks or runs are unavailable; edit the group to choose evidence"
        )
    aliases = _visible_aliases(selected_families, visible_tasks, chosen)
    families = {family: aliases[family] for family in selected_families.values()}
    members = {tid: "*" for tid in families.values()}
    selected_runs = (
        None if group.run_group_ids is None else set(map(str, group.run_group_ids))
    )
    vectors = await _version_vectors(session, benchmark, slots, runs, families, budget)
    partitions, labels, exclusions = _partition_rows(
        rows, families, group, vectors, selected_runs
    )
    if len(rows) * max(len(members), 1) > MAX_AGGREGATION_CELLS:
        raise capacity_error()
    options = [
        LeaderboardGroupPartition(
            partition_id=pid,
            label=labels[pid],
            run_group_ids=sorted({UUID(r["round_pool"]) for r in records}),
            covered_tasks=len({r["task_id"] for r in records}),
            task_count=len(members),
            eligible_trials=len(records),
        )
        for pid, records in sorted(partitions.items(), key=lambda item: labels[item[0]])
    ]
    selected = partition_id or (options[0].partition_id if options else None)
    if partition_id and partition_id not in partitions:
        raise BenchmarkRevisionNotFound(
            "unknown comparison partition; reload group settings"
        )
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in partitions.get(selected or "", []):
        grouped[record["config_digest"]].append(record)
    aggregated = []
    for records in grouped.values():
        row = aggregate_configuration(records, members, include_pass_at_1=True)
        originals = {r["original_config_digest"]: r["config"] for r in records}
        row.original_configurations = [
            {
                "configuration_id": key,
                **public_configuration(value, []).model_dump(mode="json"),
            }
            for key, value in sorted(originals.items())
        ]
        for field in ("harness", "harness_version", "model_quantization"):
            values = {r["config"].get(field) for r in records}
            if len(values) > 1:
                setattr(
                    row.configuration,
                    field,
                    "Mixed ("
                    + ", ".join(sorted(value or "Unspecified" for value in values))
                    + ")",
                )
        for field in ("model_parameters", "model_load_settings"):
            variants = [r["config"].get(field) for r in records]
            if any(value != variants[0] for value in variants[1:]):
                setattr(row.configuration, field, None)
        agent_options = [r["config"]["agent_options"] for r in records]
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
        aggregated.append(row)
    ranked = rank_rows(aggregated)
    if include_usage:
        await populate_usage(session, ranked[offset : offset + limit], grouped, budget)
    eligible_run_ids = {row["round_pool"] for row in rows}
    exclusions["Runs without eligible graded attempts"] = sum(
        str(run[0].group_id) not in eligible_run_ids
        for run in runs
        if selected_runs is None or str(run[0].group_id) in selected_runs
    )
    return BenchmarkLeaderboardPage(
        items=ranked[offset : offset + limit],
        total=len(ranked),
        limit=limit,
        offset=offset,
        benchmark_id=benchmark.benchmark_id,
        group_id=group.group_id,
        partition_id=selected,
        partitions=options,
        exclusions=dict(exclusions),
        revision=canonical_run_group_digest(group.model_dump(mode="json")),
        revisions=[],
        incomplete=sorted(
            (r for r in aggregated if r.mean_score is None),
            key=lambda r: (-r.covered_tasks, r.configuration_id),
        ),
        unresolved_group_ids=[],
        ignore_task_versions=group.task_versions == "combine",
    )
