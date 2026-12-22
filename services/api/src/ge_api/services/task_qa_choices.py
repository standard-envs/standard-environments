"""Saved leaderboard filters over retained executions, including unscored failures."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import leaderboard_budget
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    Trial,
)
from ge_api.leaderboard_budget import (
    LeaderboardCapacityExceeded,
    ReadBudget,
    capacity_error,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.schemas import (
    BenchmarkLeaderboardSettings,
    LeaderboardComparisonGroup,
    LeaderboardGroupsRead,
)
from ge_api.services.custom_benchmark_leaderboard import BenchmarkRevisionNotFound
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, public_reasoning_effort
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_groups import (
    _group_task_access,
    _visible_aliases,
    benchmark_member_families,
    classify_executions,
    group_rows,
    group_unavailable,
    read_groups,
    saved_definitions,
    saved_groups,
    selected_families,
    visible_benchmark_group_tasks,
    visible_run_scope,
    without_removed_members,
)
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    default_audience,
    group_comparison,
    model_group_context,
    setup_families,
)
from ge_api.services.leaderboard_settings import read_settings
from ge_api.services.leaderboard_sources import fetch_rows
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.runs import config_agent_entries
from ge_api.services.task_qa import TERMINAL_JOBS
from ge_api.services.visibility import (
    job_evidence_allowed,
    run_group_evidence_allowed,
    trial_visible_to,
)
from ge_api.task_qa_schemas import (
    MAX_SELECTED_RUNS,
    QaEvidenceFilter,
    QaEvidenceSelectionRequest,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_cli_core.models.model_shapes import SELF_HOSTED_MODEL_PREFIX
from ge_core.harbor.harness_releases import pinned_version
from ge_core.harbor.launch_options import provider_row_for_harness
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

#: Lossless run page size for scoped previews, matching `/sessions` and `/task-runs`.
EVIDENCE_RUN_PAGE_SIZE = 50
#: Lossless SQL chunking batch sizes (never refusal or truncation caps).
_RUN_BATCH_MAX_RUNS = 25
_RUN_BATCH_TARGET_TRIALS = 2_500
_EXECUTION_PAGE_ROWS = 2_500


async def evidence_choices(
    db: AsyncSession, principal: Principal, benchmark_id: UUID
) -> dict[str, Any]:
    """Return bounded execution choices without changing a saved comparison or chat."""
    try:
        benchmark = await load_owned(db, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(404, "Private benchmark not found") from exc
    try:
        budget = ReadBudget()
        legacy = await read_settings(db, benchmark, principal)
        settings = await read_groups(db, benchmark, principal, legacy=legacy)
        records = await _load_executions(db, principal, benchmark, budget)
        choices = _execution_choices(records)
        groups = await _group_choices(db, budget, settings, legacy, choices)
        groups += await _model_group_choice(db, principal, benchmark, choices)
        result = {
            "groups": groups,
            "executions": choices,
            "max_selected_runs": MAX_SELECTED_RUNS,
        }
        if len(json.dumps(result).encode()) > leaderboard_budget.MAX_RESPONSE_BYTES:
            raise capacity_error()
    except LeaderboardCapacityExceeded as exc:
        raise HTTPException(413, str(exc)) from exc
    return result


async def _admitted(
    db: AsyncSession,
    choices: list[dict[str, Any]],
    families: dict[tuple[str, str], str],
    group: LeaderboardComparisonGroup,
    runs: set[str] | None,
) -> set[int]:
    """Indexes of the choices a saved group admits, by the leaderboard's own rule."""
    executions = (
        sa.func.jsonb_to_recordset(
            sa.literal(
                [
                    {
                        "choice": index,
                        "task_org": choice["task_org"],
                        "family_name": choice["task_name"],
                        "executed_version": choice["task_version"],
                        "round_pool": choice["run_id"],
                        "config": {
                            "harness": choice["harness"],
                            "harness_version": choice["version"],
                            "model_provider": choice["model_provider"],
                            "model_name": choice["model_name"],
                        },
                    }
                    for index, choice in enumerate(choices)
                ],
                JSONB,
            )
        )
        .table_valued(
            sa.column("choice", sa.Integer),
            sa.column("task_org", sa.Text),
            sa.column("family_name", sa.Text),
            sa.column("executed_version", sa.Integer),
            sa.column("round_pool", sa.Text),
            sa.column("config", JSONB),
        )
        .render_derived(name="task_qa_executions", with_types=True)
    )
    classified = classify_executions(executions, families, group, runs).subquery()
    return set(
        await db.scalars(
            sa.select(classified.c.choice).where(classified.c.exclusion.is_(None))
        )
    )


