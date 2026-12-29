"""Workflow capability discovery and sanitized team metadata for leaderboard pages."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    Task,
    TrialOutcome,
    TrialReward,
    TrialTeamMember,
)
from ge_api.schemas import (
    CompetitorKind,
    LeaderboardTeamRead,
    LeaderboardTeamSeatRead,
    LeaderboardWorkflowsRead,
)
from ge_api.services.effective_effort import DEFAULT_EFFORT_LABEL
from ge_api.services.evaluation_config_lineage import seat_drifted
from ge_api.services.leaderboard_facets import build_team_label, extract_workflow_facets
from ge_api.services.reward_policy import pick_reward
from ge_api.services.visibility import public_task_clause, visible_to
from ge_core.ports.identity import Principal

_SECRET = re.compile(
    r"(?:api[_ -]?key|secret|password|token|bearer)\s*[:=]|-----BEGIN |"
    r"sk-[A-Za-z0-9_-]{8,}|(?:^|[\s'\"(])(?:/(?:home|tmp|var|etc|Users|private|workspace|mnt|opt)/|[A-Za-z]:\\)",
    re.IGNORECASE,
)
_SECRET_KEY = re.compile(
    r"(?:api[_ -]?key|secret|password|token|credential|prompt)", re.IGNORECASE
)


def _safe_text(value: object, *, max_len: int = 256) -> str | None:
    """Public-safe stripped text, bounded and free of obvious credential markers."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or _SECRET.search(cleaned):
        return None
    return cleaned


def _safe_labels(value: object) -> dict[str, str]:
    """Flat string labels; non-string or unsafe entries are dropped."""
    if not isinstance(value, Mapping):
        return {}
    labels: dict[str, str] = {}
    for raw_key, raw_value in sorted(value.items(), key=lambda item: str(item[0])):
        key = _safe_text(raw_key, max_len=128)
        text = _safe_text(raw_value, max_len=256)
        if key is not None and text is not None and not _SECRET_KEY.search(key):
            labels[key] = text
    return labels


@dataclass(frozen=True, slots=True)
class TaskWorkflowFlag:
    """The indexed task columns workflow discovery reads, with no bundle open."""

    tags: tuple[str, ...] = ()
    has_explicit_steps: bool | None = None


def _flag_of(value: Any) -> TaskWorkflowFlag:
    """The task's workflow tags and explicit-step flag from a row or mapping."""
    if isinstance(value, TaskWorkflowFlag):
        return value
    if isinstance(value, Mapping):
        tags, steps = value.get("tags") or (), value.get("runtime_has_explicit_steps")
    else:
        tags = getattr(value, "tags", None) or ()
        steps = getattr(value, "runtime_has_explicit_steps", None)
    return TaskWorkflowFlag(tuple(str(tag) for tag in tags), steps)


def _row_mapping(row: Any) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return row
    return row.model_dump(mode="json") if hasattr(row, "model_dump") else {}


def workflow_descriptor(
    tasks: Iterable[Any] = (),
    rows: Iterable[Any] = (),
    base: LeaderboardWorkflowsRead | None = None,
) -> LeaderboardWorkflowsRead:
    """Derive the descriptor from indexed task flags and stored row facets."""
    flags = [_flag_of(task) for task in tasks]
    mapped_rows = [_row_mapping(row) for row in rows]
    facets = extract_workflow_facets(mapped_rows)
    kinds = facets.get("kinds") or {}
    counts = {
        kind: int(kinds.get(kind, 0)) for kind in ("single", "team", "unresolved")
    }
    base_modes = base.modes if base is not None else ()
    team_tasks = any("team-harness" in flag.tags for flag in flags)
    multi_tasks = any(
        "multi-step" in flag.tags or flag.has_explicit_steps is True for flag in flags
    )
    single_tasks = any("team-harness" not in flag.tags for flag in flags)
    has_team = team_tasks or counts["team"] > 0 or "team" in base_modes
    has_single = single_tasks or counts["single"] > 0 or "single" in base_modes
    has_multi = multi_tasks or bool(facets.get("steps")) or "multi_step" in base_modes
    modes: list[Literal["single", "team", "multi_step", "mixed"]] = []
    if has_single:
        modes.append("single")
    if has_team:
        modes.append("team")
    if has_multi:
        modes.append("multi_step")
    if has_single and has_team:
        modes.append("mixed")
    labels = facets.get("labels") or {}
    return LeaderboardWorkflowsRead(
        modes=modes,
        roles=list(facets.get("roles") or ()),
        label_keys=list(labels),
        steps=list(facets.get("steps") or ()),
        counts=counts,
    )


