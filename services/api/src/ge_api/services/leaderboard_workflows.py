"""Workflow capability discovery and sanitized team metadata for leaderboard pages."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import CustomBenchmark, Task, Trial, TrialReward, TrialTeamMember
from ge_api.schemas import (
    BenchmarkLeaderboardRow,
    LeaderboardCompetitorMeta,
    LeaderboardTeamRead,
    LeaderboardTeamSeatRead,
    LeaderboardWorkflowsRead,
)
from ge_api.services.effective_effort import (
    DEFAULT_EFFORT_LABEL,
    team_effort_label,
    team_levels,
)
from ge_api.services.evaluation_config_lineage import (
    MEMBER_FACTS,
    member_seat_config_map,
    seat_drifted,
)
from ge_api.services.leaderboard_facets import extract_workflow_facets, lineup_labels
from ge_api.services.reward_policy import pick_reward
from ge_cli_core.scrubber import scrub
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.reward_dimensions import step_namespaces
from ge_core.ports.identity import Principal

WORKFLOW_ENRICHED = "workflow_enriched"

_PRIVATE_TEXT = re.compile(
    r"(?:api[_ -]?key|secret|password|token|bearer)\s*[:=]|-----BEGIN |"
    r"sk-[A-Za-z0-9_-]{8,}|(?:^|[\s'\"(])(?:/(?:home|tmp|var|etc|Users|private|workspace|mnt|opt)/|[A-Za-z]:\\)",
    re.IGNORECASE,
)
_SECRET_KEY = re.compile(
    r"(?:api[_ -]?key|secret|password|token|credential|prompt)", re.IGNORECASE
)


def safe_team_text(value: object) -> str | None:
    """Public-safe stripped text, free of obvious credential markers."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or _PRIVATE_TEXT.search(cleaned) or scrub(cleaned) != cleaned:
        return None
    return cleaned


def safe_team_labels(value: object) -> dict[str, str]:
    """Flat string labels; non-string or unsafe entries are dropped."""
    if not isinstance(value, Mapping):
        return {}
    labels: dict[str, str] = {}
    for raw_key, raw_value in sorted(value.items(), key=lambda item: str(item[0])):
        key = safe_team_text(raw_key)
        text = safe_team_text(raw_value)
        if key is not None and text is not None and not _SECRET_KEY.search(key):
            labels[key] = text
    return labels


_safe_text = safe_team_text
_safe_labels = safe_team_labels


@dataclass(frozen=True, slots=True)
class TaskWorkflowFlag:
    """The indexed task columns workflow discovery reads, with no bundle open."""

    tags: tuple[str, ...] = ()
    runtime_has_explicit_steps: bool | None = None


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
    if base is None:
        facets = extract_workflow_facets([_row_mapping(row) for row in rows])
        kinds = facets["kinds"]
        base = LeaderboardWorkflowsRead(
            roles=facets["roles"],
            label_keys=list(facets["labels"]),
            steps=facets["steps"],
            counts={
                kind: kinds.get(kind, 0) for kind in ("single", "team", "unresolved")
            },
        )
    team = base.counts.get("team", 0) > 0
    single = base.counts.get("single", 0) > 0
    multi = bool(base.steps)
    for task in tasks:
        tags = getattr(task, "tags", None) or ()
        team |= TEAM_HARNESS in tags
        single |= TEAM_HARNESS not in tags
        steps = getattr(task, "runtime_has_explicit_steps", None)
        multi |= "multi-step" in tags or steps is True
    modes = dict(single=single, team=team, multi_step=multi, mixed=single and team)
    return base.model_copy(update={"modes": [name for name, on in modes.items() if on]})


async def load_task_workflow_flags(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    task_ids: Sequence[UUID],
) -> list[TaskWorkflowFlag]:
    """Read visible flags for the exact task snapshot the legacy comparison scores."""
    from ge_api.services.leaderboard_groups import _group_task_access

    if not task_ids:
        return []
    query = sa.select(Task.tags, Task.runtime_has_explicit_steps).where(
        _group_task_access(benchmark, principal),
        Task.task_id == sa.any_(uuid_array(task_ids)),
    )
    result = await session.execute(query)
    return [TaskWorkflowFlag(tuple(tags or ()), steps) for tags, steps in result.all()]