async def _group_choices(
    db: AsyncSession,
    budget: ReadBudget,
    settings: LeaderboardGroupsRead,
    legacy: BenchmarkLeaderboardSettings,
    choices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project saved and legacy comparison rules onto the execution inventory."""
    if (len(settings.groups) + 1) * max(
        len(choices), 1
    ) > leaderboard_budget.MAX_AGGREGATION_CELLS:
        raise capacity_error()
    families = {t.task_id: (t.org, t.task_name) for t in settings.tasks}
    source_tasks = (
        next(
            (
                g.tasks
                for g in legacy.run_groups
                if g.group_id == legacy.source_group_id
            ),
            [],
        )
        if legacy.source_group_id
        else legacy.tasks
    )
    members = {
        str(t.task_id): t.task_digest
        for t in source_tasks
        if legacy.task_ids is None or t.task_id in legacy.task_ids
    }
    try:
        selected_tasks = (
            await budget.read(
                db,
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id == sa.any_(uuid_array(UUID(t) for t in members))
                ),
            )
            if members
            else []
        )
    except LeaderboardCapacityExceeded as exc:
        raise HTTPException(413, str(exc)) from exc
    legacy_families = {(r[1], r[2]) for r in selected_tasks}
    groups = [
        {
            "id": "all",
            "name": "All benchmark runs",
            "unavailable": False,
            "choices": list(range(len(choices))),
        }
    ]
    for group in settings.groups:
        allowed = {families[tid]: str(tid) for tid in group.task_ids if tid in families}
        runs = (
            None if group.run_group_ids is None else set(map(str, group.run_group_ids))
        )
        indices = []
        unavailable = group.unavailable or (group.legacy and legacy.source_unavailable)
        if not unavailable:
            admitted = (
                set()
                if group.legacy
                else await _admitted(db, choices, allowed, group, runs)
            )
            for index, choice in enumerate(choices):
                if group.legacy:
                    match = not legacy.source_unavailable and (
                        (choice["task_org"], choice["task_name"]) in legacy_families
                        if legacy.ignore_task_versions
                        else members.get(choice["task_id"]) == choice["task_digest"]
                    )
                else:
                    match = index in admitted
                if match:
                    indices.append(index)
        groups.append(
            {
                "id": str(group.group_id),
                "name": group.name,
                "unavailable": unavailable,
                "choices": indices,
            }
        )
    return groups


async def _model_group_choice(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    choices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The saved model groups as one choice with a part per group; none when unsaved."""
    owner = ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    # The Leaderboard opening view's indexed saved-group check, before evidence reads.
    if await default_audience(db, {"custom": owner}) is None:
        return []
    context = await model_group_context(db, owner)
    if not context.groups:
        return []
    try:
        families = setup_families(context)
    except BenchmarkRevisionNotFound:
        return [
            {"id": "models", "name": "Model groups", "unavailable": True, "choices": []}
        ]
    task_ids = [UUID(value) for value in families.values()]
    parts = []
    for group in context.groups:
        admitted = await _admitted(
            db, choices, families, group_comparison(group, task_ids), None
        )
        parts.append(
            {
                "id": str(group.group_id),
                "name": group.name,
                "choices": [
                    index
                    for index in sorted(admitted)
                    if _is_model(choices[index], group)
                ],
            }
        )
    return [
        {
            "id": "models",
            "name": "Model groups",
            "unavailable": False,
            "choices": sorted({index for part in parts for index in part["choices"]}),
            "parts": parts,
        }
    ]


def _is_model(choice: dict[str, Any], group: LeaderboardModelGroupDefinition) -> bool:
    """Whether an execution ran the exact provider, model and effort a group names."""
    return (
        choice["model_provider"] == group.model_provider
        and choice["model_name"] == group.model_name
        and choice["reasoning_effort"] == group.reasoning_effort
    )


async def _load_executions(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    budget: ReadBudget,
) -> list[sa.RowMapping]:
    """Load retained benchmark executions through the shared bounded reader."""
    links = sa.union(
        sa.select(RunGroupJob.group_id, RunGroupJob.job_id),
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.job_id),
    ).subquery()
    visible_trials = (
        sa.select(Trial.trial_id)
        .where(trial_visible_to(principal))
        .cte("visible_trials")
    )
    records = await budget.read(
        db,
        sa.select(
            RunGroup.group_id.label("run_id"),
            RunGroup.created_at.label("created_at"),
            JobSubmission.job_id.label("job_id"),
            JobSubmission.status.label("status"),
            JobSubmission.harbor_job_config.label("job_config"),
            Task.task_id.label("task_id"),
            Task.org.label("task_org"),
            Task.name.label("task_name"),
            Task.version.label("task_version"),
            sa.func.coalesce(
                RunGroupTaskRevision.revision_digest, RunGroupTask.task_digest
            ).label("job_task_digest"),
            Trial.trial_id.label("trial_id"),
            Trial.agent_name.label("agent_name"),
            Trial.model_name.label("model_name"),
            Trial.model_provider.label("model_provider"),
            Trial.resolved_model_name.label("resolved_model_name"),
            Trial.agent_version.label("agent_version"),
            Trial.evaluation_config.label("evaluation_config"),
            Trial.task_digest.label("trial_task_digest"),
            visible_trials.c.trial_id.is_not(None).label("trial_visible"),
        )
        .join(links, links.c.group_id == RunGroup.group_id)
        .join(JobSubmission, JobSubmission.job_id == links.c.job_id)
        .join(Task, Task.task_id == JobSubmission.task_id)
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == RunGroup.group_id,
                RunGroupTask.task_id == Task.task_id,
            ),
        )
        .outerjoin(
            RunGroupTaskRevision,
            sa.and_(
                RunGroupTaskRevision.group_id == RunGroup.group_id,
                RunGroupTaskRevision.task_id == Task.task_id,
            ),
        )
        .outerjoin(Trial, Trial.job_id == JobSubmission.job_id)
        .outerjoin(visible_trials, visible_trials.c.trial_id == Trial.trial_id)
        .where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id,
            RunGroup.submitted_by == benchmark.owner_id,
            run_group_evidence_allowed(principal),
            job_evidence_allowed(principal),
        )
        .order_by(
            RunGroup.created_at.desc(),
            RunGroup.group_id,
            JobSubmission.job_id,
            Trial.trial_id,
        ),
    )

    return [row._mapping for row in records]