async def load_task_workflow_flags(
    session: AsyncSession,
    *,
    task_ids: Iterable[UUID] | None = None,
    benchmark_id: UUID | None = None,
    dataset_id: UUID | None = None,
    principal: Principal | None = None,
) -> list[TaskWorkflowFlag]:
    """Read only indexed task columns for this viewer's authorized task set."""
    statement = sa.select(Task.tags, Task.runtime_has_explicit_steps)
    visible = public_task_clause() if principal is None else visible_to(principal)
    if benchmark_id is not None:
        statement = statement.join(
            CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id
        ).where(CustomBenchmarkTask.benchmark_id == benchmark_id, visible)
    elif dataset_id is not None:
        statement = statement.join(
            CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id
        ).where(CanonicalDatasetTask.dataset_id == dataset_id, visible)
    elif task_ids is not None:
        wanted = list(dict.fromkeys(task_ids))
        if not wanted:
            return []
        statement = statement.where(Task.task_id == sa.any_(uuid_array(wanted)))
    else:
        return []
    result = await session.execute(statement)
    return [
        TaskWorkflowFlag(tuple(tags or ()), steps)
        for tags, steps in (tuple(row) for row in result.all())
    ]


async def attach_workflows(
    session: AsyncSession,
    page: Any,
    *,
    tasks: Iterable[Any] | None = None,
    task_ids: Iterable[UUID] | None = None,
    benchmark_id: UUID | None = None,
    dataset_id: UUID | None = None,
    principal: Principal | None = None,
    rows: Iterable[Any] | None = None,
) -> Any:
    """Set a page's `workflows` once, from provided task rows or indexed columns."""
    if getattr(page, "workflows", None) is not None:
        return page
    page_rows = list(
        rows
        if rows is not None
        else [*getattr(page, "items", ()), *getattr(page, "incomplete", ())]
    )
    if tasks is None:
        ids = list(task_ids or ())
        if not ids and benchmark_id is None and dataset_id is None:
            tasks = ()
        else:
            tasks = await load_task_workflow_flags(
                session,
                task_ids=ids or None,
                benchmark_id=benchmark_id,
                dataset_id=dataset_id,
                principal=principal,
            )
    page.workflows = workflow_descriptor(tasks, page_rows)
    return page


def initial_metadata(
    configuration: Any,
) -> tuple[CompetitorKind, LeaderboardTeamRead | None, dict[str, float | None] | None]:
    """Live/basic row metadata from the public configuration alone (no DB read)."""
    config = _row_config({"configuration": configuration})
    kind = _infer_kind(config)
    seats = _seats_from_config(config) if kind == "team" else []
    if not seats:
        return ("unresolved" if kind != "single" else "single", None, None)
    options = config.get("agent_options")
    launcher: Literal["team", "package"] = (
        "package"
        if isinstance(options, Mapping) and options.get("launcher") == "package"
        else "team"
    )
    team = LeaderboardTeamRead(launcher=launcher, seats=seats)
    team.label = build_team_label([seat.model_dump(mode="json") for seat in seats])
    return ("team", team, None)


def _infer_kind(configuration: Any) -> CompetitorKind:
    """The competitor kind the public configuration implies."""
    if isinstance(configuration, Mapping):
        options, harness = (
            configuration.get("agent_options"),
            configuration.get("harness"),
        )
    else:
        options = getattr(configuration, "agent_options", None)
        harness = getattr(configuration, "harness", None)
    if isinstance(options, Mapping) and options.get("seats"):
        return "team"
    if isinstance(options, Mapping) and options.get("lineup_digest"):
        return "unresolved"
    return "unresolved" if harness == "team-harness" else "single"


def _row_config(row: Any) -> Mapping[str, Any]:
    """The row's public configuration as a mapping."""
    config = (
        row.get("configuration")
        if isinstance(row, Mapping)
        else getattr(row, "configuration", None)
    )
    if config is not None and hasattr(config, "model_dump"):
        return config.model_dump(mode="json")
    return config if isinstance(config, Mapping) else {}


