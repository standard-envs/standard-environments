"""A stored board's configurations, counted trials and per-task cells.

The board's page builders choose which trials count; this module keeps that choice as
rows (`analyze_board_trials`, `analyze_board_configs`) and the figures of each
(configuration, task, measure) over them (`analyze_board_cells`), recalculating only
the configurations and tasks a change touched."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import AnalyzeBoardCell, AnalyzeBoardConfig, AnalyzeBoardTrial
from ge_api.services import analyze_queries as q
from ge_api.services.board_follow import Follow
from ge_api.services.metric_registry import GRADER_PREFIXES, STORED_METRICS
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.harbor.reward_errors import JUDGE_KINDS

logger = logging.getLogger(__name__)

#: Cells of a board's configurations over its stored trials, before the grader rule.
STORED = q._filled(q.RAW, q.MEMBERS_FROM_TABLE) + q.STORED_CELLS


@dataclass
class ConfigInputs:
    """One configuration's row of a board, and the digests whose trials it admits."""

    key: str
    digests: list[str]
    complete: bool
    compared: bool
    covered_tasks: int
    task_count: int
    #: What its samples cover: (task, version) pairs as parallel lists, and runs.
    sampled_tasks: list[UUID] = field(default_factory=list)
    sampled_versions: list[int | None] = field(default_factory=list)
    sampled_runs: list[UUID] = field(default_factory=list)


def config_keys(ids: Sequence[str]) -> dict[str, str]:
    """Short keys that stay with their configuration across refreshes, so a rank change
    rewrites no cell part: the shortest unique prefix of each digest, eight or more."""
    digests = {i: i.rpartition(":")[2] for i in set(ids)}
    width, longest = 8, max(map(len, digests.values()), default=0)
    while width < longest and len({d[:width] for d in digests.values()}) < len(digests):
        width += 1
    return {i: f"c{d[:width]}" for i, d in digests.items()}


@dataclass
class BoardInputs:
    """What a board build chose: its configurations and the trials each counts, as
    (config key, trial, run group, job, errored attempt)."""

    configs: list[ConfigInputs] = field(default_factory=list)
    members: list[tuple[str, str, str | None, str | None, bool]] = field(
        default_factory=list
    )
    #: Set by a light build, which has already stored these inputs: the split parts it
    #: recalculated, each name with its rows, or None for a part that is gone.
    light: dict[str, list[Any] | None] | None = None


def board_inputs(chosen: Mapping[str, Any], samples: int, runs: bool) -> BoardInputs:
    """The inputs of `_selection`'s choice: its first *samples* trials are leaderboard
    samples, the rest errored attempts; *runs* is False where a trial's pool is no run
    group (a dataset's communal round), so no run group is stored for it."""
    ids: dict[str, str] = chosen["row_ids"]
    digests: dict[str, list[str]] = {}
    for digest, keys in chosen["digests"].items():
        for key in keys:
            digests.setdefault(ids[key], []).append(digest)
    configs = [
        ConfigInputs(
            key=ids[meta["key"]],
            digests=sorted(digests.get(ids[meta["key"]], [])),
            complete=bool(meta["complete"]),
            compared=bool(meta["compared"]),
            covered_tasks=int(meta["tasks"] or 0),
            task_count=int(meta["task_count"] or 0),
            **chosen["sampled"][meta["key"]],
        )
        for meta in chosen["meta"]
    ]
    members = [
        (
            ids[key],
            trial,
            run[0] if run and runs else None,
            run[1] if run else None,
            index >= samples,
        )
        for index, (key, trial, run) in enumerate(
            zip(chosen["configs"], chosen["trials"], chosen["trial_runs"], strict=True)
        )
    ]
    return BoardInputs(configs, members)


def stored_params(
    board: UUID, keys: Collection[str], tasks: Collection[str] | None
) -> dict:
    """The binds of `STORED`: which board, configurations and (optionally) tasks."""
    return {
        "board": board,
        "config_keys": sorted(keys),
        "tasks": None if tasks is None else sorted(tasks),
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
    }


async def _tasks_of(session: AsyncSession, board: UUID, key: str) -> dict[UUID, str]:
    """The stored counted trials of one configuration, with their `org/name` task."""
    return {
        trial: task
        for trial, task in await session.execute(
            sa.select(
                AnalyzeBoardTrial.trial_id,
                AnalyzeBoardTrial.task_org + "/" + AnalyzeBoardTrial.task_name,
            ).where(
                AnalyzeBoardTrial.board_id == board,
                AnalyzeBoardTrial.config_key == key,
            )
        )
    }