def _configured_agents(
    config: dict[str, Any] | None, *, enforce_budget: bool = True
) -> list[dict[str, Any]]:
    """Retain valid configured identities while tolerating old incomplete entries."""
    agents = []
    for entry in config_agent_entries(config):
        name, model = entry.get("name"), entry.get("model_name")
        if not isinstance(name, str) or not name:
            continue
        effort = public_reasoning_effort(harness=name, kwargs=entry.get("kwargs"))
        agents.append(
            {
                "harness": name,
                "model_name": model if isinstance(model, str) else None,
                "harness_version": pinned_version(name, entry.get("kwargs")),
                "model_identity": _model_fields(
                    name,
                    model,
                    effort=effort,
                ),
                "effort_explicit": effort not in (None, PROVIDER_DEFAULT),
            }
        )
        if enforce_budget and len(agents) > leaderboard_budget.MAX_READ_ROWS:
            raise capacity_error()
    return agents


def _model_fields(
    harness: str,
    model: object,
    *,
    provider: str | None = None,
    effort: str | None = None,
    canonical: bool = False,
) -> dict[str, Any]:
    """Use the leaderboard's model and effort identity, retaining unproven names."""
    name = model if isinstance(model, str) and model else None
    if not canonical and name:
        known_prefixes = {
            row.harbor_model_prefix for row in MODEL_PROVIDERS.values()
        } | {SELF_HOSTED_MODEL_PREFIX}
        row = provider_row_for_harness(harness)
        if row is not None:
            prefix = next(
                (
                    prefix
                    for prefix in (row.harbor_model_prefix, *row.earlier_prefixes)
                    if name.startswith(f"{prefix}/")
                ),
                None,
            )
            candidate = name.removeprefix(f"{prefix}/") if prefix else name
            if row.admits_model(candidate) and (
                provider is None
                or provider in (row.harbor_model_prefix, *row.earlier_prefixes)
            ):
                name, provider = candidate, row.harbor_model_prefix
        prefix, separator, candidate = name.partition("/")
        if separator and prefix in known_prefixes and provider in (None, prefix):
            name, provider = candidate, prefix
    identity = {
        "model_name": name,
        "model_provider": provider,
        "reasoning_effort": effort,
    }
    return {**identity, "model_key": canonical_run_group_digest(identity)}


def _matches_configuration(
    observed: dict[str, Any], configured: dict[str, Any]
) -> bool:
    """Match retained model, effort and harness pin against a configured identity."""
    return (
        observed["harness"] == configured["harness"]
        and (
            not observed["harness_version"]
            or not configured["harness_version"]
            or observed["harness_version"] == configured["harness_version"]
        )
        and all(
            observed["model_identity"][key] == configured["model_identity"][key]
            for key in ("model_name", "model_provider")
        )
        and (
            not configured["effort_explicit"]
            or observed["model_identity"]["reasoning_effort"] is None
            or observed["model_identity"]["reasoning_effort"]
            == configured["model_identity"]["reasoning_effort"]
        )
    )


def _configuration_key(agent: dict[str, Any]) -> tuple[str, str | None, str]:
    """Collapse configured aliases sharing a harness, pin and model identity."""
    return (
        agent["harness"],
        agent["harness_version"],
        agent["model_identity"]["model_key"],
    )


def _trial_eval_metadata(row: sa.RowMapping) -> dict[str, Any]:
    """Read trial harness and model fields from full or narrowed projections."""
    if "evaluation_config" in row:
        return row["evaluation_config"] or {}
    return {
        "harness": row["eval_harness"],
        "harness_version": row["eval_harness_version"],
        "model_name": row["eval_model_name"],
        "model_provider": row["eval_model_provider"],
        "reasoning_effort": row["eval_reasoning_effort"],
    }


def _execution_choices(
    records: list[sa.RowMapping], *, enforce_budget: bool = True
) -> list[dict[str, Any]]:
    """Retain indexed trials and unmatched configured agents from terminal failures."""
    choices: list[dict[str, Any]] = []
    matching_cells = 0
    for _, batch in groupby(records, key=lambda row: (row["run_id"], row["job_id"])):
        retained = list(batch)
        hidden_trials = any(
            row["trial_id"] and not row["trial_visible"] for row in retained
        )
        rows = [row for row in retained if not row["trial_id"] or row["trial_visible"]]
        if not rows:
            continue
        first = rows[0]
        if first["status"] not in TERMINAL_JOBS:
            continue
        job_config = (
            {"agents": first["job_agents"]}
            if "job_agents" in first
            else first["job_config"]
        )
        configured = _configured_agents(job_config, enforce_budget=enforce_budget)
        matching_cells += len(rows) * max(len(configured), 1)
        if enforce_budget and matching_cells > leaderboard_budget.MAX_AGGREGATION_CELLS:
            raise capacity_error()
        observed = []
        matched_configurations = set()
        for row in rows:
            if not row["trial_id"]:
                continue
            metadata = _trial_eval_metadata(row)
            harness = metadata.get("harness") or row["agent_name"]
            model = metadata.get("model_name") or row["model_name"]
            identity = _model_fields(
                harness,
                metadata.get("model_name") or row.get("resolved_model_name") or model,
                provider=metadata.get("model_provider") or row.get("model_provider"),
                effort=metadata.get("reasoning_effort"),
                canonical=bool(metadata.get("model_provider")),
            )
            version = metadata.get("harness_version") or row["agent_version"]
            matches = {
                _configuration_key(a): a
                for a in configured
                if _matches_configuration(
                    {
                        "harness": harness,
                        "harness_version": version,
                        "model_identity": identity,
                    },
                    a,
                )
            }
            match = next(iter(matches.values())) if len(matches) == 1 else None
            pin = match["harness_version"] if match else None
            if match:
                matched_configurations.add(_configuration_key(match))
                if identity["reasoning_effort"] is None:
                    identity = match["model_identity"]
            agent = {
                "harness": harness,
                "model_name": model,
                "harness_version": version or pin,
                "model_identity": identity,
            }
            observed.append(agent)
            choices.append(_execution_choice(row, agent, indexed=True))
        if not hidden_trials and (
            not observed or first["status"] in {RunStatus.FAILED, RunStatus.CANCELLED}
        ):
            for agent in configured or ([{}] if not observed else []):
                if not agent or _configuration_key(agent) not in matched_configurations:
                    choices.append(_execution_choice(first, agent, indexed=False))
        if enforce_budget and len(choices) > leaderboard_budget.MAX_READ_ROWS:
            raise capacity_error()
    return choices