def row_group(row: BenchmarkLeaderboardRow) -> UUID | None:
    """The model group a Model groups row stands for; None for a Standard row."""
    # Review finding (PR 1382, a model row could lose `model_group_id` and pass as
    # Standard) does not hold: `LeaderboardModelRow` requires the field, and the
    # builder also takes Standard rows, which have none, so this reads it where present.
    return getattr(row, "model_group_id", None)


def row_id(row: BenchmarkLeaderboardRow) -> str:
    """A row's board identity: its model group, since two groups of one model share a
    configuration id, else its configuration."""
    group = row_group(row)
    return row.configuration_id if group is None else f"group:{group.hex}"


def live_workflows(
    tasks: Iterable[Any],
    rows: Sequence[BenchmarkLeaderboardRow],
    metadata: Mapping[str, LeaderboardCompetitorMeta] | None = None,
) -> LeaderboardWorkflowsRead:
    """Label the final projected configurations before sorting or storing the page."""
    for row in rows:
        meta = (
            metadata[row_id(row)]
            if metadata is not None
            else initial_metadata(dict(row.configuration), row.original_configurations)
        )
        if metadata is not None:
            row.step_scores = meta.step_scores
        row.competitor_kind, row.team = meta.competitor_kind, meta.team
    unique = {row_id(row): row for row in rows}
    if metadata is None:
        _label([row.team for row in unique.values() if row.team])
    return workflow_descriptor(tasks, unique.values())


def _seat(name: str, plan: Mapping[str, Any]) -> LeaderboardTeamSeatRead:
    """Read the public fields of one configured seat."""
    cli = _safe_text(plan.get("cli"))
    reasoning = _safe_text(plan.get("reasoning"))
    return LeaderboardTeamSeatRead(
        name=name,
        role=_safe_text(plan.get("role")),
        labels=_safe_labels(plan.get("labels")),
        cli=cli,
        model=_safe_text(plan.get("model")),
        reasoning=reasoning,
        effective_reasoning=reasoning
        or (DEFAULT_EFFORT_LABEL if cli and cli != "script" else None),
        harness_version=_safe_text(plan.get("harness_version")),
    )


def _launcher(config: Mapping[str, Any]) -> Literal["team", "package"]:
    """For unstamped rosters the platform team harness identifies a hosted launch."""
    launcher = (config.get("agent_options") or {}).get("launcher")
    if launcher == "package" or launcher == "team":
        return launcher
    return "team" if config.get("harness") == TEAM_HARNESS else "package"


def initial_metadata(
    config: Mapping[str, Any], originals: Sequence[Mapping[str, Any]] = ()
) -> LeaderboardCompetitorMeta:
    """Read the frozen roster after projection, without guessing mixed seat plans."""
    options = config.get("agent_options") or {}
    plans = options.get("seats")
    if options.get("launcher") == "Mixed":
        return LeaderboardCompetitorMeta(competitor_kind="unresolved")
    if not isinstance(plans, Mapping) or not plans:
        unresolved = (
            "seats" in options
            or options.get("lineup_digest")
            or config.get("harness") == TEAM_HARNESS
            or config.get("model_provider") == TEAM_HARNESS
        )
        return LeaderboardCompetitorMeta(
            competitor_kind="unresolved" if unresolved else "single"
        )
    launcher = _launcher(config)
    if any(_launcher(original) != launcher for original in originals):
        return LeaderboardCompetitorMeta(competitor_kind="unresolved")
    seats = []
    for key, plan in sorted(plans.items()):
        if not isinstance(plan, Mapping) or not (name := _safe_text(key)):
            return LeaderboardCompetitorMeta(competitor_kind="unresolved")
        seats.append(_seat(name, plan))
    return LeaderboardCompetitorMeta(
        competitor_kind="team",
        team=LeaderboardTeamRead(launcher=launcher, seats=seats),
    )