_MEMBERS = """
INSERT INTO analyze_board_trials
  (board_id, config_key, trial_id, task_org, task_name, run_group_id, job_id, attempt)
SELECT :board, x.config_key, x.trial_id, o.task_org, o.task_name, x.run_group_id,
       x.job_id, x.attempt
  FROM unnest(CAST(:keys AS text[]), CAST(:trials AS uuid[]), CAST(:runs AS uuid[]),
              CAST(:jobs AS uuid[]), CAST(:attempts AS bool[]))
       AS x(config_key, trial_id, run_group_id, job_id, attempt)
  JOIN trial_outcomes o ON o.trial_id = x.trial_id
ON CONFLICT (board_id, config_key, trial_id) DO UPDATE SET
  task_org = excluded.task_org, task_name = excluded.task_name,
  run_group_id = excluded.run_group_id, job_id = excluded.job_id,
  attempt = excluded.attempt
-- An unchanged member takes no write: an update would rewrite the row anyway.
WHERE (analyze_board_trials.task_org, analyze_board_trials.task_name,
       analyze_board_trials.run_group_id, analyze_board_trials.job_id,
       analyze_board_trials.attempt)
  IS DISTINCT FROM (excluded.task_org, excluded.task_name, excluded.run_group_id,
                    excluded.job_id, excluded.attempt)
"""

#: The (task, key) of a configuration's stored cells, on the scope's tasks.
_HELD_CELLS = """
SELECT c.task, c.key FROM analyze_board_cells c
 WHERE c.board_id = :board AND c.config_key = :key
   AND (CAST(:tasks AS text[]) IS NULL OR c.task = ANY(CAST(:tasks AS text[])))
"""

#: Deletes a configuration's cells by (task, key), each found through the primary key.
#: Kept cells are left out in Python: joined in SQL, one plan took 4.5 s (2026-11-12).
_GONE_CELLS = """
DELETE FROM analyze_board_cells c
 USING unnest(CAST(:gone_tasks AS text[]), CAST(:gone_keys AS text[])) AS f(task, key)
 WHERE c.board_id = :board AND c.config_key = :key
   AND c.task = f.task AND c.key = f.key
"""


async def _store_members(
    session: AsyncSession,
    board: UUID,
    key: str,
    members: Sequence[tuple[str, str, str | None, str | None, bool]],
) -> set[str]:
    """Make this configuration's stored trials these; returns the tasks whose counted
    trials changed: those a trial left and those one joined."""
    before = await _tasks_of(session, board, key)
    wanted = [UUID(m[1]) for m in members]
    await session.execute(
        sa.delete(AnalyzeBoardTrial).where(
            AnalyzeBoardTrial.board_id == board,
            AnalyzeBoardTrial.config_key == key,
            AnalyzeBoardTrial.trial_id.not_in(wanted) if wanted else sa.true(),
        )
    )
    if members:
        await session.execute(
            sa.text(_MEMBERS),
            {
                "board": board,
                "keys": [m[0] for m in members],
                "trials": wanted,
                "runs": [UUID(m[2]) if m[2] else None for m in members],
                "jobs": [UUID(m[3]) if m[3] else None for m in members],
                "attempts": [m[4] for m in members],
            },
        )
    after = await _tasks_of(session, board, key)
    return {t for trial, t in before.items() if trial not in after} | {
        t for trial, t in after.items() if trial not in before
    }


