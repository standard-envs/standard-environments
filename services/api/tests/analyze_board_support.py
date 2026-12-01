"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import (
    FINISHED,
    _benchmark,
    _trial,
)
from test_sync_reads import sync_enabled  # noqa: F401  (the fixture)

from ge_api.db.tables import (
    AnalyzeGroupStats,
)
from ge_api.services import (
    analyze_parts,
)
from ge_api.testing import (
    build_benchmark_boards,
)

#: Two models over three tasks: model-a ahead on every task.
REWARDS = {"model-a": (1.0, 0.6, 0.2), "model-b": (0.4, 0.4, 0.0)}
#: Three complete run groups, the fewest that give a task correlation matrix.
THREE = {**REWARDS, "model-c": (0.9, 0.1, 0.5)}
#: Four tasks of which model-a and model-b skipped the last: one complete run group.
SAMPLED = {
    "model-a": (1.0, 0.6, 0.2, None),
    "model-b": (0.4, 0.4, 0.0, None),
    "model-c": (0.9, 0.1, 0.5, 1.0),
}


async def _scored(session, rewards=REWARDS):
    """A benchmark whose one launch ran every task once per model, scored; a `None`
    reward is a task that model never ran."""
    benchmark, tasks = await _benchmark(session, len(next(iter(rewards.values()))))
    group = await _launch(session, benchmark, tasks, tasks)
    for model, values in rewards.items():
        for index, (task, reward) in enumerate(zip(tasks, values, strict=True)):
            if reward is None:
                continue
            await _trial(
                session,
                group,
                task,
                model=model,
                reward=reward,
                cost=0.25,
                tokens=(1000, 400, 200),
                finished_at=FINISHED + timedelta(minutes=index),
            )
    return benchmark, tasks, group


async def _boards(session, benchmark):
    """The benchmark's stored board rows as they are now, by group and partition, each
    with its document assembled from its parts; a refresh keeps the row, so a copy."""
    rows = list(
        await session.scalars(
            sa.select(AnalyzeGroupStats)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(AnalyzeGroupStats.group_id, AnalyzeGroupStats.partition_id)
            .execution_options(populate_existing=True)
        )
    )
    documents = await analyze_parts.read_documents(session, [r.board_id for r in rows])
    # The stored page's deferred columns stay unloaded: reading one would load it
    # lazily, which an async session refuses.
    return [
        SimpleNamespace(
            **{
                c.key: getattr(row, c.key)
                for c in sa.inspect(row).mapper.column_attrs
                if c.key not in sa.inspect(row).unloaded
            },
            document=documents.get(row.board_id, {}),
        )
        for row in rows
    ]


async def _rebuilt(session, benchmark):
    """The legacy group's board, recalculated from the stored values as they are now."""
    await build_benchmark_boards(session, benchmark)
    [stored] = await _boards(session, benchmark)
    return stored.document


@pytest.fixture
def starts(monkeypatch):
    """The (kind, owner) pairs the process asked to rebuild, in order."""
    from ge_api.services import analyze_rebuild

    asked: list[tuple[str, UUID]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    return asked
