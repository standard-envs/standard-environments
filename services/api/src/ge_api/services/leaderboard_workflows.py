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
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TrialOutcome,
    TrialReward,
    TrialTeamMember,
)
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    CompetitorKind,
    LeaderboardTeamRead,
    LeaderboardTeamSeatRead,
    LeaderboardWorkflowsRead,
)
from ge_api.services.effective_effort import DEFAULT_EFFORT_LABEL
from ge_api.services.evaluation_config_lineage import (
    MEMBER_FACTS,
    member_seat_config_map,
    seat_drifted,
)
from ge_api.services.leaderboard_facets import extract_workflow_facets, lineup_labels
from ge_api.services.reward_policy import pick_reward
from ge_core.ports.identity import Principal

_SECRET = re.compile(
    r"(?:api[_ -]?key|secret|password|token|bearer)\s*[:=]|-----BEGIN |"
    r"sk-[A-Za-z0-9_-]{8,}|(?:^|[\s'\"(])(?:/(?:home|tmp|var|etc|Users|private|workspace|mnt|opt)/|[A-Za-z]:\\)",
    re.IGNORECASE,
)
_SECRET_KEY = re.compile(
    r"(?:api[_ -]?key|secret|password|token|credential|prompt)", re.IGNORECASE
)


def _safe_text(value: object) -> str | None:
    """Public-safe stripped text, free of obvious credential markers."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or _SECRET.search(cleaned):
        return None
    return cleaned


def _safe_labels(value: object) -> dict[str, str]:
    """Flat string labels; non-string or unsafe entries are dropped."""
    if not isinstance(value, Mapping):
        return {}
    labels: dict[str, str] = {}
    for raw_key, raw_value in sorted(value.items(), key=lambda item: str(item[0])):
        key = _safe_text(raw_key)
        text = _safe_text(raw_value)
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
    """Read just the fields consumed by the facet library."""
    if isinstance(row, Mapping):
        return row
    return row.model_dump(include={"competitor_kind", "team", "step_scores"})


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
    benchmark: CustomBenchmark,
    principal: Principal | None,
    task_ids: Sequence[UUID] | None = None,
) -> list[TaskWorkflowFlag]:
    """Read the visible snapshot or current member flags under the group access rule."""
    from ge_api.services.leaderboard_groups import _group_task_access

    if task_ids is not None and not task_ids:
        return []
    query = sa.select(Task.tags, Task.runtime_has_explicit_steps).where(
        _group_task_access(benchmark, principal)
    )
    if task_ids is None:
        query = query.join(
            CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id
        ).where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
    else:
        query = query.where(Task.task_id == sa.any_(uuid_array(task_ids)))
    result = await session.execute(query)
    return [TaskWorkflowFlag(tuple(tags or ()), steps) for tags, steps in result.all()]


def attach_workflows(page: BenchmarkLeaderboardPage, tasks: Iterable[Any]) -> None:
    """Preserve the complete descriptor when a stored page has been sliced."""
    if page.workflows is None:
        page.workflows = workflow_descriptor(tasks, [*page.items, *page.incomplete])


def live_workflows(
    tasks: Iterable[Any], rows: Sequence[BenchmarkLeaderboardRow]
) -> LeaderboardWorkflowsRead:
    """Label competing lineups and collect facets before slicing the live page."""
    _label([row.team for row in rows if row.team])
    return workflow_descriptor(tasks, rows)


type Metadata = tuple[
    CompetitorKind, LeaderboardTeamRead | None, dict[str, float | None] | None
]


def _seat(
    name: str, plan: Mapping[str, Any], member: Mapping[str, Any]
) -> LeaderboardTeamSeatRead:
    """Display planned identity alongside runtime effort and drift."""
    cli = _safe_text(plan.get("cli"))
    reasoning = _safe_text(plan.get("reasoning"))
    observed = _safe_text(member.get("observed_reasoning"))
    return LeaderboardTeamSeatRead(
        name=name,
        role=_safe_text(member.get("role")),
        labels=_safe_labels(member.get("labels")),
        cli=cli,
        model=_safe_text(plan.get("model")),
        reasoning=reasoning,
        effective_reasoning=observed
        or reasoning
        or (DEFAULT_EFFORT_LABEL if cli and cli != "script" else None),
        harness_version=_safe_text(
            plan.get("harness_version") or member.get("observed_version")
        ),
        drifted=bool(member.get("drifted")),
    )


def row_metadata(
    config: Mapping[str, Any], members: Iterable[Mapping[str, Any]]
) -> Metadata:
    """Prefer the root trial's lineup and use frozen seats before ingest."""
    options = config.get("agent_options") or {}
    by_name: dict[str, dict[str, Any]] = {}
    for member in members:
        seat = by_name.setdefault(member["seat_name"], dict(member))
        seat["labels"] = {**(seat.get("labels") or {}), **(member.get("labels") or {})}
        if seat_drifted(
            member["planned_cli"],
            member["planned_model"],
            member["planned_reasoning"],
            member["observed_cli"],
            member["observed_model"],
            member["observed_reasoning"],
        ):
            seat["drifted"] = True
    frozen = options.get("seats")
    plans = member_seat_config_map(list(by_name.values())) if by_name else frozen
    seats = (
        [
            _seat(name, plan, by_name.get(key, plan))
            for key, plan in sorted(plans.items())
            if isinstance(plan, Mapping) and (name := _safe_text(key))
        ]
        if isinstance(plans, Mapping)
        else []
    )
    if not seats:
        unresolved = (
            frozen
            or options.get("lineup_digest")
            or config.get("harness") == "team-harness"
        )
        return ("unresolved" if unresolved else "single", None, None)
    launcher: Literal["package", "team"] = (
        "package" if options.get("launcher") == "package" else "team"
    )
    return "team", LeaderboardTeamRead(launcher=launcher, seats=seats), None