async def write_cells(
    session: AsyncSession, board: UUID, key: str, tasks: Collection[str] | None
) -> int:
    """Recalculate one configuration's cells from its stored trials, on *tasks* or all:
    changed cells updated, gone ones deleted; returns the cells calculated."""
    rows = (
        await session.execute(sa.text(STORED), stored_params(board, [key], tasks))
    ).all()
    scope = {"board": board, "key": key}
    held = await session.execute(
        sa.text(_HELD_CELLS),
        {**scope, "tasks": None if tasks is None else sorted(tasks)},
    )
    gone = sorted({tuple(cell) for cell in held} - {(r.task, r.key) for r in rows})
    if gone:
        await session.execute(
            sa.text(_GONE_CELLS),
            {
                **scope,
                "gone_tasks": [task for task, _ in gone],
                "gone_keys": [cell_key for _, cell_key in gone],
            },
        )
    if rows:
        upsert = insert(AnalyzeBoardCell)
        values = ("n", "mean", "sd", "lo", "hi")
        await session.execute(
            upsert.on_conflict_do_update(
                index_elements=["board_id", "config_key", "task", "key"],
                set_={v: upsert.excluded[v] for v in values},
                # A cell whose figures did not move takes no write.
                where=sa.tuple_(
                    *(AnalyzeBoardCell.__table__.c[v] for v in values)
                ).is_distinct_from(sa.tuple_(*(upsert.excluded[v] for v in values))),
            ),
            [
                {
                    "board_id": board,
                    "config_key": key,
                    "task": r.task,
                    "key": r.key,
                    "n": r.n,
                    "mean": r.mean,
                    "sd": r.sd,
                    "lo": r.lo,
                    "hi": r.hi,
                }
                for r in rows
            ],
        )
    return len(rows)


async def prune_inputs(
    session: AsyncSession,
    board: UUID,
    named: Collection[str],
    *,
    whole: bool,
    follow: Follow | None = None,
) -> None:
    """Drop a board's stored configurations a build no longer names: all of them on a
    *whole* build, else those holding a followed digest (they lost every sample)."""
    gone = {
        row.config_key
        for row in await session.scalars(
            sa.select(AnalyzeBoardConfig).where(AnalyzeBoardConfig.board_id == board)
        )
        if row.config_key not in named
        and (whole or (follow is not None and follow.digests & set(row.digests)))
    }
    if gone:
        for model in (AnalyzeBoardCell, AnalyzeBoardTrial, AnalyzeBoardConfig):
            await session.execute(
                sa.delete(model).where(
                    model.board_id == board, model.config_key.in_(sorted(gone))
                )
            )


async def _store_config(
    session: AsyncSession, board: UUID, config: ConfigInputs
) -> None:
    """Store a configuration's row; one whose facts did not move takes no write."""
    facts = {
        "digests": config.digests,
        "complete": config.complete,
        "compared": config.compared,
        "covered_tasks": config.covered_tasks,
        "task_count": config.task_count,
        "sampled_tasks": config.sampled_tasks,
        "sampled_versions": config.sampled_versions,
        "sampled_runs": config.sampled_runs,
    }
    stored = await session.get(AnalyzeBoardConfig, (board, config.key))
    if stored is not None and all(getattr(stored, k) == v for k, v in facts.items()):
        return
    await session.merge(
        AnalyzeBoardConfig(
            board_id=board,
            config_key=config.key,
            computed_at=sa.func.now(),
            **facts,
        )
    )
    await session.flush()


async def store_inputs(
    session: AsyncSession,
    board: UUID,
    inputs: BoardInputs,
    *,
    whole: bool,
    tasks: Collection[str] | None = None,
    follow: Follow | None = None,
    prune: bool = True,
    only: Collection[str] | None = None,
) -> dict[str, set[str] | None]:
    """Replace the stored rows of the configurations *inputs* names, recalculate their
    cells. *whole* is a full build: the board's other configurations go and every cell
    is recalculated. Otherwise only the cells on *tasks* (of the configurations in
    *only*, when given) and on the tasks whose counted trials changed are. Returns each
    configuration's recalculated tasks, None for all of them."""
    held = set(
        await session.scalars(
            sa.select(AnalyzeBoardConfig.config_key).where(
                AnalyzeBoardConfig.board_id == board
            )
        )
    )
    if prune:
        await prune_inputs(
            session, board, {c.key for c in inputs.configs}, whole=whole, follow=follow
        )
    recalculated: dict[str, set[str] | None] = {}
    for config in inputs.configs:
        members = [m for m in inputs.members if m[0] == config.key]
        changed = await _store_members(session, board, config.key, members)
        await _store_config(session, board, config)
        named = only is None or config.key in only
        scope = (
            None
            if whole or config.key not in held or tasks is None
            else (set(tasks) if named else set()) | changed
        )
        recalculated[config.key] = scope
        # A configuration no change touched has no cell to recalculate.
        if scope is None or scope or only is None:
            await write_cells(session, board, config.key, scope)
    return recalculated