def _execution_choice(
    row: sa.RowMapping, agent: dict[str, Any], *, indexed: bool
) -> dict[str, Any]:
    """Attach run, job and task identity without borrowing a sibling trial's digest."""
    return {
        "run_id": str(row["run_id"]),
        "created_at": row["created_at"].isoformat(),
        "job_id": str(row["job_id"]),
        "task_id": str(row["task_id"]),
        "task_name": row["task_name"],
        "task_org": row["task_org"],
        "task_version": row["task_version"],
        "task_digest": (row["trial_task_digest"] if indexed else None)
        or row["job_task_digest"],
        "trial_id": str(row["trial_id"]) if indexed else None,
        "model": agent.get("model_name") or "Unspecified model",
        **agent.get("model_identity", _model_fields("", None)),
        "harness": agent.get("harness") or "Unknown",
        "version": agent.get("harness_version") or "Unknown",
        "status": row["status"].value,
    }


@dataclass(frozen=True)
class _StandardCatalog:
    """Resolved Standard and Legacy comparison definitions without scoring CTEs."""

    meta: list[dict[str, Any]]
    standard: dict[str, tuple[LeaderboardComparisonGroup, dict[tuple[str, str], str]]]
    legacy_id: str | None
    legacy: BenchmarkLeaderboardSettings | None


@dataclass(frozen=True)
class _ModelCatalog:
    """Resolved saved Model groups metadata and family mapping, or None if unsaved."""

    meta: dict[str, Any]
    groups: list[LeaderboardModelGroupDefinition]
    families: dict[tuple[str, str], str] | None


async def _load_standard_catalog(
    db: AsyncSession, principal: Principal, benchmark: CustomBenchmark
) -> _StandardCatalog:
    """Resolve Standard and Legacy group availability without scoring CTEs."""
    stored = await benchmark_owner(benchmark).definitions(db)
    groups = saved_groups(stored)
    visible_tasks = await visible_benchmark_group_tasks(db, benchmark, principal)
    visible_families = {(task.org, task.name) for task in visible_tasks}
    saved_ids = {tid for group in groups for tid in group.task_ids}
    saved_rows = (
        await fetch_rows(
            db,
            sa.select(Task, _group_task_access(benchmark, principal)).where(
                Task.task_id == sa.any_(uuid_array(saved_ids))
            ),
        )
        if saved_ids
        else []
    )
    definitions = saved_definitions(stored)
    by_task = {row[0].task_id: row for row in saved_rows}
    chosen_families = {
        task_id: family
        for group in groups
        for task_id, family in selected_families(
            definitions, group, group_rows(group, by_task)
        ).items()
    }
    members = await benchmark_member_families(db, benchmark)
    groups = [without_removed_members(g, chosen_families, members) for g in groups]
    aliases = _visible_aliases(chosen_families, visible_tasks, saved_rows)
    needed_run_ids = {
        gid
        for group in groups
        if not group.legacy and group.run_group_ids is not None
        for gid in group.run_group_ids
    }
    visible_run_ids = (
        set(
            await db.scalars(
                sa.select(RunGroup.group_id).where(
                    *visible_run_scope(benchmark, principal),
                    RunGroup.group_id == sa.any_(uuid_array(needed_run_ids)),
                )
            )
        )
        if needed_run_ids
        else set()
    )
    legacy = (
        await read_settings(db, benchmark, principal)
        if any(group.legacy for group in groups)
        else None
    )
    meta: list[dict[str, Any]] = []
    standard: dict[
        str, tuple[LeaderboardComparisonGroup, dict[tuple[str, str], str]]
    ] = {}
    legacy_id: str | None = None
    for group in groups:
        unavailable = (
            group.unavailable
            or group_unavailable(
                group, chosen_families, visible_families, visible_run_ids
            )
            or bool(group.legacy and legacy is not None and legacy.source_unavailable)
        )
        group_key = str(group.group_id)
        meta.append({"id": group_key, "name": group.name, "unavailable": unavailable})
        if unavailable:
            continue
        if group.legacy:
            legacy_id = group_key
        else:
            allowed = {
                chosen_families[tid]: aliases[chosen_families[tid]]
                for tid in group.task_ids
            }
            aliased_group = group.model_copy(
                update={
                    "task_ids": [
                        UUID(aliases[chosen_families[tid]]) for tid in group.task_ids
                    ]
                }
            )
            standard[group_key] = (aliased_group, allowed)
    return _StandardCatalog(meta, standard, legacy_id, legacy)