def _label(teams: list[LeaderboardTeamRead]) -> None:
    """Disambiguate the full batch, including identical seats on different launchers."""
    labels = lineup_labels([team.model_dump() for team in teams])
    for team, label in zip(teams, labels, strict=True):
        team.label = label
        for seat in team.seats:
            if seat.reasoning == seat.effective_reasoning:
                seat.reasoning = None


def initial_metadata(configuration: Mapping[str, Any]) -> Metadata:
    """Live row metadata without a trial read."""
    kind, team, steps = row_metadata(configuration, ())
    if team:
        _label([team])
    return kind, team, steps


@dataclass(frozen=True, slots=True)
class RowSpec:
    """A public configuration and its counted grades."""

    config: Mapping[str, Any]
    trial_ids: tuple[UUID, ...]


def _step_scores(
    rewards: Sequence[Mapping[str, Any]],
) -> dict[str, float | None] | None:
    """Average each step’s chosen reward over the grades that scored it."""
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


async def enrich_row_metadata(
    session: AsyncSession, specs: Sequence[RowSpec]
) -> list[Metadata]:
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
        root_by_trial = {a: b or a for a, b in outcome_rows.all()}
    root_ids = sorted({root_by_trial.get(tid, tid) for tid in all_trials})
    members_by_root: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    if root_ids:
        result = await session.execute(
            sa.select(
                TrialTeamMember.trial_id,
                TrialTeamMember.role,
                TrialTeamMember.labels,
                *MEMBER_FACTS,
            )
            .where(TrialTeamMember.trial_id == sa.any_(uuid_array(root_ids)))
            .order_by(TrialTeamMember.trial_id, TrialTeamMember.seat_name)
        )
        for row in result.all():
            values = dict(row._mapping)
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
            values = dict(row._mapping)
            rewards_by_trial[values["trial_id"]].append(values)
    results: list[Metadata] = []
    for spec in specs:
        roots = sorted({root_by_trial.get(tid, tid) for tid in spec.trial_ids})
        kind, team, _ = row_metadata(
            spec.config, (member for root in roots for member in members_by_root[root])
        )
        steps = _step_scores(
            [reward for tid in spec.trial_ids for reward in rewards_by_trial[tid]]
        )
        results.append((kind, team, steps))
    _label([team for _, team, _ in results if team])
    return results


async def enrich_page(session: AsyncSession, page: BenchmarkLeaderboardPage) -> None:
    """Enrich rebuild pages before storage, counting unranked model rows once."""
    rows = [*page.items, *page.incomplete]
    specs = []
    for row in rows:
        included = [item for item in row.evidence if item.included]
        specs.append(
            RowSpec(
                row.configuration.model_dump(),
                tuple(item.trial_id for item in included or row.evidence),
            )
        )
    enriched = await enrich_row_metadata(session, specs)
    for row, (kind, team, steps) in zip(rows, enriched, strict=True):
        row.competitor_kind = kind
        row.team = team
        row.step_scores = steps
    by_config = {row.configuration_id: row for row in rows}
    page.workflows = workflow_descriptor((), by_config.values(), base=page.workflows)
