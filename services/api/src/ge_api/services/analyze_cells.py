"""A stored board's configurations, counted trials and per-task cells.

The board's page builders choose which trials count; this module keeps that choice as
rows (`analyze_board_trials`, `analyze_board_configs`) and the figures of each
(configuration, task, measure) over them (`analyze_board_cells`), recalculating only
the configurations and tasks a change touched."""

from __future__ import annotations

import hashlib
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
from ge_api.services.metric_registry import GRADER_PREFIXES, STORED_METRICS
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.harbor.reward_errors import JUDGE_KINDS

logger = logging.getLogger(__name__)

#: Cells of a board's configurations over the trials it counts, before the grader rule.
STORED = q._filled(q.RAW, q.MEMBERS_FROM_ARRAYS) + q.STORED_CELLS


@dataclass
class ConfigInputs:
    """One configuration's row of a board, and the digests whose trials it admits."""

    key: str
    digests: list[str]
    complete: bool
    compared: bool
    covered_tasks: int
    task_count: int


def config_keys(ids: Sequence[str]) -> dict[str, str]:
    """Short keys that stay with their configuration across refreshes, so a rank change
    rewrites no cell part: the shortest unique prefix of each digest, eight or more."""
    return _shortest({i: i.rpartition(":")[2] for i in set(ids)})


def public_keys(ids: Sequence[str]) -> dict[str, str]:
    """`config_keys` over a sha256 of the same input, so a public key is no prefix of a
    group id or configuration digest; a prefix two ids share widens every key."""
    return _shortest(
        {i: hashlib.sha256(i.rpartition(":")[2].encode()).hexdigest() for i in set(ids)}
    )


def _shortest(digests: Mapping[str, str]) -> dict[str, str]:
    """Each id's key: `c` and the shortest prefix, eight or more, unique among them."""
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
    #: Each configuration's cells, calculated by `read_cells` before the write.
    cells: dict[str, list[Any]] = field(default_factory=dict)
    #: Each counted trial's task (org, name), read with the cells for the write.
    tasks: dict[UUID, tuple[str, str]] = field(default_factory=dict)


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


def stored_params(members: Sequence[tuple[str, str, Any, Any, bool]]) -> dict:
    """The binds of `STORED`: the counted trials, each with its configuration."""
    return {
        "configs": [m[0] for m in members],
        "trials": [m[1] for m in members],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
    }


async def read_cells(session: AsyncSession, inputs: BoardInputs) -> None:
    """Calculate every configuration's cells and name each counted trial's task, so the
    write that stores them reads nothing."""
    rows = (await session.execute(sa.text(STORED), stored_params(inputs.members))).all()
    inputs.cells = {config.key: [] for config in inputs.configs}
    for row in rows:
        inputs.cells[row.config].append(row)
    trials = sorted({UUID(m[1]) for m in inputs.members})
    named = await session.execute(sa.text(_TASKS), {"trials": trials})
    inputs.tasks = {row.trial_id: (row.task_org, row.task_name) for row in named}


_MEMBERS = """
INSERT INTO analyze_board_trials
  (board_id, config_key, trial_id, task_org, task_name, run_group_id, job_id, attempt)
SELECT :board, x.config_key, x.trial_id, x.task_org, x.task_name, x.run_group_id,
       x.job_id, x.attempt
  FROM unnest(CAST(:keys AS text[]), CAST(:trials AS uuid[]), CAST(:orgs AS text[]),
              CAST(:names AS text[]), CAST(:runs AS uuid[]), CAST(:jobs AS uuid[]),
              CAST(:attempts AS bool[]))
       AS x(config_key, trial_id, task_org, task_name, run_group_id, job_id, attempt)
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

#: The task of each counted trial, read before the write that stores it.
_TASKS = """
SELECT trial_id, task_org, task_name FROM trial_outcomes
 WHERE trial_id = ANY(CAST(:trials AS uuid[]))
"""

#: The (task, key) of a configuration's stored cells.
_HELD_CELLS = """
SELECT c.task, c.key FROM analyze_board_cells c
 WHERE c.board_id = :board AND c.config_key = :key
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
    tasks: Mapping[UUID, tuple[str, str]],
) -> None:
    """Make this configuration's stored trials these, skipping any with no outcome."""
    wanted = [UUID(m[1]) for m in members]
    await session.execute(
        sa.delete(AnalyzeBoardTrial).where(
            AnalyzeBoardTrial.board_id == board,
            AnalyzeBoardTrial.config_key == key,
            AnalyzeBoardTrial.trial_id.not_in(wanted) if wanted else sa.true(),
        )
    )
    counted = [m for m in members if UUID(m[1]) in tasks]
    if counted:
        await session.execute(
            sa.text(_MEMBERS),
            {
                "board": board,
                "keys": [m[0] for m in counted],
                "trials": [UUID(m[1]) for m in counted],
                "orgs": [tasks[UUID(m[1])][0] for m in counted],
                "names": [tasks[UUID(m[1])][1] for m in counted],
                "runs": [UUID(m[2]) if m[2] else None for m in counted],
                "jobs": [UUID(m[3]) if m[3] else None for m in counted],
                "attempts": [m[4] for m in counted],
            },
        )


async def write_cells(
    session: AsyncSession, board: UUID, key: str, rows: Sequence[Any]
) -> int:
    """Store one configuration's calculated cells: changed cells updated, gone ones
    deleted; returns the cells stored."""
    scope = {"board": board, "key": key}
    held = await session.execute(sa.text(_HELD_CELLS), scope)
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
) -> None:
    """Drop a board's stored configurations a whole build no longer names."""
    gone = {
        key
        for key in await session.scalars(
            sa.select(AnalyzeBoardConfig.config_key).where(
                AnalyzeBoardConfig.board_id == board
            )
        )
        if key not in named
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


async def store_inputs(session: AsyncSession, board: UUID, inputs: BoardInputs) -> None:
    """Store a whole build's *inputs* and every configuration's calculated cells."""
    await prune_inputs(session, board, {c.key for c in inputs.configs})
    for config in inputs.configs:
        members = [m for m in inputs.members if m[0] == config.key]
        await _store_members(session, board, config.key, members, inputs.tasks)
        await _store_config(session, board, config)
        await write_cells(session, board, config.key, inputs.cells[config.key])