async def _load_model_catalog(
    db: AsyncSession, principal: Principal, benchmark: CustomBenchmark
) -> _ModelCatalog | None:
    """Resolve saved Model groups metadata without running scoring CTEs."""
    owner = ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    if await default_audience(db, {"custom": owner}) is None:
        return None
    context = await model_group_context(db, owner)
    if not context.groups:
        return None
    try:
        families = setup_families(context)
    except BenchmarkRevisionNotFound:
        return _ModelCatalog(
            {"id": "models", "name": "Model groups", "unavailable": True},
            [],
            None,
        )
    parts = [
        {"id": str(group.group_id), "name": group.name} for group in context.groups
    ]
    return _ModelCatalog(
        {"id": "models", "name": "Model groups", "unavailable": False, "parts": parts},
        list(context.groups),
        families,
    )


async def evidence_groups(
    db: AsyncSession, principal: Principal, benchmark_id: UUID
) -> dict[str, Any]:
    """Return Stage 1 comparison group metadata without execution inventory."""
    try:
        benchmark = await load_owned(db, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(404, "Private benchmark not found") from exc
    standard = await _load_standard_catalog(db, principal, benchmark)
    models = await _load_model_catalog(db, principal, benchmark)
    groups: list[dict[str, Any]] = [
        {"id": "all", "name": "All benchmark runs", "unavailable": False},
        *standard.meta,
    ]
    if models is not None:
        groups.append(models.meta)
    return {"max_selected_runs": MAX_SELECTED_RUNS, "groups": groups}


def _run_cursor_clause(cursor: tuple[datetime, UUID]) -> sa.ColumnElement[bool]:
    """Keyset predicate strictly after `(RunGroup.created_at DESC, group_id ASC)`."""
    last_ts, last_run = cursor
    return sa.or_(
        RunGroup.created_at < last_ts,
        sa.and_(RunGroup.created_at == last_ts, RunGroup.group_id > last_run),
    )


async def _iter_run_batches(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    pinned_run_ids: list[UUID] | None = None,
    *,
    page_runs: int = _EXECUTION_PAGE_ROWS,
    max_runs: int = _RUN_BATCH_MAX_RUNS,
    target_trials: int = _RUN_BATCH_TARGET_TRIALS,
) -> AsyncIterator[list[UUID]]:
    """Stream authorized benchmark runs in lossless keyset-paged disjoint batches."""
    base_clauses: list[sa.ColumnElement[bool]] = [
        RunGroup.custom_benchmark_id == benchmark.benchmark_id,
        RunGroup.submitted_by == benchmark.owner_id,
        run_group_evidence_allowed(principal),
    ]
    if pinned_run_ids is not None:
        if not pinned_run_ids:
            return
        base_clauses.append(RunGroup.group_id == sa.any_(uuid_array(pinned_run_ids)))
    current: list[UUID] = []
    planned = 0
    cursor: tuple[datetime, UUID] | None = None
    while True:
        clauses = list(base_clauses)
        if cursor is not None:
            clauses.append(_run_cursor_clause(cursor))
        rows = (
            await db.execute(
                sa.select(
                    RunGroup.group_id,
                    RunGroup.created_at,
                    RunGroup.planned_trial_count,
                )
                .where(*clauses)
                .order_by(RunGroup.created_at.desc(), RunGroup.group_id.asc())
                .limit(page_runs)
            )
        ).all()
        if not rows:
            break
        for run_id, _created_at, planned_trials in rows:
            weight = max(int(planned_trials), 1)
            if current and (
                len(current) >= max_runs or planned + weight > target_trials
            ):
                yield current
                current = []
                planned = 0
            current.append(run_id)
            planned += weight
        if len(rows) < page_runs:
            break
        cursor = (rows[-1][1], rows[-1][0])
    if current:
        yield current


def _execution_cursor_clause(
    cursor: tuple[datetime, UUID, UUID, UUID | None],
) -> sa.ColumnElement[bool]:
    """Keyset predicate strictly after `(created_at DESC, run_id, job_id, trial_id)`."""
    last_ts, last_run, last_job, last_trial = cursor
    after_job = sa.or_(
        RunGroup.created_at < last_ts,
        sa.and_(
            RunGroup.created_at == last_ts,
            sa.or_(
                RunGroup.group_id > last_run,
                sa.and_(
                    RunGroup.group_id == last_run,
                    JobSubmission.job_id > last_job,
                ),
            ),
        ),
    )
    if last_trial is None:
        return after_job
    same_job_more_trials = sa.and_(
        RunGroup.created_at == last_ts,
        RunGroup.group_id == last_run,
        JobSubmission.job_id == last_job,
        Trial.trial_id > last_trial,
    )
    return sa.or_(same_job_more_trials, after_job)


async def _load_execution_page(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    batch_run_ids: list[UUID],
    cursor: tuple[datetime, UUID, UUID, UUID | None] | None,
    *,
    page_rows: int = _EXECUTION_PAGE_ROWS,
) -> list[sa.RowMapping]:
    """Fetch one lossless keyset page of narrowed execution rows for *batch_run_ids*."""
    members = group_job_membership(group_ids=batch_run_ids)
    links = (
        sa.select(members.c.group_id, members.c.job_id)
        .distinct()
        .subquery("batch_links")
    )
    where_clauses: list[sa.ColumnElement[bool]] = [
        RunGroup.group_id == sa.any_(uuid_array(batch_run_ids)),
        RunGroup.custom_benchmark_id == benchmark.benchmark_id,
        RunGroup.submitted_by == benchmark.owner_id,
        run_group_evidence_allowed(principal),
        JobSubmission.status.in_(TERMINAL_JOBS),
        job_evidence_allowed(principal),
    ]
    if cursor is not None:
        where_clauses.append(_execution_cursor_clause(cursor))
    page_cte = (
        sa.select(
            RunGroup.group_id.label("run_id"),
            RunGroup.created_at.label("created_at"),
            JobSubmission.job_id.label("job_id"),
            JobSubmission.status.label("status"),
            JobSubmission.harbor_job_config["agents"].label("job_agents"),
            Task.task_id.label("task_id"),
            Task.org.label("task_org"),
            Task.name.label("task_name"),
            Task.version.label("task_version"),
            sa.func.coalesce(
                RunGroupTaskRevision.revision_digest, RunGroupTask.task_digest
            ).label("job_task_digest"),
            Trial.trial_id.label("trial_id"),
            Trial.agent_name.label("agent_name"),
            Trial.model_name.label("model_name"),
            Trial.model_provider.label("model_provider"),
            Trial.resolved_model_name.label("resolved_model_name"),
            Trial.agent_version.label("agent_version"),
            Trial.evaluation_config["harness"].astext.label("eval_harness"),
            Trial.evaluation_config["harness_version"].astext.label(
                "eval_harness_version"
            ),
            Trial.evaluation_config["model_name"].astext.label("eval_model_name"),
            Trial.evaluation_config["model_provider"].astext.label(
                "eval_model_provider"
            ),
            Trial.evaluation_config["reasoning_effort"].astext.label(
                "eval_reasoning_effort"
            ),
            Trial.task_digest.label("trial_task_digest"),
        )
        .select_from(RunGroup)
        .join(links, links.c.group_id == RunGroup.group_id)
        .join(JobSubmission, JobSubmission.job_id == links.c.job_id)
        .join(Task, Task.task_id == JobSubmission.task_id)
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == RunGroup.group_id,
                RunGroupTask.task_id == Task.task_id,
            ),
        )
        .outerjoin(
            RunGroupTaskRevision,
            sa.and_(
                RunGroupTaskRevision.group_id == RunGroup.group_id,
                RunGroupTaskRevision.task_id == Task.task_id,
            ),
        )
        .outerjoin(Trial, Trial.job_id == JobSubmission.job_id)
        .where(*where_clauses)
        .order_by(
            RunGroup.created_at.desc(),
            RunGroup.group_id.asc(),
            JobSubmission.job_id.asc(),
            Trial.trial_id.asc().nulls_first(),
        )
        .limit(page_rows)
        .cte("execution_page")
        .prefix_with("MATERIALIZED")
    )
    page_jobs = sa.select(page_cte.c.job_id).distinct()
    page_trial_ids = (
        sa.select(page_cte.c.trial_id)
        .where(page_cte.c.trial_id.is_not(None))
        .distinct()
    )
    visible_trials = (
        sa.select(Trial.trial_id)
        .where(
            Trial.trial_id.in_(page_trial_ids),
            trial_visible_to(principal, candidate_job_ids=page_jobs),
        )
        .cte("visible_trials")
        .prefix_with("MATERIALIZED")
    )
    rows = (
        await db.execute(
            sa.select(
                page_cte,
                page_cte.c.trial_id.in_(sa.select(visible_trials.c.trial_id))
                .is_(True)
                .label("trial_visible"),
            )
            .select_from(page_cte)
            .order_by(
                page_cte.c.created_at.desc(),
                page_cte.c.run_id.asc(),
                page_cte.c.job_id.asc(),
                page_cte.c.trial_id.asc().nulls_first(),
            )
        )
    ).all()
    return [row._mapping for row in rows]


