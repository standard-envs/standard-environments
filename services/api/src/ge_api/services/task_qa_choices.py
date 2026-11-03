"""Saved leaderboard filters over retained executions, including unscored failures."""

import json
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
from ge_api.services.leaderboard_groups import classify_executions, read_groups
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    default_audience,
    group_comparison,
    model_group_context,
    setup_families,
)
from ge_api.services.leaderboard_settings import read_settings
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.runs import config_agent_entries
from ge_api.services.visibility import (
    job_evidence_allowed,
    run_group_evidence_allowed,
    trial_visible_to,
)
from ge_api.task_qa_schemas import MAX_SELECTED_RUNS
from ge_core.harbor.harness_releases import pinned_version
from ge_core.harbor.launch_options import provider_row_for_harness
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.model_shapes import SELF_HOSTED_MODEL_PREFIX
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus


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
    # One indexed read, as the Leaderboard's opening view, before the context's evidence reads.
    if await default_audience(db, {"custom": owner}) is None:
        return []
    context = await model_group_context(db, owner)
    if not context.groups:
        return []
    if (
        len(context.groups) * max(len(choices), 1)
        > leaderboard_budget.MAX_AGGREGATION_CELLS
    ):
        raise capacity_error()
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


def _configured_agents(config: dict[str, Any] | None) -> list[dict[str, Any]]:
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
        if len(agents) > leaderboard_budget.MAX_READ_ROWS:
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


def _execution_choices(records: list[sa.RowMapping]) -> list[dict[str, Any]]:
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
        if first["status"] not in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            continue
        configured = _configured_agents(first["job_config"])
        matching_cells += len(rows) * max(len(configured), 1)
        if matching_cells > leaderboard_budget.MAX_AGGREGATION_CELLS:
            raise capacity_error()
        observed = []
        matched_configurations = set()
        for row in rows:
            if not row["trial_id"]:
                continue
            metadata = row["evaluation_config"] or {}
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
        if len(choices) > leaderboard_budget.MAX_READ_ROWS:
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