def batch_metadata(
    configs: Iterable[Mapping[str, Any]],
) -> list[LeaderboardCompetitorMeta]:
    """Label lineups together so each page and stored row keeps the same label."""
    results = [initial_metadata(config) for config in configs]
    _label([meta.team for meta in results if meta.team])
    return results


def _label(teams: list[LeaderboardTeamRead]) -> None:
    """Disambiguate the full batch, including identical seats on different launchers."""
    labels = lineup_labels([team.model_dump() for team in teams])
    for team, label in zip(teams, labels, strict=True):
        team.label = label
        for seat in team.seats:
            if seat.reasoning == seat.effective_reasoning:
                seat.reasoning = None


@dataclass(frozen=True, slots=True)
class WorkflowInput:
    """A final configuration and its counted grade-to-root mapping."""

    config: Mapping[str, Any]
    counted: Mapping[UUID, UUID]
    originals: Sequence[Mapping[str, Any]] = ()


def _consensus(
    item: WorkflowInput, members: Mapping[UUID, list[Mapping[str, Any]]]
) -> LeaderboardCompetitorMeta:
    """Compare plans before combining observations from different roots."""
    config = item.config
    options = config.get("agent_options") or {}
    roots = set(item.counted.values())
    rosters = [members[root] for root in roots if root in members]
    if not rosters or options.get("seats") == "Mixed":
        return initial_metadata(config, item.originals)
    plans = member_seat_config_map(rosters[0])
    if any(member_seat_config_map(rows) != plans for rows in rosters[1:]):
        return LeaderboardCompetitorMeta(competitor_kind="unresolved")
    frozen = options.get("seats") or {}
    if frozen:
        if not isinstance(frozen, Mapping) or plans.keys() != frozen.keys():
            return LeaderboardCompetitorMeta(competitor_kind="unresolved")
        for name, plan in plans.items():
            configured = frozen[name]
            if not isinstance(configured, Mapping) or any(
                configured.get(key) != value for key, value in plan.items()
            ):
                return LeaderboardCompetitorMeta(competitor_kind="unresolved")
    elif len(roots) != len(rosters):
        return LeaderboardCompetitorMeta(competitor_kind="unresolved")
    meta = initial_metadata(
        {**config, "agent_options": {**options, "seats": frozen or plans}},
        item.originals,
    )
    if meta.team is None:
        return meta
    by_name: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for roster in rosters:
        for member in roster:
            by_name[member["seat_name"]].append(member)
    for seat in meta.team.seats:
        facts = by_name[seat.name]
        roles = {_safe_text(m["role"]) for m in facts}
        agreed = len(facts) == len(roots)
        seat.role = roles.pop() if agreed and len(roles) == 1 else None
        labels = [_safe_labels(m["labels"]) for m in facts]
        seat.labels = {
            key: value
            for key, value in labels[0].items()
            if agreed and all(other.get(key) == value for other in labels[1:])
        }
        levels = team_levels(
            (
                (
                    m["planned_cli"],
                    m["planned_reasoning"],
                    m["observed_cli"],
                    m["observed_reasoning"],
                )
                for m in facts
            ),
            None,
        )
        if not agreed:
            levels.extend(team_levels([(seat.cli, seat.reasoning, None, None)], None))
        seat.effective_reasoning = (
            _safe_text(team_effort_label(levels)) or seat.effective_reasoning
        )
        seat.drifted = any(
            seat_drifted(
                m["planned_cli"],
                m["planned_model"],
                m["planned_reasoning"],
                m["observed_cli"],
                m["observed_model"],
                m["observed_reasoning"],
            )
            for m in facts
        )
    return meta


def scored_step_candidate() -> sa.ColumnElement[bool]:
    """Prefilter flattened dimensions before checking exact verifier provenance."""
    return sa.and_(TrialReward.status == "scored", TrialReward.dimension.contains("/"))