async def _iter_batch_records(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    batch_run_ids: list[UUID],
    *,
    page_rows: int = _EXECUTION_PAGE_ROWS,
) -> AsyncIterator[list[sa.RowMapping]]:
    """Yield complete `(run_id, job_id)` groups across lossless keyset-paged reads."""
    carry: list[sa.RowMapping] = []
    cursor: tuple[datetime, UUID, UUID, UUID | None] | None = None
    while True:
        page = await _load_execution_page(
            db, principal, benchmark, batch_run_ids, cursor, page_rows=page_rows
        )
        combined = carry + page
        if len(page) < page_rows:
            if combined:
                yield combined
            return
        last = page[-1]
        tail_key = (last["run_id"], last["job_id"])
        split = len(combined)
        while (
            split > 0
            and (combined[split - 1]["run_id"], combined[split - 1]["job_id"])
            == tail_key
        ):
            split -= 1
        if split > 0:
            yield combined[:split]
        carry = combined[split:]
        cursor = (last["created_at"], last["run_id"], last["job_id"], last["trial_id"])


class _SelectionAccumulator:
    """Stream admitted choices into cascading facets, counts, digest and selection."""

    def __init__(
        self,
        filter_spec: QaEvidenceFilter,
        *,
        parts: list[dict[str, str]] | None = None,
        include_selection: bool = True,
        run_offset: int = 0,
        max_selected_runs: int = MAX_SELECTED_RUNS,
    ) -> None:
        """Initialize facet tables and precomputed filter sets for one preview."""
        self.filter = filter_spec
        self.parts = parts
        self.include_selection = include_selection
        self.run_offset = run_offset
        self.max_selected_runs = max_selected_runs
        self._model_keys = (
            None if filter_spec.model_keys is None else set(filter_spec.model_keys)
        )
        self._task_ids = (
            None
            if filter_spec.task_ids is None
            else {str(tid) for tid in filter_spec.task_ids}
        )
        self.models: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.harnesses: dict[str, None] = {}
        self.versions: dict[str, None] = {}
        self.runs: dict[str, str] = {}
        self.matched_jobs: dict[str, dict[str, None]] = {}
        self.matched_all_jobs: set[str] = set()
        self.matched_tasks: dict[str, None] = {}
        self.matched_trials: dict[str, None] = {}

    def add(self, choice: dict[str, Any], *, part_ids: set[str] | None = None) -> None:
        """Fold one admitted execution choice into every applicable cascade level."""
        if self.parts is None:
            model_key = choice.get("model_key") or choice["model"]
            if model_key not in self.models:
                self.models[model_key] = {
                    "key": model_key,
                    "model": choice["model"],
                    "model_name": choice.get("model_name"),
                    "model_provider": choice.get("model_provider"),
                    "reasoning_effort": choice.get("reasoning_effort"),
                }
        task_id = choice["task_id"]
        if task_id not in self.tasks:
            self.tasks[task_id] = {
                "task_id": task_id,
                "task_org": choice["task_org"],
                "task_name": choice["task_name"],
                "task_version": choice["task_version"],
            }
        if self.filter.model and choice["model"] != self.filter.model:
            return
        if self.parts is not None:
            if self._model_keys is not None and not (
                (part_ids or set()) & self._model_keys
            ):
                return
        elif self._model_keys is not None:
            model_key = choice.get("model_key") or choice["model"]
            if model_key not in self._model_keys:
                return
        if self._task_ids is not None and task_id not in self._task_ids:
            return
        harness = choice["harness"]
        self.harnesses.setdefault(harness, None)
        if self.filter.harness and harness != self.filter.harness:
            return
        version = choice["version"]
        self.versions.setdefault(version, None)
        if self.filter.version and version != self.filter.version:
            return
        run_id = choice["run_id"]
        self.runs.setdefault(run_id, choice["created_at"])
        if self.filter.run_id and run_id != self.filter.run_id:
            return
        job_id = choice["job_id"]
        self.matched_jobs.setdefault(run_id, {}).setdefault(job_id, None)
        self.matched_all_jobs.add(job_id)
        self.matched_tasks.setdefault(task_id, None)
        trial_id = choice.get("trial_id")
        if trial_id is not None:
            self.matched_trials.setdefault(trial_id, None)

    def build(self) -> dict[str, Any]:
        """Finalize paged runs, counts, canonical digest and bounded selection."""
        all_runs = [
            {"run_id": rid, "created_at": created_at, "index": index}
            for index, (rid, created_at) in enumerate(self.runs.items(), start=1)
        ]
        runs_total = len(all_runs)
        end = self.run_offset + EVIDENCE_RUN_PAGE_SIZE
        page_runs = all_runs[self.run_offset : end]
        page_ids = {item["run_id"] for item in page_runs}
        selected_run = (
            next(
                (
                    item
                    for item in all_runs
                    if item["run_id"] == self.filter.run_id
                    and item["run_id"] not in page_ids
                ),
                None,
            )
            if self.filter.run_id
            else None
        )
        run_count = len(self.matched_jobs)
        oversized = run_count > self.max_selected_runs
        selection_digest = canonical_run_group_digest(
            {
                "group_ids": sorted(self.matched_jobs),
                "selected_jobs": {
                    rid: sorted(jobs) for rid, jobs in sorted(self.matched_jobs.items())
                },
                "trial_ids": sorted(self.matched_trials),
            }
        )
        selection = (
            {
                "group_ids": list(self.matched_jobs),
                "selected_jobs": {
                    rid: list(jobs) for rid, jobs in self.matched_jobs.items()
                },
                "trial_ids": list(self.matched_trials),
                "task_ids": list(self.matched_tasks),
            }
            if self.include_selection and 0 < run_count <= self.max_selected_runs
            else None
        )
        return {
            "max_selected_runs": self.max_selected_runs,
            "unavailable": False,
            "models": list(self.models.values()),
            "parts": self.parts,
            "tasks": list(self.tasks.values()),
            "harnesses": list(self.harnesses),
            "versions": list(self.versions),
            "runs": page_runs,
            "selected_run": selected_run,
            "runs_total": runs_total,
            "runs_next_offset": end if end < runs_total else None,
            "run_count": run_count,
            "task_count": len(self.matched_tasks),
            "job_count": len(self.matched_all_jobs),
            "trial_count": len(self.matched_trials),
            "oversized": oversized,
            "selection_digest": selection_digest,
            "selection": selection,
        }


