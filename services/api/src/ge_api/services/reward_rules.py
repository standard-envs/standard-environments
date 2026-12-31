"""Resolve each task to its reward map row from the dataset it belongs to."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    Task,
    Trial,
)
from ge_api.services.reward_policy import pick_reward
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_evidence import is_team_trial_payload
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION
from ge_core.reward_map import (
    DEFAULT_ROW,
    ProjectedReward,
    RewardMapRow,
    matching_reward_key,
    project_reward,
    reward_row_for_key,
)


async def _origins(session: AsyncSession, task_ids: set[UUID]) -> dict[UUID, set[UUID]]:
    """Each task's own id plus every ancestor it was forked from, by fork digest."""
    origins: dict[UUID, set[UUID]] = {task_id: {task_id} for task_id in task_ids}
    # Each task reached so far, with the requested tasks whose ancestry holds it.
    reached: dict[UUID, set[UUID]] = {task_id: {task_id} for task_id in task_ids}
    frontier = {task_id: {task_id} for task_id in task_ids}
    # Review (#1265): no depth cap; production fork chains are one deep (269 forked
    # tasks, 2026-10-28), and a cap needs a measured reason.
    while frontier:
        parents = await session.execute(
            sa.select(Task.task_id, Task.forked_from_digest).where(
                Task.task_id == sa.any_(uuid_array(frontier)),
                Task.forked_from_digest.is_not(None),
            )
        )
        wanted: dict[str, set[UUID]] = defaultdict(set)
        for task_id, digest in parents:
            wanted[digest] |= frontier[task_id]
        frontier = {}
        if not wanted:
            break
        for parent_id, digest in await session.execute(
            sa.select(Task.task_id, Task.digest).where(Task.digest.in_(list(wanted)))
        ):
            # A parent already reached still walks on for roots it has not carried.
            if new := wanted[digest] - reached.setdefault(parent_id, set()):
                reached[parent_id] |= new
                frontier.setdefault(parent_id, set()).update(new)
                for root in new:
                    origins[root].add(parent_id)
    return origins


async def reward_keys(
    session: AsyncSession, task_ids: Iterable[UUID | None]
) -> dict[UUID, str | None]:
    """The registry key of each task's reward map row (its dataset's or its fork
    ancestor's), None where the task takes today's default."""
    wanted = {task_id for task_id in task_ids if task_id is not None}
    if not wanted:
        return {}
    origins = await _origins(session, wanted)
    every = set().union(*origins.values())
    names: dict[UUID, set[str]] = defaultdict(set)
    families: dict[UUID, set[str]] = defaultdict(set)
    rows = await session.execute(
        sa.select(
            CanonicalDatasetTask.task_id,
            CanonicalDatasetPublication.name,
            DatasetPipelineDefinition.catalog_dataset_id,
            DatasetPipelineDefinition.family,
        )
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .outerjoin(
            DatasetPipelineRun,
            DatasetPipelineRun.publication_dataset_id
            == CanonicalDatasetPublication.dataset_id,
        )
        .outerjoin(
            DatasetPipelineDefinition,
            DatasetPipelineDefinition.definition_id == DatasetPipelineRun.definition_id,
        )
        .where(CanonicalDatasetTask.task_id == sa.any_(uuid_array(every)))
    )
    for task_id, name, catalog_id, family in rows:
        names[task_id] |= {name, *([catalog_id] if catalog_id else [])}
        if family:
            families[task_id].add(family)
    resolved: dict[UUID, str | None] = {}
    # Review (#1265): a fork's own memberships join its ancestors'; no fork's own
    # mapped row differs from an ancestor's (269 forks, 2026-10-28).
    for task_id, sources in origins.items():
        datasets = set().union(*(names[s] for s in sources))
        found = set().union(*(families[s] for s in sources))
        resolved[task_id] = matching_reward_key(datasets, found)
    return resolved


async def reward_rows(
    session: AsyncSession, task_ids: Iterable[UUID | None]
) -> dict[UUID, RewardMapRow]:
    """The reward map row of each task."""
    keys = await reward_keys(session, task_ids)
    return {task_id: reward_row_for_key(key) for task_id, key in keys.items()}


def reward_agent_name(agent: str, payload: object, *, recorded_team: bool) -> str:
    """Use the lineup's reward for a recorded team or explicit team result."""
    if (
        recorded_team
        or (isinstance(payload, dict) and payload.get("lineup_digest"))
        or is_team_trial_payload(payload, agent_name=agent)
    ):
        return TEAM_HARNESS
    return agent


def reward_agent(trial: Trial) -> str:
    """Select the reward rule for a loaded trial, including a rosterless regrade."""
    options = (trial.evaluation_config or {}).get("agent_options") or {}
    return reward_agent_name(
        trial.agent_name, trial.harbor_payload, recorded_team=bool(options.get("seats"))
    )


def project_trial_reward(
    scored: dict[str, float], row: RewardMapRow, *, worked: bool, agent_name: str
) -> ProjectedReward:
    """Use a team's rubric aggregate for both grade and pass, preserving sentinels."""
    if agent_name == TEAM_HARNESS:
        if PREFERRED_REWARD_DIMENSION not in scored:
            return ProjectedReward(score=None, solved=None, unscored=True)
        row = RewardMapRow(sentinel=row.sentinel)
    return project_reward(scored, row, worked=worked)


def display_reward(
    entries: Iterable[tuple[str, float | None]],
    row: RewardMapRow,
    *,
    worked: bool,
    agent_name: str,
) -> tuple[str | None, float | None]:
    """The grade every trial read shows: `pick_reward` through *row*'s score dimension,
    with the row's sentinel read as projection reads it (0 if *worked*, else none)."""
    entries = list(entries)
    scored = {name: value for name, value in entries if value is not None}
    projected = project_trial_reward(scored, row, worked=worked, agent_name=agent_name)
    if projected.unscored:
        return None, None
    if agent_name == TEAM_HARNESS:
        return PREFERRED_REWARD_DIMENSION, projected.score
    dimension, value = pick_reward(entries, row.score)
    return dimension, projected.score if projected.sentinel else value


def display_solved(
    entries: Iterable[tuple[str, float | None]],
    row: RewardMapRow,
    *,
    worked: bool,
    agent_name: str,
) -> bool | None:
    """The pass verdict a trial read shows beside `display_reward`: *row*'s pass
    dimension, read as projection reads it, the sentinel included."""
    return project_trial_reward(
        {name: v for name, v in entries if v is not None},
        row,
        worked=worked,
        agent_name=agent_name,
    ).solved


def row_of(rules: dict[UUID, RewardMapRow], task_id: UUID | None) -> RewardMapRow:
    """*task_id*'s row in *rules*, today's default for a trial with no task."""
    return DEFAULT_ROW if task_id is None else rules.get(task_id, DEFAULT_ROW)