def _step_query(grades: set[UUID]) -> sa.Select[Any]:
    """Read scored candidates and the step names and verifier maps they may match."""
    candidates = (
        sa.select(
            TrialReward.trial_id,
            sa.func.jsonb_object_agg(TrialReward.dimension, TrialReward.value).label(
                "rewards"
            ),
        )
        .where(
            TrialReward.trial_id == sa.any_(uuid_array(grades)), scored_step_candidate()
        )
        .group_by(TrialReward.trial_id)
        .subquery()
    )
    steps = Trial.harbor_payload["step_results"]
    element = sa.func.jsonb_array_elements(
        sa.case(
            (sa.func.jsonb_typeof(steps) == "array", steps),
            else_=sa.literal([], type_=JSONB),
        )
    ).table_valued(sa.column("value", JSONB), with_ordinality="ordinality")
    step = element.c.value
    projection = sa.func.jsonb_build_object(
        "step_name",
        step["step_name"],
        "verifier_result",
        sa.func.jsonb_build_object("rewards", step["verifier_result"]["rewards"]),
    )
    records = (
        sa.select(
            sa.func.jsonb_agg(aggregate_order_by(projection, element.c.ordinality))
        )
        .select_from(element)
        .correlate(Trial)
        .scalar_subquery()
    )
    return sa.select(
        candidates.c.trial_id, records.label("step_results"), candidates.c.rewards
    ).join(Trial, Trial.trial_id == candidates.c.trial_id)


def _step_scores(
    steps: list[Mapping[str, Any]], rewards: Mapping[str, float]
) -> dict[str, float]:
    """Choose one scored dimension per actual step of a grade."""
    scores = {}
    for namespace, step in zip(step_namespaces(steps), steps, strict=True):
        name = _safe_text(namespace)
        dimensions = (step.get("verifier_result") or {}).get("rewards") or {}
        if name is None or not isinstance(dimensions, Mapping):
            continue
        _, value = pick_reward(
            (key, rewards.get(f"{namespace}/{key}")) for key in dimensions
        )
        if value is not None:
            scores[name] = value
    return scores


async def enriched_metadata(
    session: AsyncSession, items: Sequence[WorkflowInput]
) -> list[LeaderboardCompetitorMeta]:
    """Fetch root agents and counted grade rewards in two batches before labelling."""
    roots = {root for item in items for root in item.counted.values()}
    grades = {grade for item in items for grade in item.counted}
    members: dict[UUID, list[Mapping[str, Any]]] = defaultdict(list)
    scores: dict[UUID, dict[str, float]] = {}
    if roots:
        query = sa.select(
            TrialTeamMember.trial_id,
            TrialTeamMember.role,
            TrialTeamMember.labels,
            *MEMBER_FACTS,
        ).where(TrialTeamMember.trial_id == sa.any_(uuid_array(roots)))
        for member in (await session.execute(query)).mappings().all():
            members[member["trial_id"]].append(dict(member))
        for grade, steps, rewards in (await session.execute(_step_query(grades))).all():
            scores[grade] = _step_scores(steps or [], rewards)
    results = []
    for item in items:
        meta = _consensus(item, members)
        values: dict[str, list[float]] = defaultdict(list)
        for grade in item.counted:
            for name, value in scores.get(grade, {}).items():
                values[name].append(value)
        if values:
            meta.step_scores = {key: fmean(values[key]) for key in sorted(values)}
        results.append(meta)
    _label([meta.team for meta in results if meta.team])
    return results


async def scored_workflows(
    session: AsyncSession,
    tasks: Iterable[Any],
    rows: Sequence[BenchmarkLeaderboardRow],
    roots: Mapping[UUID, UUID],
) -> LeaderboardWorkflowsRead:
    """Use included evidence from complete and unfinished projections together."""
    inputs = {
        row_id(row): WorkflowInput(
            dict(row.configuration),
            {e.trial_id: roots[e.trial_id] for e in row.evidence if e.included},
            row.original_configurations,
        )
        for row in rows
    }
    metadata = await enriched_metadata(session, list(inputs.values()))
    return live_workflows(tasks, rows, dict(zip(inputs, metadata, strict=True)))