def _unavailable_selection() -> dict[str, Any]:
    """Empty Stage 2 response for a missing or unavailable comparison group."""
    return {
        "max_selected_runs": MAX_SELECTED_RUNS,
        "unavailable": True,
        "models": [],
        "parts": None,
        "tasks": [],
        "harnesses": [],
        "versions": [],
        "runs": [],
        "selected_run": None,
        "runs_total": 0,
        "runs_next_offset": None,
        "run_count": 0,
        "task_count": 0,
        "job_count": 0,
        "trial_count": 0,
        "oversized": False,
        "selection_digest": None,
        "selection": None,
    }


async def _legacy_members_and_families(
    db: AsyncSession, legacy: BenchmarkLeaderboardSettings
) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Resolve legacy task digests and families without a ReadBudget row cap."""
    source_tasks = (
        next(
            (
                g.tasks
                for g in legacy.run_groups
                if g.group_id == legacy.source_group_id
            ),
            [],
        )
        if legacy.source_group_id
        else legacy.tasks
    )
    members = {
        str(t.task_id): t.task_digest
        for t in source_tasks
        if legacy.task_ids is None or t.task_id in legacy.task_ids
    }
    if not members:
        return members, set()
    rows = (
        await db.execute(
            sa.select(Task.task_id, Task.org, Task.name).where(
                Task.task_id == sa.any_(uuid_array(UUID(t) for t in members))
            )
        )
    ).all()
    return members, {(row[1], row[2]) for row in rows}


async def evidence_selection(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    body: QaEvidenceSelectionRequest,
) -> dict[str, Any]:
    """Keep run pages available when the group filters exceed capacity."""
    try:
        benchmark = await load_owned(db, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(404, "Private benchmark not found") from exc

    comparison_id = body.filter.comparison_id
    mode: str
    standard_rule: (
        tuple[LeaderboardComparisonGroup, dict[tuple[str, str], str]] | None
    ) = None
    legacy_settings: BenchmarkLeaderboardSettings | None = None
    legacy_members: dict[str, str] = {}
    legacy_families: set[tuple[str, str]] = set()
    model_catalog: _ModelCatalog | None = None
    pinned_runs: list[UUID] | None = None

    if comparison_id == "all":
        mode = "all"
    elif comparison_id == "models":
        model_catalog = await _load_model_catalog(db, principal, benchmark)
        if model_catalog is None or model_catalog.meta["unavailable"]:
            return _unavailable_selection()
        mode = "models"
    else:
        standard = await _load_standard_catalog(db, principal, benchmark)
        if comparison_id in standard.standard:
            mode = "standard"
            standard_rule = standard.standard[comparison_id]
            pinned_runs = standard_rule[0].run_group_ids
        elif comparison_id == standard.legacy_id and standard.legacy is not None:
            mode = "legacy"
            legacy_settings = standard.legacy
            legacy_members, legacy_families = await _legacy_members_and_families(
                db, legacy_settings
            )
        else:
            return _unavailable_selection()

    parts = model_catalog.meta.get("parts") if model_catalog is not None else None
    accumulator = _SelectionAccumulator(
        body.filter,
        parts=parts,
        include_selection=body.include_selection,
        run_offset=body.run_offset,
    )
    async for batch_run_ids in _iter_run_batches(db, principal, benchmark, pinned_runs):
        async for records in _iter_batch_records(
            db, principal, benchmark, batch_run_ids
        ):
            # Review (PR 4337, r5015048756): Code rules 12 and 14 forbid adding
            # unrequested refusal caps or admission gates; STA-1132 requires lossless
            # reads. `_iter_run_batches` and `_iter_batch_records` bound per-query
            # work; `MAX_SELECTED_RUNS` and `MAX_RESPONSE_BYTES` still bound responses.
            batch_choices = _execution_choices(records, enforce_budget=False)
            if not batch_choices:
                continue
            if mode == "all":
                for choice in batch_choices:
                    accumulator.add(choice)
            elif mode == "legacy":
                assert legacy_settings is not None
                for choice in batch_choices:
                    match = (
                        (choice["task_org"], choice["task_name"]) in legacy_families
                        if legacy_settings.ignore_task_versions
                        else legacy_members.get(choice["task_id"])
                        == choice["task_digest"]
                    )
                    if match:
                        accumulator.add(choice)
            elif mode == "standard":
                assert standard_rule is not None
                group, allowed = standard_rule
                runs_filter = (
                    None
                    if group.run_group_ids is None
                    else set(map(str, group.run_group_ids))
                )
                admitted = await _admitted(
                    db, batch_choices, allowed, group, runs_filter
                )
                for index in sorted(admitted):
                    accumulator.add(batch_choices[index])
            else:
                assert model_catalog is not None and model_catalog.families is not None
                task_ids = [UUID(value) for value in model_catalog.families.values()]
                admitted_parts: dict[int, set[str]] = {}
                for model_group in model_catalog.groups:
                    admitted = await _admitted(
                        db,
                        batch_choices,
                        model_catalog.families,
                        group_comparison(model_group, task_ids),
                        None,
                    )
                    part_id = str(model_group.group_id)
                    for index in admitted:
                        if _is_model(batch_choices[index], model_group):
                            admitted_parts.setdefault(index, set()).add(part_id)
                for index in sorted(admitted_parts):
                    accumulator.add(
                        batch_choices[index], part_ids=admitted_parts[index]
                    )

    result = accumulator.build()
    if len(json.dumps(result).encode()) <= leaderboard_budget.MAX_RESPONSE_BYTES:
        return result

    # Task and model lists cover the entire group even after a run is chosen.
    # Keep the matching run page and never truncate the chosen run's identities.
    if not body.include_selection or body.filter.run_id:
        result.update(
            runs_only=True, models=[], parts=None, tasks=[], harnesses=[], versions=[]
        )
        if len(json.dumps(result).encode()) <= leaderboard_budget.MAX_RESPONSE_BYTES:
            return result
    raise HTTPException(413, str(capacity_error()))