def _seat_from_member(member: Mapping[str, Any]) -> LeaderboardTeamSeatRead:
    planned_cli = _safe_text(member.get("planned_cli"), max_len=128)
    observed_cli = _safe_text(member.get("observed_cli"), max_len=128)
    planned_model = _safe_text(member.get("planned_model"))
    observed_model = _safe_text(member.get("observed_model"))
    planned_reasoning = _safe_text(member.get("planned_reasoning"), max_len=128)
    observed_reasoning = _safe_text(member.get("observed_reasoning"), max_len=128)
    cli = observed_cli or planned_cli
    effective = observed_reasoning or planned_reasoning
    if effective is None and cli and cli != "script":
        effective = DEFAULT_EFFORT_LABEL
    return LeaderboardTeamSeatRead(
        name=_safe_text(member.get("seat_name"), max_len=128) or "",
        role=_safe_text(member.get("role"), max_len=128),
        labels=_safe_labels(member.get("labels")),
        cli=cli,
        model=observed_model or planned_model,
        reasoning=planned_reasoning if planned_reasoning != effective else None,
        effective_reasoning=effective,
        harness_version=_safe_text(member.get("observed_version"), max_len=64),
        drifted=seat_drifted(
            planned_cli,
            planned_model,
            planned_reasoning,
            observed_cli,
            observed_model,
            observed_reasoning,
        ),
    )


def _seats_from_config(config: Mapping[str, Any]) -> list[LeaderboardTeamSeatRead]:
    options = config.get("agent_options")
    seats = options.get("seats") if isinstance(options, Mapping) else None
    if not isinstance(seats, Mapping):
        return []
    built: list[LeaderboardTeamSeatRead] = []
    for name in sorted(seats):
        entry = seats[name]
        if not isinstance(entry, Mapping):
            continue
        safe_name = _safe_text(name, max_len=128)
        if safe_name is None:
            continue
        cli = _safe_text(entry.get("cli"), max_len=128)
        model = _safe_text(entry.get("model"))
        reasoning = _safe_text(entry.get("reasoning"), max_len=128)
        effective = reasoning
        if effective is None and cli and cli != "script":
            effective = DEFAULT_EFFORT_LABEL
        built.append(
            LeaderboardTeamSeatRead(
                name=safe_name,
                role=_safe_text(entry.get("role"), max_len=128),
                labels=_safe_labels(entry.get("labels")),
                cli=cli,
                model=model,
                reasoning=reasoning if reasoning != effective else None,
                effective_reasoning=effective,
                harness_version=_safe_text(entry.get("harness_version"), max_len=64),
                drifted=False,
            )
        )
    return built


@dataclass(frozen=True, slots=True)
class RowSpec:
    config: Mapping[str, Any]
    trial_ids: tuple[UUID, ...]


