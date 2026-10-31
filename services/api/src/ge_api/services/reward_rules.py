"""Resolve each task to its reward map row from the dataset it belongs to."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    Task,
)
from ge_api.services.reward_policy import pick_reward
from ge_core.reward_map import (
    DEFAULT_ROW,
    RewardMapRow,
    matching_reward_key,
    project_reward,
    reward_row_for_key,
)


async def _origins(session: AsyncSession, task_ids: set[UUID]) -> dict[UUID, set[UUID]]:
    """Each task's own id plus every ancestor its version line was forked from, by fork
    digest; only a fork's first version records one, so later versions read it there."""
    origins: dict[UUID, set[UUID]] = {task_id: {task_id} for task_id in task_ids}
    # Each task reached so far, with the requested tasks whose ancestry holds it.
    reached: dict[UUID, set[UUID]] = {task_id: {task_id} for task_id in task_ids}
    frontier = {task_id: {task_id} for task_id in task_ids}
    # Review (#1265): no depth cap; production fork chains are one deep (269 forked
    # tasks, 2026-10-28), and a cap needs a measured reason.
    while frontier:
        line = aliased(Task)
        parents = await session.execute(
            sa.select(Task.task_id, line.forked_from_digest)
            .join(line, sa.and_(line.org == Task.org, line.name == Task.name))
            .where(
                Task.task_id == sa.any_(uuid_array(frontier)),
                line.forked_from_digest.is_not(None),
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


def display_reward(
    entries: Iterable[tuple[str, float | None]], row: RewardMapRow
) -> tuple[str | None, float | None]:
    """The grade every trial read shows: `pick_reward` through *row*'s score
    dimension, and nothing for the row's "not scored" sentinel, as projection does."""
    entries = list(entries)
    scored = {name: value for name, value in entries if value is not None}
    if project_reward(scored, row).unscored:
        return None, None
    return pick_reward(entries, row.score)


def display_solved(
    entries: Iterable[tuple[str, float | None]], row: RewardMapRow
) -> bool | None:
    """The pass verdict a trial read shows beside `display_reward`: *row*'s pass
    dimension, read as projection reads it; None for the "not scored" sentinel."""
    return project_reward({name: v for name, v in entries if v is not None}, row).solved


def row_of(rules: dict[UUID, RewardMapRow], task_id: UUID | None) -> RewardMapRow:
    """*task_id*'s row in *rules*, today's default for a trial with no task."""
    return DEFAULT_ROW if task_id is None else rules.get(task_id, DEFAULT_ROW)