def _merge_members(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    for row in sorted(
        rows, key=lambda item: (str(item.get("trial_id")), str(item.get("seat_name")))
    ):
        name = row.get("seat_name")
        if not isinstance(name, str) or not name:
            continue
        current = by_name.setdefault(name, dict(row))
        for field in (
            "role",
            "planned_cli",
            "planned_model",
            "planned_reasoning",
            "observed_cli",
            "observed_model",
            "observed_reasoning",
            "observed_version",
        ):
            if not current.get(field) and row.get(field):
                current[field] = row[field]
        labels = dict(current.get("labels") or {})
        labels.update(row.get("labels") or {})
        current["labels"] = labels
    return [by_name[name] for name in sorted(by_name)]


def _step_scores(
    rewards: Sequence[Mapping[str, Any]],
) -> dict[str, float | None] | None:
    by_trial: dict[Any, dict[str, list[tuple[str, float | None]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for reward in rewards:
        dimension = reward.get("dimension")
        if not isinstance(dimension, str) or "/" not in dimension:
            continue
        step, _, name = dimension.partition("/")
        if not step or not name:
            continue
        by_trial[reward.get("trial_id")][step].append((name, reward.get("value")))
    per_step: dict[str, list[float]] = defaultdict(list)
    for steps in by_trial.values():
        for step, values in steps.items():
            _name, chosen = pick_reward(values)
            if isinstance(chosen, (int, float)):
                per_step[step].append(float(chosen))
    scores: dict[str, float | None] = {
        step: (sum(values) / len(values) if values else None)
        for step, values in sorted(per_step.items())
    }
    return scores or None


_MEMBER_COLUMNS = (
    "trial_id",
    "seat_name",
    "role",
    "labels",
    "planned_cli",
    "planned_model",
    "planned_reasoning",
    "observed_cli",
    "observed_model",
    "observed_version",
    "observed_reasoning",
)


def _mapping(row: Any, columns: Sequence[str]) -> dict[str, Any]:
    """A result row as a mapping keyed by its selected column names."""
    return (
        dict(row) if isinstance(row, Mapping) else dict(zip(columns, row, strict=True))
    )


async def enrich_row_metadata(
    session: AsyncSession, specs: Sequence[RowSpec]
) -> list[
    tuple[CompetitorKind, LeaderboardTeamRead | None, dict[str, float | None] | None]
]:
    """Load sanitized team rosters, lineup labels and step scores for stored rows."""
    if not specs:
        return []
    all_trials = sorted({tid for spec in specs for tid in spec.trial_ids})
    root_by_trial: dict[UUID, UUID] = {}
    if all_trials:
        outcome_rows = await session.execute(
            sa.select(TrialOutcome.trial_id, TrialOutcome.root_trial_id).where(
                TrialOutcome.trial_id == sa.any_(uuid_array(all_trials))
            )
        )
        root_by_trial = {a: b for a, b in outcome_rows.all()}
    root_ids = sorted(
        {root_by_trial.get(tid, tid) for tid in all_trials} | set(all_trials)
    )
    members_by_root: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    if root_ids:
        result = await session.execute(
            sa.select(
                TrialTeamMember.trial_id,
                TrialTeamMember.seat_name,
                TrialTeamMember.role,
                TrialTeamMember.labels,
                TrialTeamMember.planned_cli,
                TrialTeamMember.planned_model,
                TrialTeamMember.planned_reasoning,
                TrialTeamMember.observed_cli,
                TrialTeamMember.observed_model,
                TrialTeamMember.observed_version,
                TrialTeamMember.observed_reasoning,
            )
            .where(TrialTeamMember.trial_id == sa.any_(uuid_array(root_ids)))
            .order_by(TrialTeamMember.trial_id, TrialTeamMember.seat_name)
        )
        for row in result.all():
            values = _mapping(row, _MEMBER_COLUMNS)
            members_by_root[values["trial_id"]].append(values)
    rewards_by_trial: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    if all_trials:
        result = await session.execute(
            sa.select(
                TrialReward.trial_id, TrialReward.dimension, TrialReward.value
            ).where(
                TrialReward.trial_id == sa.any_(uuid_array(all_trials)),
                TrialReward.status == "scored",
                TrialReward.dimension.like("%/%"),
            )
        )
        for row in result.all():
            values = _mapping(row, ("trial_id", "dimension", "value"))
            rewards_by_trial[values["trial_id"]].append(values)
    results: list[
        tuple[
            CompetitorKind, LeaderboardTeamRead | None, dict[str, float | None] | None
        ]
    ] = []
    bare_seats: list[list[LeaderboardTeamSeatRead]] = []
    for spec in specs:
        roots = [root_by_trial.get(tid, tid) for tid in spec.trial_ids] + list(
            spec.trial_ids
        )
        members = [
            member
            for root in dict.fromkeys(roots)
            for member in members_by_root.get(root, ())
        ]
        seats = [_seat_from_member(member) for member in _merge_members(members)]
        seats = seats or _seats_from_config(spec.config)
        steps = _step_scores(
            [
                reward
                for tid in spec.trial_ids
                for reward in rewards_by_trial.get(tid, ())
            ]
        )
        if seats:
            bare_seats.append(seats)
            options = spec.config.get("agent_options")
            launcher: Literal["team", "package"] = (
                "package"
                if isinstance(options, Mapping) and options.get("launcher") == "package"
                else "team"
            )
            results.append(
                ("team", LeaderboardTeamRead(launcher=launcher, seats=seats), steps)
            )
        else:
            results.append(
                (
                    "unresolved" if _infer_kind(spec.config) != "single" else "single",
                    None,
                    steps,
                )
            )
    all_lineups = [
        [seat.model_dump(mode="json") for seat in seats] for seats in bare_seats
    ]
    labelled: list[LeaderboardTeamRead | None] = []
    seat_index = 0
    for _kind, team, _steps in results:
        if team is None:
            labelled.append(None)
            continue
        seats = bare_seats[seat_index]
        others = [lineup for idx, lineup in enumerate(all_lineups) if idx != seat_index]
        label = build_team_label(
            [seat.model_dump(mode="json") for seat in seats], others
        )
        seat_index += 1
        labelled.append(team.model_copy(update={"label": label}))
    return [
        (kind, team, steps)
        for (kind, _old, steps), team in zip(results, labelled, strict=True)
    ]


async def enrich_benchmark_rows(session: AsyncSession, rows: Sequence[Any]) -> None:
    """Attach sanitized team meta and step scores to built benchmark rows."""
    if not rows:
        return
    specs: list[RowSpec] = []
    for row in rows:
        config = _row_config(row)
        evidence = row.evidence if hasattr(row, "evidence") else ()
        included = [item for item in evidence if item.included]
        chosen = included or list(evidence)
        specs.append(RowSpec(config, tuple(item.trial_id for item in chosen)))
    enriched = await enrich_row_metadata(session, specs)
    for row, (kind, team, steps) in zip(rows, enriched, strict=True):
        row.competitor_kind = kind
        row.team = team
        row.step_scores = steps
