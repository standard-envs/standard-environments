"""Analyze board documents per saved leaderboard group, recalculated when anything the
group covers changes, and stored for the page to read (see the analyze-board note)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from math import fsum
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH, array, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeBoardConfig,
    AnalyzeBoardPart,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    LeaderboardGroup,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupTask,
    Task,
    TaskRunReturn,
    Trial,
    TrialGrade,
    TrialOutcome,
)
from ge_api.db.tables.analyze_stats import StoredBoard, StoredPage
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
)
from ge_api.services import analyze_queries as q
from ge_api.services.analyze_cells import (
    BoardInputs,
    board_inputs,
    config_keys,
    prune_inputs,
    store_inputs,
    stored_params,
)
from ge_api.services.analyze_judging import board_judging
from ge_api.services.analyze_new_trials import new_trials
from ge_api.services.analyze_parts import (
    BOARD_PART,
    DATA,
    DEFINITION,
    MARK,
    SCORED,
    built_boards,
    clear_mark,
    mark_boards,
    marks_of,
    read_documents,
    read_groups,
    run_name,
    scored_changes,
    store_light,
    store_parts,
)
from ge_api.services.analyze_rebuild import request_rebuilds, start_rebuilds
from ge_api.services.analyze_sectors import LABELS, board_sectors
from ge_api.services.analyze_statistics import (
    TrialValue,
    clean,
    compared_set,
    group_statistics,
    judge_agreement,
    mean_interval,
)
from ge_api.services.board_follow import FOLLOW, Follow
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.dataset_groups import readable_group, score_saved_group
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    community_scope,
    creator_scope,
    eligible_round_trials,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_groups import (
    benchmark_member_families,
    saved_groups,
    selected_families,
    visible_run_scope,
    without_removed_members,
)
from ge_api.services.leaderboard_groups import (
    read_groups as read_saved_groups,
)
from ge_api.services.leaderboard_model_refresh import (
    mark_model_group_settings,
    mark_setups,
    marked_model_group_owners,
    rebuild_model_group_settings,
)
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
)
from ge_api.services.metric_registry import (
    GRADER_PREFIXES,
    REWARD_PREFIX,
    STORED_METRICS,
    USAGE_KEYS,
    MetricRow,
    metric_row,
)
from ge_api.services.model_setup_tables import SETUP_KINDS, setup_kind
from ge_api.services.observability import authorize_trial_set, trial_set_readable
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import (
    group_entry,
    page_id_for,
    page_orders,
    viewer_reads_all,
    viewer_sees_every_task,
)
from ge_api.services.trace_tool_metrics import tool_class
from ge_api.services.visibility import (
    trial_visible_to,
    visible_to,
)
from ge_core.harbor.reward_errors import JUDGE_KINDS
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

logger = logging.getLogger(__name__)

#: Every row of a group: the statistics cover the whole group, not one page of it.
ALL_ROWS = 2**31 - 1
Family = tuple[str, str]


class AnalyzeStatsUnavailable(Exception):
    """No statistics are stored for this group yet."""


@dataclass(frozen=True, slots=True)
class BoardSource:
    """What differs between a custom group's board and a public dataset's: the scope
    its errored attempts are numbered in, and whether each round pool is a run."""

    scope: RoundScope
    #: A custom pool is one run, which the read checks; the community pool is shared.
    runs: bool


async def _holdings(
    session: AsyncSession, families: Iterable[Family], benchmark_id: UUID | None = None
) -> dict[UUID, set[Family]]:
    """Each benchmark whose task list or runs hold one of these families, mapped to the
    ones it holds, in benchmark id order; only *benchmark_id* when named."""
    keys = sorted(set(families))
    if not keys:
        return {}
    listed = (
        sa.select(CustomBenchmarkTask.benchmark_id, Task.org, Task.name)
        .join(Task, Task.task_id == CustomBenchmarkTask.task_id)
        .where(sa.tuple_(Task.org, Task.name).in_(keys))
    )
    run = (
        sa.select(RunGroup.custom_benchmark_id, Task.org, Task.name)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .where(
            sa.tuple_(Task.org, Task.name).in_(keys),
            RunGroup.custom_benchmark_id.is_not(None),
        )
    )
    if benchmark_id is not None:
        listed = listed.where(CustomBenchmarkTask.benchmark_id == benchmark_id)
        run = run.where(RunGroup.custom_benchmark_id == benchmark_id)
    held: dict[UUID, set[Family]] = {}
    for held_by, org, name in await session.execute(sa.union(listed, run)):
        held.setdefault(held_by, set()).add((org, name))
    return dict(sorted(held.items()))


async def _group_families(
    session: AsyncSession,
    stored: list[dict[str, Any]],
    group: LeaderboardComparisonGroup,
) -> set[Family] | None:
    """The families a saved group compares; None for a legacy group, which holds all."""
    if group.legacy:
        return None
    rows = (
        await session.execute(
            sa.select(Task).where(Task.task_id == sa.any_(uuid_array(group.task_ids)))
        )
    ).all()
    return set(selected_families(stored, group, list(rows)).values())


async def _compared_task_ids(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    stored: list[dict[str, Any]],
    group: LeaderboardComparisonGroup,
) -> list[UUID]:
    """A saved group's task ids without those whose family left the benchmark, which
    is what its leaderboard compares (`without_removed_members`)."""
    if group.legacy:
        return list(group.task_ids)
    rows = (
        await session.execute(
            sa.select(Task).where(Task.task_id == sa.any_(uuid_array(group.task_ids)))
        )
    ).all()
    members = await benchmark_member_families(session, benchmark)
    chosen = selected_families(stored, group, list(rows))
    return without_removed_members(group, chosen, members).task_ids


def _row_group(row: BenchmarkLeaderboardRow) -> UUID | None:
    """The model group a Model groups row stands for; None for a Standard row."""
    # Review finding (PR 1382, a model row could lose `model_group_id` and pass as
    # Standard) does not hold: `LeaderboardModelRow` requires the field, and the
    # builder also takes Standard rows, which have none, so this reads it where present.
    return getattr(row, "model_group_id", None)


def _row_id(row: BenchmarkLeaderboardRow) -> str:
    """A row's board identity: its model group, since two groups of one model share a
    configuration id, else its configuration."""
    group = _row_group(row)
    return row.configuration_id if group is None else f"group:{group.hex}"


def _admitted(
    sampled: set[tuple[UUID, int | None]], window: tuple[int, int] | None
) -> set[tuple[UUID, int | None]] | None:
    """The sampled (task, version) pairs a model group's window admits; None for a
    Standard row, whose errors count on every version of a task the page sampled."""
    if window is None:
        return None
    return {
        (task, version)
        for task, version in sampled
        if version is None or window[0] <= version <= window[1]
    }


#: What a row's samples cover: its (task, version) pairs, and its runs.
Coverage = tuple[Collection[tuple[UUID, int | None]], Collection[UUID]]


def _coverage(
    covers: Collection[tuple[UUID, int | None]], pools: Collection[UUID]
) -> dict[str, list[Any]]:
    """A row's coverage as its stored columns: pairs as parallel lists, in one order."""
    pairs = sorted(covers, key=lambda p: (str(p[0]), p[1] is not None, p[1] or 0))
    return {
        "sampled_tasks": [task for task, _ in pairs],
        "sampled_versions": [version for _, version in pairs],
        "sampled_runs": sorted(pools, key=str),
    }


def _selection(
    items: Sequence[BenchmarkLeaderboardRow],
    incomplete: Sequence[BenchmarkLeaderboardRow],
    windows: Mapping[UUID, tuple[int, int]] | None = None,
    carried: Sequence[Coverage] = (),
) -> dict[str, Any]:
    """The trials leaderboard rows count, under short keys: a complete row's included
    attempts and every attempt of an incomplete one; *carried* is `_unrebuilt`'s."""
    configs, trials, trial_runs, complete, meta = [], [], [], [], []
    row_ids: dict[str, str] = {}
    runs: set[UUID] = set()
    digests: dict[str, list[str]] = {}
    tasks: set[UUID] = set()
    # Every task version some row sampled; a row's errors count on the ones its
    # window admits, as a Standard row's count on every one the page sampled.
    sampled: set[tuple[UUID, int | None]] = set()
    compares: dict[str, UUID | None] = {}
    # Each row's own share of `sampled` and `runs`, stored for a later follow.
    own: dict[str, tuple[set[tuple[UUID, int | None]], set[UUID]]] = {}
    rows = [(row, True) for row in items] + [(row, False) for row in incomplete]
    keys = config_keys([_row_id(row) for row, _ in rows])
    for row, finished in rows:
        key, cfg = keys[_row_id(row)], row.configuration
        row_ids[key] = _row_id(row)
        # `compared_set` takes a model board's groups with attempts as its complete set,
        # and a Standard board's complete rows.
        # Review finding (PR 1383, a group with only failed attempts drops out of the
        # failure field): main's `_selection` also takes digests and runs from evidence,
        # so a row with none adds no failures on either board kind, as on Standard.
        # Review finding (PR 1383, an all-failed group empties the shared set) does not
        # hold: a failed attempt is no leaderboard sample, and each evidence item is a
        # scored one (`leaderboard_scoring.py`), so a compared group has rewards.
        compared = finished or (_row_group(row) is not None and bool(row.evidence))
        meta.append(
            {
                "key": key,
                "id": row.configuration_id,
                # A model row's saved name and its id, which a rename leaves unchanged.
                **(
                    {
                        "name": getattr(row, "model_group_name", None),
                        "group_id": str(_row_group(row)),
                    }
                    if _row_group(row)
                    else {}
                ),
                "model": cfg.model_name,
                "provider": cfg.model_provider,
                "harness": cfg.harness,
                "harness_version": cfg.harness_version,
                "effort": cfg.reasoning_effort,
                # What the board prints; `effort` stays the request it matches on.
                "effort_label": cfg.effective_reasoning_effort,
                # Review finding (PR 1383, a partly covered model group stored complete)
                # does not hold: a complete row has a completed round, which needs every
                # task (`leaderboard_scoring.py`); a mean so far is no completed round.
                "complete": finished,
                "compared": compared,
                "rank": row.rank,
                "tasks": row.covered_tasks,
                "task_count": row.task_count,
            }
        )
        if compared:
            complete.append(key)
        compares[key] = _row_group(row)
        covers, pools = own.setdefault(key, (set(), set()))
        for evidence in row.evidence:
            # Two model groups may admit one configuration: each counts its errors.
            owners = digests.setdefault(
                evidence.configuration_id or row.configuration_id, []
            )
            if key not in owners:
                owners.append(key)
            tasks.add(evidence.task_id)
            sampled.add((evidence.task_id, evidence.task_version))
            covers.add((evidence.task_id, evidence.task_version))
            # Review finding (PR 1174, values from runs a viewer cannot see) does not
            # hold: a skipped attempt adds no value, and every attempt that adds one is
            # in `runs`, which the read checks against the viewer's own run scope.
            if finished and not evidence.included:
                continue
            configs.append(key)
            trials.append(str(evidence.trial_id))
            trial_runs.append([str(evidence.group_id), str(evidence.job_id)])
            runs.add(evidence.group_id)
            pools.add(evidence.group_id)
    for pairs, ran in carried:
        tasks.update(task for task, _ in pairs)
        sampled.update(pairs)
        runs.update(ran)
    return {
        "configs": configs,
        "trials": trials,
        "trial_runs": trial_runs,
        "runs": sorted(runs),
        "complete": complete,
        "meta": meta,
        "row_ids": row_ids,
        "digests": digests,
        "tasks": tasks,
        "sampled": {key: _coverage(*found) for key, found in own.items()},
        "versions": {
            key: _admitted(sampled, (windows or {}).get(group) if group else None)
            for key, group in compares.items()
        },
    }


async def _failed_attempts(
    session: AsyncSession, source: BoardSource, chosen: dict[str, Any]
) -> list[tuple[str, str, list[str]]]:
    """The errored attempts the run scores count, as (key, trial, [round pool, job]), of
    the counted configurations in the runs and task versions their samples come from."""
    if not chosen["digests"] or not chosen["runs"]:
        return []
    failed = eligible_round_trials(
        source.scope, ungraded=True, include_run_metrics=False
    )
    # The versions the samples ran: the leaderboard already left out every other one.
    # Errors only: a failed job's scored sibling, which it also left out, is none.
    query = (
        sa.select(
            failed.c.config_digest,
            failed.c.task_id,
            Task.version,
            failed.c.trial_id,
            failed.c.round_pool,
            Trial.job_id,
        )
        .join(TrialOutcome, TrialOutcome.trial_id == failed.c.trial_id)
        .join(Trial, Trial.trial_id == failed.c.trial_id)
        # The version the attempt ran: a dataset names every version by the pinned task.
        .outerjoin(Task, Task.task_id == Trial.task_id)
        .where(
            failed.c.config_digest.in_(list(chosen["digests"])),
            failed.c.task_id == sa.any_(uuid_array(list(chosen["tasks"]))),
            TrialOutcome.outcome_class.in_(("failed", "void")),
        )
        .order_by(failed.c.trial_id)
    )
    if source.runs:
        query = query.where(
            failed.c.round_pool.in_([str(run) for run in chosen["runs"]])
        )
    rows = await session.execute(query)
    return [
        (key, str(trial), [pool, str(job)])
        for digest, task, version, trial, pool, job in rows
        for key in chosen["digests"][digest]
        if chosen["versions"][key] is None or (task, version) in chosen["versions"][key]
    ]


def _described(m: MetricRow) -> dict[str, Any]:
    """What the board stores about one metric: its label, unit, direction and method."""
    return {
        "key": m.key,
        "label": m.label,
        "unit": m.unit,
        "direction": m.direction,
        "group": m.group,
        "method": m.method,
        "config_aggregate": m.config_aggregate,
    }


#: The measures a round's usage is summed over, as the leaderboard reports them; input
#: counts cached input, output counts reasoning, and total tokens is input plus output.
TOTAL_TOKENS = "total_tokens"


def tool_names(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """Each configuration's tool names and MCP servers with mean calls per read trace,
    and a tool's class under its harness, the busier one's where two use a name."""
    by: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        entry = by.setdefault(
            (row.config, row.kind, row.name),
            {
                "config": row.config,
                "kind": row.kind,
                "name": row.name,
                "calls": 0.0,
                "trials": 0,
                "lead": -1.0,
            },
        )
        calls = float(row.calls)
        if row.kind == "tool" and calls > entry["lead"]:
            entry |= {"lead": calls, "class": tool_class(row.harness, row.name)}
        entry["calls"] += calls
        entry["trials"] += row.trials
        entry["traced"] = row.traced
    return [
        {k: v for k, v in e.items() if k != "lead"}
        | {"per_trial": e["calls"] / e["traced"]}
        for e in by.values()
    ]


def usage_totals(
    cells: Sequence[dict[str, Any]],
    ids: Sequence[str],
    retried: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Each run group's one-round usage (its counted runs' task means, summed, with the
    `RETRIED` spend per run beside it) and each pair's sums over the tasks both have."""
    spent = {
        (r["config"], r["task"], r["key"]): r["spent"] for r in retried if r["key"]
    }
    # A task had a retry whatever the retry spent: one recorded 0 reasoning tokens, and
    # 16 of 84 recorded no usage at all (production, 2026-11-02).
    had: dict[str, set[str]] = {}
    for r in retried:
        had.setdefault(r["config"], set()).add(r["task"])
    means: dict[tuple[str, str], dict[str, float]] = {}
    extra: dict[tuple[str, str], dict[str, float]] = {}
    for cell in cells:
        if cell["key"] in USAGE_KEYS:
            # Review finding (PR 1371, a run with no value lends its retries to another
            # run's mean) does not hold: on production's three largest boards, none of
            # 267 earlier attempts belongs to a run without its own value (2026-11-01).
            at, task = (cell["config"], cell["key"]), cell["task"]
            means.setdefault(at, {})[task] = cell["mean"]
            lost = spent.get((cell["config"], task, cell["key"]), 0.0)
            extra.setdefault(at, {})[task] = lost / cell["n"]
    for config in ids:
        given = means.get((config, "input_tokens"), {})
        made = means.get((config, "output_tokens"), {})
        if both := given.keys() & made.keys():
            means[(config, TOTAL_TOKENS)] = {t: given[t] + made[t] for t in both}
            # Review finding (PR 1418, a retry with input but no output tokens reads
            # as a full total) does not hold: no production trial records one of the
            # two without the other (read-only, 2026-11-02: 68 earlier attempts and
            # 5,942 trials, every one with both).
            ins, outs = (
                extra[(config, "input_tokens")],
                extra[(config, "output_tokens")],
            )
            extra[(config, TOTAL_TOKENS)] = {t: ins[t] + outs[t] for t in both}
    keys = (*USAGE_KEYS, TOTAL_TOKENS)
    rounds = []
    for config in ids:
        for key in keys:
            if tasks := means.get((config, key)):
                added = extra[(config, key)]
                rounds.append(
                    {
                        "config": config,
                        "key": key,
                        "total": fsum(tasks.values()),
                        "tasks": len(tasks),
                        "retried": fsum(added.values()),
                        "retried_tasks": len(tasks.keys() & had.get(config, set())),
                    }
                )
    shared = []
    # Review findings (PR 1371: blocks the event loop; bound the pairs) do not hold: on
    # the largest production boards (up to 22,880 cells, 14 run groups) this takes 1.5
    # to 3 ms (2026-11-01), and pairs grow as `PAIRS` rows do, with no cap without a
    # measured reason, so it runs inline and uncapped.
    for i, a in enumerate(ids):
        for b in ids[i + 1 :]:
            for key in keys:
                x, y = means.get((a, key), {}), means.get((b, key), {})
                if common := sorted(x.keys() & y.keys()):
                    shared.append(
                        {
                            "a": a,
                            "b": b,
                            "key": key,
                            "tasks": len(common),
                            "a_total": fsum(x[t] for t in common),
                            "b_total": fsum(y[t] for t in common),
                        }
                    )
    return {"rounds": rounds, "shared": shared}


def _compared(
    cells: Sequence[dict[str, Any]], complete: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The board's compared configurations and shared tasks, from its reward cells."""
    coverage: dict[str, set[str]] = {}
    for cell in cells:
        if cell["key"] == "reward":
            coverage.setdefault(cell["config"], set()).add(cell["task"])
    return compared_set(coverage, complete)


async def _unrebuilt(
    session: AsyncSession,
    board: UUID | None,
    rows: Sequence[BenchmarkLeaderboardRow],
) -> list[Coverage]:
    """What the stored rows a follow did not rebuild cover: every row of *board* but
    those with samples in this build and those holding a followed digest."""
    follow = FOLLOW.get()
    if follow is None or board is None:
        return []
    # Review finding (PR 1743, stored keys are short `c…` keys and never match) does
    # not hold: `board_inputs` stores `row_ids[key]`, the full `_row_id`, and
    # `test_board_cells` reads rows back as `group:<hex>`.
    rebuilt = {_row_id(row) for row in rows if row.evidence}
    stored = await session.scalars(
        sa.select(AnalyzeBoardConfig).where(AnalyzeBoardConfig.board_id == board)
    )
    return [
        (
            list(zip(c.sampled_tasks or [], c.sampled_versions or [], strict=True)),
            c.sampled_runs or [],
        )
        for c in stored
        if c.config_key not in rebuilt and not follow.held & set(c.digests)
    ]


#: The sections holding rows per run group, and the order both builds give them, so a
#: light and a full build agree whatever the database's collation.
_GROUP_ROWS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "configs": lambda r: (r["key"], r["config"]),
    "repeats": lambda r: (r["key"], r["config"]),
    "outcomes": lambda r: (
        r["config"],
        r["outcome_class"],
        r["fclass"],
        str(r["no_answer"]),
    ),
}
#: The measures `FRONTIER` reads; a light build scans only these of every run group.
_FRONTIER_KEYS = ["reward", "cost_usd", "wall_seconds"]


def _unmeasured(config: str, complete: bool) -> dict[str, Any]:
    """The `FRONTIER` row of a run group with no reward, cost or time cell."""
    return {
        "config": config,
        "reward": None,
        "cost": None,
        "wall": None,
        "complete": complete,
        "cost_per_tenth": None,
        "cost_frontier": False,
        "time_frontier": False,
    }


def _with_intervals(rows: list[dict[str, Any]], medians: Collection[str]) -> None:
    """Give each configuration row its mean's t interval; a median-aggregated metric's
    value is no mean, so it has none."""
    for row in rows:
        median = row["key"] in medians
        interval = (
            (None, None) if median else mean_interval(row["mean"], row["sd"], row["n"])
        )
        row["ci_low"], row["ci_high"] = interval


def _metrics(configs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The board's measures: the stored ones, then the graders' own reward and criteria
    dimensions its configuration rows carry, described by their registry rows."""
    # `judge:*` keys get no row on purpose (PR 1174 review): each case names its own
    # criteria, so a row apiece would offer every per-case criterion as a measure, and
    # the page already reads a `judge:` key as a higher-is-better fraction by prefix.
    named = {m.key for m in STORED_METRICS}
    return [_described(m) for m in STORED_METRICS] + [
        _described(row)
        for key in sorted({r["key"] for r in configs} - named)
        if (row := metric_row(key)) is not None
    ]


def _task_rows(
    rows: Iterable[Any], dimensions: Mapping[str, Sequence[str]]
) -> list[dict[str, Any]]:
    """`TASKS` rows as the document's task entries, each case's with its dimensions."""
    return [
        {
            "task": task,
            "org": org,
            "name": name,
            "case": case,
            # Only a case's tasks are paired, so only theirs name their graders. Review
            # finding (PR 1251, a hidden task's dimensions leak) does not hold: the
            # trial-set read gives this viewer every covered trial's reward dimensions
            # under the same `authorize_trial_set` check, masking only the task's name.
            "dimensions": sorted(dimensions.get(task, ())) if case else [],
        }
        for task, org, name, case in rows
    ]


async def _rows(
    session: AsyncSession, sql: str, binds: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """A query's rows as dicts."""
    return [dict(row._mapping) for row in await session.execute(sa.text(sql), binds)]


async def _light_document(
    session: AsyncSession,
    board: UUID,
    chosen: dict[str, Any],
    inputs: BoardInputs,
    params: dict[str, Any],
    head: dict[str, Any],
    changes: Sequence[tuple[str, str, Sequence[str]]],
) -> dict[str, Any] | None:
    """The board's stored document with only what *changes* touched recalculated, from
    stored cells; None when it must be built whole (not built yet, or its run groups or
    compared set moved). Stores the inputs and names the parts it recalculated."""
    stored = dict(
        (
            await session.execute(
                sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.content).where(
                    AnalyzeBoardPart.board_id == board,
                    AnalyzeBoardPart.part.in_([BOARD_PART, run_name("tasks")]),
                )
            )
        )
        .tuples()
        .all()
    )
    rest, tasks = stored.get(BOARD_PART), stored.get(run_name("tasks"))
    ids = [meta["key"] for meta in chosen["meta"]]
    row_ids: dict[str, str] = chosen["row_ids"]
    held = set(
        await session.scalars(
            sa.select(AnalyzeBoardConfig.config_key).where(
                AnalyzeBoardConfig.board_id == board
            )
        )
    )
    # Short keys are cut from the whole set of run groups: a set that moved renames.
    if (
        rest is None
        or tasks is None
        or held != set(row_ids.values())
        or {c["key"] for c in rest["configurations"]} != set(ids)
    ):
        return None
    digests = {digest for _, _, found in changes for digest in found}
    recalculated = await store_inputs(
        session,
        board,
        inputs,
        whole=False,
        tasks={f"{org}/{name}" for org, name, _ in changes},
        prune=False,
        only={c.key for c in inputs.configs if digests & set(c.digests)},
    )
    short = {row_id: key for key, row_id in row_ids.items()}
    touched = {short[row]: found for row, found in recalculated.items() if found}
    everyone = {"board": board, "row_ids": [row_ids[k] for k in ids], "names": ids}
    held_keys = dict(
        (
            await session.execute(
                sa.text(q.BOARD_KEYS), everyone | {"graders": params["graders"]}
            )
        )
        .tuples()
        .all()
    )
    dropped = {key for key, gone in held_keys.items() if gone} | set(
        await session.scalars(
            sa.text(q.MIXED_KEYS),
            everyone
            | {"primary": params["primary"], "judge_kinds": params["judge_kinds"]},
        )
    )
    # The measure rule is the board's: a measure it gains or loses moves every group.
    if set(held_keys) - dropped != {row["key"] for row in rest["configs"]}:
        return None
    scope = everyone | {"tasks": None, "keys": None, "dropped": sorted(dropped)}
    compared, shared = _compared(
        await _rows(
            session,
            q.SCOPED_CELLS + "SELECT config, task, key FROM cells",
            scope | {"keys": ["reward"]},
        ),
        chosen["complete"],
    )
    if rest.get("compared") != {"configs": compared, "tasks": len(shared)}:
        return None
    document = {**rest, **head}
    binds = {
        "medians": params["medians"],
        "lower": params["lower"],
        "finished": params["finished"],
        "compared": compared,
        "shared": shared,
    }
    runs: dict[str, list[Any] | None] = {}
    rows = [row_ids[key] for key in touched]
    mine = scope | {"row_ids": rows, "names": list(touched)}
    fresh = {
        "configs": await _rows(session, q.over_cells(q.CONFIGS), mine | binds),
        "repeats": await _rows(session, q.over_cells(q.REPEATS), mine | binds),
        "outcomes": [
            row | {"config": short[row["config"]]}
            for row in await _rows(
                session,
                q.STORED_OUTCOMES,
                stored_params(board, rows, None),
            )
        ],
    }
    _with_intervals(fresh["configs"], params["medians"])
    for name, order in _GROUP_ROWS.items():
        kept = [row for row in rest[name] if row["config"] not in touched]
        document[name] = sorted(kept + fresh[name], key=order)
    document["metrics"] = _metrics(document["configs"])
    # A run group's own trials, for what its cells do not hold: tools and retries.
    own = [
        (key, trial)
        for key, trial in zip(chosen["configs"], chosen["trials"], strict=True)
        if key in touched
    ]
    theirs = {"configs": [key for key, _ in own], "trials": [t for _, t in own]}
    used = tool_names(await session.execute(sa.text(q.TOOL_NAMES), params | theirs))
    for key, found in touched.items():
        runs[run_name("tool_names", key)] = [r for r in used if r["config"] == key]
        cells = await _rows(
            session,
            q.over_cells(q.CELLS),
            mine | {"row_ids": [row_ids[key]], "names": [key], "tasks": sorted(found)},
        )
        for task in found:
            name = run_name("cells", key, task)
            runs[name] = [cell for cell in cells if cell["task"] == task]
    moved = sorted(set().union(*touched.values())) if touched else []
    if moved and set(touched) & set(compared):
        field = await _rows(
            session, q.over_cells(q.TASK_FIELD), scope | binds | {"tasks": moved}
        )
        for task in moved:
            runs[run_name("task_field", task)] = [r for r in field if r["task"] == task]
    frontier = await _rows(
        session, q.over_cells(q.FRONTIER), scope | binds | {"keys": _FRONTIER_KEYS}
    )
    drawn = {row["config"] for row in frontier}
    # `FRONTIER` gives a row to every group with a cell, whichever measure it is of.
    document["frontier"] = frontier + [
        _unmeasured(key, key in params["finished"])
        for key in sorted({row["config"] for row in document["configs"]} - drawn)
    ]
    usage = usage_totals(
        await _rows(
            session,
            q.SCOPED_CELLS + "SELECT config, task, key, mean, n FROM cells",
            scope | {"keys": list(USAGE_KEYS)},
        ),
        ids,
        await _rows(session, q.RETRIED, params | theirs | {"usage": list(USAGE_KEYS)}),
    )
    before = {(r["config"], r["key"]): r for r in rest["usage"]["rounds"]}
    document["usage"] = {
        "rounds": [
            row
            if row["config"] in touched
            else before.get((row["config"], row["key"]), row)
            for row in usage["rounds"]
        ],
        "shared": usage["shared"],
    }
    document["tasks"] = await _light_tasks(
        session, everyone, tasks, moved, chosen["trials"], params["reward"]
    )
    inputs.light = {name: clean(found) for name, found in runs.items()}
    return clean(document)


async def _light_tasks(
    session: AsyncSession,
    everyone: dict[str, Any],
    stored: Sequence[dict[str, Any]],
    moved: Sequence[str],
    trials: Sequence[str],
    reward: str,
) -> list[dict[str, Any]]:
    """The board's task entries with those of the *moved* tasks read again; all of them
    when one is new, since the database orders the list."""
    known = {entry["task"] for entry in stored}
    whole = not set(moved) <= known
    scoped = everyone | {"tasks": None if whole else list(moved)}
    dimensions = dict(
        (
            await session.execute(
                sa.text(q.STORED_DIMENSIONS), scoped | {"reward": reward}
            )
        )
        .tuples()
        .all()
    )
    listed = (
        list(trials)
        if whole
        else list(await session.scalars(sa.text(q.STORED_TASK_TRIALS), scoped))
    )
    fresh = _task_rows(
        await session.execute(sa.text(q.TASKS), {"trials": listed}), dimensions
    )
    if whole:
        return fresh
    again = {entry["task"]: entry for entry in fresh}
    return [
        again.get(entry["task"], entry)
        for entry in stored
        if entry["task"] not in moved or entry["task"] in again
    ]


async def _document(
    session: AsyncSession,
    source: BoardSource,
    items: Sequence[BenchmarkLeaderboardRow],
    incomplete: Sequence[BenchmarkLeaderboardRow],
    group: dict[str, Any],
    windows: Mapping[UUID, tuple[int, int]] | None = None,
    board: UUID | None = None,
) -> tuple[list[UUID], list[UUID], dict[str, Any], BoardInputs]:
    """One board's counted trials and runs, its document and the stored inputs that
    choice makes; a follow returns inputs only, reading unrebuilt rows from *board*."""
    carried = await _unrebuilt(session, board, (*items, *incomplete))
    chosen = _selection(items, incomplete, windows, carried)
    samples = len(chosen["trials"])
    # The leaderboard samples only graded attempts; the outcome tables count failures.
    for key, trial, pool in await _failed_attempts(session, source, chosen):
        chosen["configs"].append(key)
        chosen["trials"].append(trial)
        chosen["trial_runs"].append(pool)
    trials = chosen["trials"]
    inputs = board_inputs(chosen, samples, source.runs)
    if FOLLOW.get() is not None:
        return [UUID(t) for t in trials], chosen["runs"], {"group": group}, inputs
    counted = list(zip(chosen["configs"], trials, chosen["trial_runs"], strict=True))
    # What Export writes for a run group: its trials, and on custom each one's run, job.
    for meta in chosen["meta"]:
        mine = [(trial, run) for key, trial, run in counted if key == meta["key"]]
        meta["trial_ids"] = [trial for trial, _ in mine]
        if source.runs:
            meta["trial_runs"] = dict(mine)
    params = {
        "configs": chosen["configs"],
        "trials": trials,
        "medians": [m.key for m in STORED_METRICS if m.config_aggregate == "median"],
        "lower": [m.key for m in STORED_METRICS if m.direction == "lower"],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
        "reward": REWARD_PREFIX,
        # The frontier ranks only these: complete rows, model groups with a full round.
        "finished": [m["key"] for m in chosen["meta"] if m["complete"]],
    }
    document: dict[str, Any] = {
        "group": group,
        "configurations": chosen["meta"],
        "metrics": [_described(m) for m in STORED_METRICS],
    }
    runs = chosen["runs"] if source.runs else []
    changes = (SCORED.get() or {}).get(board) if board is not None else None
    if board is not None and changes is not None:
        light = await _light_document(
            session, board, chosen, inputs, params, document, changes
        )
        if light is not None:
            return [UUID(t) for t in trials], runs, light, inputs
    for name, sql in q.DESCRIPTIVE:
        result = await session.execute(sa.text(sql), params)
        document[name] = [dict(row._mapping) for row in result]
        # The field queries after `cells` read the set its reward cells give.
        if name == "cells":
            compared, shared = _compared(document["cells"], chosen["complete"])
            params |= {"compared": compared, "shared": shared}
            document["compared"] = {"configs": compared, "tasks": len(shared)}
    _with_intervals(document["configs"], params["medians"])
    for name, order in _GROUP_ROWS.items():
        document[name].sort(key=order)
    document["metrics"] = _metrics(document["configs"])
    values = [
        TrialValue(row.config, row.task, row.key, row.value, row.trial)
        for row in await session.execute(sa.text(q.TRIALS), params)
    ]
    dimensions: dict[str, list[str]] = {
        task: found
        for task, found in await session.execute(sa.text(q.DIMENSIONS), params)
    }
    document["tasks"] = _task_rows(
        await session.execute(sa.text(q.TASKS), {"trials": trials}), dimensions
    )
    ids = [c["key"] for c in chosen["meta"]]
    retried = await session.execute(
        sa.text(q.RETRIED), params | {"usage": list(USAGE_KEYS)}
    )
    document["tool_names"] = tool_names(
        await session.execute(sa.text(q.TOOL_NAMES), params)
    )
    document["usage"] = usage_totals(
        document["cells"], ids, [dict(row._mapping) for row in retried]
    )
    # Review finding (PR 1174, repeat pairs grow as R squared) stands without a cap:
    # none without a measured reason, and the largest stored cell holds 5 attempts.
    # Up to a second of numpy work per group: off the event loop, so requests move.
    judged = set(await session.scalars(sa.text(q.JUDGED), params))
    stats = await asyncio.to_thread(
        group_statistics, values, ids, params["compared"], judged
    )
    labels = await session.execute(
        sa.text(LABELS),
        {"trials": trials, "taxonomy_version": TAXONOMY_REGISTRY.version},
    )
    document["sectors"] = await asyncio.to_thread(
        board_sectors,
        list(labels),
        document["cells"],
        [t["task"] for t in document["tasks"]],
        ids,
        params["compared"],
        params["shared"],
    )
    document["stats"] = stats
    return [UUID(t) for t in trials], runs, clean(document), inputs


def undeferred_page(table: Any) -> list[Any]:
    """Load options for a stored page row's deferred page columns."""
    return [undefer(table.page), undefer(table.page_orders)]


#: The benchmark columns that define the legacy group: the settings it compares.
_DEFINITION = (
    "leaderboard_task_ids",
    "leaderboard_source_group_id",
    "leaderboard_ignore_task_versions",
)


async def _store_board(
    session: AsyncSession,
    row: StoredBoard,
    trials: list[UUID],
    runs: list[UUID],
    document: dict[str, Any],
    inputs: BoardInputs | None = None,
) -> None:
    """Store a board row's ids and document as parts, moving `computed_at` only when
    something did; a follow stores nothing, and hands its run the board's inputs."""
    if (follow := FOLLOW.get()) is not None:
        if inputs is not None and row.board_id is not None:
            follow.found.append((type(row), row.board_id, row.computed_at, inputs))
        return
    row.trial_ids, row.run_group_ids = trials, runs
    session.add(row)
    moved = session.is_modified(row)
    if moved:
        row.computed_at = datetime.now(UTC)
    await session.flush()
    if inputs is not None and inputs.light is not None:
        # A light build stored its inputs itself, before it read the cells back.
        rewritten = await store_light(session, row.board_id, document, inputs.light)
    else:
        rewritten = await store_parts(session, row.board_id, document)
        if inputs is not None:
            await store_inputs(session, row.board_id, inputs, whole=True)
    if rewritten and not moved:
        row.computed_at = datetime.now(UTC)
        await session.flush()


def _carried(
    trials: Iterable[UUID], rows: Iterable[BenchmarkLeaderboardRow]
) -> tuple[list[UUID], list[UUID]]:
    """The trials and runs a stored page covers: *trials* plus every sample its *rows*
    carry, counted or not."""
    evidence = [sample for row in rows for sample in row.evidence]
    covered = {*trials, *(sample.trial_id for sample in evidence)}
    return sorted(covered), sorted({sample.group_id for sample in evidence})


async def _keep_page(
    session: AsyncSession,
    row: StoredPage,
    page: BenchmarkLeaderboardPage,
    key: tuple[UUID, UUID, str],
    covered: list[UUID],
    runs: Sequence[UUID],
    named: Sequence[UUID],
    tasks: list[UUID],
) -> None:
    """Keep *page* on *row* with what a viewer must see to read it and its score flags;
    *key* is its owner, group and partition, which with its coverage derive its id."""
    row.page = json.loads(page.model_dump_json())
    row.page_trial_ids = covered
    row.named_run_group_ids = list(named)
    row.task_ids = tasks
    row.page_id = page_id_for(*key, covered, runs, named, tasks)
    row.page_orders = page_orders(page.items)
    updating, row.scores_stale = await scores_state(session, tasks)
    # A mark that outlives this rebuild (set while it ran) keeps the page updating.
    marked = row.board_id and await marks_of(session, [row.board_id])
    row.scores_updating = updating or bool(marked)


async def _refresh_group(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    owner: Principal,
    group: LeaderboardComparisonGroup,
) -> None:
    """Replace a group's stored partitions with fresh documents, as its owner sees it;
    an unavailable group keeps no rows."""
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"analyze:{benchmark.benchmark_id}/{group.group_id}")
            )
        )
    )
    # The deferred columns come along so a page that did not change is seen as equal.
    kept = {
        row.partition_id: row
        for row in await session.scalars(
            sa.select(AnalyzeGroupStats)
            .options(
                *undeferred_page(AnalyzeGroupStats),
                undefer(AnalyzeGroupStats.group_summary),
            )
            .where(
                AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
                AnalyzeGroupStats.group_id == group.group_id,
            )
        )
    }
    unbuilt = {row.board_id for row in kept.values()} - await built_boards(
        session, [row.board_id for row in kept.values()]
    )
    # A save holding this lock may have changed the groups or the legacy group's
    # settings since `benchmark` was read, so both are read again here.
    stored = (
        await session.execute(
            sa.select(*(getattr(CustomBenchmark, c) for c in _DEFINITION)).where(
                CustomBenchmark.benchmark_id == benchmark.benchmark_id
            )
        )
    ).one()
    stale = [
        c
        for c, value in zip(_DEFINITION, stored, strict=True)
        if value != getattr(benchmark, c)
    ]
    if stale:
        await session.refresh(benchmark, stale)
    listed = await benchmark_owner(benchmark).definitions(session)
    saved = next(
        (g for g in saved_groups(listed) if g.group_id == group.group_id), None
    )
    pages: list[BenchmarkLeaderboardPage] = []
    if saved is not None:
        group = saved

        async def page(partition_id: str | None) -> BenchmarkLeaderboardPage:
            """The whole group's leaderboard for one partition, as the page shows it."""
            return await benchmark_leaderboard(
                session,
                benchmark,
                owner,
                revision=None,
                group_id=group.group_id,
                partition_id=partition_id,
                limit=ALL_ROWS,
                offset=0,
            )

        try:
            first = await page(None)
            pages = [first] + [
                await page(p.partition_id)
                for p in first.partitions
                if p.partition_id != first.partition_id
            ]
        except BenchmarkRevisionNotFound:
            pages = []
    compared = await _compared_task_ids(session, benchmark, listed, group)
    if pages:
        summary = await read_saved_groups(session, benchmark, owner, summary_only=True)
        position = [g.group_id for g in saved_groups(listed)].index(group.group_id)
        named = await _named_runs(session, benchmark, owner, group, pages)
    source = BoardSource(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, owner),
        runs=True,
    )
    for current in pages:
        partition = current.partition_id or ""
        trials, runs, document, inputs = await _document(
            session,
            source,
            current.items,
            current.incomplete,
            {
                "id": str(group.group_id),
                "name": group.name,
                "partition_id": partition,
                "revision": current.revision,
            },
            board=kept[partition].board_id if partition in kept else None,
        )
        # The leaderboard's own first partition, which a read naming none returns.
        document["group"]["default"] = current is pages[0]
        covered, _ = _carried(trials, (*current.items, *current.incomplete))
        tasks = {*compared, *await _trial_tasks(session, covered)}
        if group.legacy:
            tasks |= set(await _listed_task_ids(session, benchmark))
        run_ids = _page_runs(benchmark, group, runs)
        stored_row = kept.pop(partition, None)
        blank = kept.get("")
        # A placeholder keeps its `board_id` for the group's first partition, so a page
        # already subscribed to it receives the board.
        if stored_row is None and blank is not None and blank.board_id in unbuilt:
            stored_row = kept.pop("")
            stored_row.partition_id = partition
        stored_row = stored_row or AnalyzeGroupStats(
            benchmark_id=benchmark.benchmark_id,
            group_id=group.group_id,
            partition_id=partition,
        )
        stored_row.revision = current.revision
        await _keep_page(
            session,
            stored_row,
            current,
            (benchmark.benchmark_id, group.group_id, partition),
            covered,
            run_ids,
            named,
            sorted(tasks),
        )
        stored_row.named_run_group_ids = sorted({*named, *run_ids})
        stored_row.group_position = position
        stored_row.is_default = current is pages[0]
        stored_row.group_summary = group_entry(summary, group.group_id)
        await _store_board(session, stored_row, trials, run_ids, document, inputs)
    # A partition the group no longer has, or every one of an unavailable group; the
    # rows' delete trigger removes their parts.
    for stored_row in kept.values():
        await session.delete(stored_row)
    await session.flush()


async def _trial_tasks(session: AsyncSession, trials: Sequence[UUID]) -> set[UUID]:
    """The tasks these trials ran."""
    return set(
        await session.scalars(
            sa.select(Trial.task_id).where(
                Trial.trial_id == sa.any_(uuid_array(list(trials)))
            )
        )
    )


async def _listed_task_ids(
    session: AsyncSession, benchmark: CustomBenchmark
) -> list[UUID]:
    """The task versions of the benchmark list, which its legacy group uses."""
    return list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
            )
        )
    )


async def _named_runs(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    owner: Principal,
    group: LeaderboardComparisonGroup,
    pages: Sequence[BenchmarkLeaderboardPage],
) -> list[UUID]:
    """The owner's runs the group's pages name (counted, unresolved or selected); an
    all-runs group names every run the owner sees, as its exclusions count them all."""
    if group.run_group_ids is None:
        return sorted(
            await session.scalars(
                sa.select(RunGroup.group_id).where(*visible_run_scope(benchmark, owner))
            )
        )
    named = {
        *group.run_group_ids,
        *(r for page in pages for r in page.unresolved_group_ids),
        *(r for page in pages for p in page.partitions for r in p.run_group_ids),
    }
    return sorted(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                *visible_run_scope(benchmark, owner),
                RunGroup.group_id == sa.any_(uuid_array(sorted(named))),
            )
        )
    )


def _page_runs(
    benchmark: CustomBenchmark, group: LeaderboardComparisonGroup, runs: list[UUID]
) -> list[UUID]:
    """The runs the stored page covers: the counted ones, and a legacy group's source
    run, whose visibility the page's availability flag reads."""
    source = benchmark.leaderboard_source_group_id
    return sorted({*runs, *([source] if group.legacy and source else [])})


def _judge_values(
    documents: Sequence[dict[str, Any]],
) -> tuple[list[TrialValue], set[int]]:
    """Each case's rewards by grader and row (run group) id, each from the board
    counting most trials for it, and the indexes of the documents they used."""
    # A task is keyed with its case: groups may select versions naming different cases.
    best: dict[tuple[str, str, str], tuple[int, float, int]] = {}
    recorded: list[dict[tuple[str, str], set[str]]] = []
    for index, document in enumerate(documents):
        # Review finding (PR 1174, rows split by provider stop pairing) stands as built:
        # a row is a run group, so the pairing keys on the board's own row id. Two rows
        # the board shows apart are two run groups, and agents a saved group pools into
        # one row pair as that one row.
        row = {c["key"]: c["id"] for c in document["configurations"]}
        cases = {t["task"]: t["case"] for t in document["tasks"] if t["case"]}
        # The task list keeps the dimensions the measure rule drops from the cells; a
        # board stored before it did names none until the start-up pass rebuilds it.
        recorded.append(
            {
                (t["task"], t["case"]): set(t.get("dimensions", ()))
                for t in document["tasks"]
                if t["case"]
            }
        )
        for cell in document["cells"]:
            task = cell["task"]
            if task in cases and cell["key"] == "reward" and cell["mean"] is not None:
                slot = (row[cell["config"]], task, cases[task])
                if slot not in best or cell["n"] > best[slot][0]:
                    best[slot] = (cell["n"], cell["mean"], index)
    # A grader is the reward dimensions recorded on the board its value came from,
    # named by those the case's other graders do not; equal sets are one grader.
    grader = {
        slot: frozenset(recorded[index][slot[1:]])
        for slot, (_n, _mean, index) in best.items()
    }
    by_case: dict[str, set[frozenset[str]]] = defaultdict(set)
    for (_config, _task, case), dimensions_set in grader.items():
        by_case[case].add(dimensions_set)
    names: dict[tuple[str, frozenset[str]], str] = {}
    for case, graders in by_case.items():
        if len(graders) < 2:
            continue
        shared = frozenset.intersection(*graders)
        for one in graders:
            if name := ", ".join(sorted(one - shared) or sorted(one)):
                names[(case, one)] = name
    values: list[tuple[TrialValue, int]] = []
    for slot, (_n, mean, index) in best.items():
        config, _task, case = slot
        if (label := names.get((case, grader[slot]))) is not None:
            values.append((TrialValue(config, case, label, mean, ""), index))
    graders_of: dict[tuple[str, str], set[str]] = defaultdict(set)
    for value, _ in values:
        graders_of[(value.config, value.task)].add(value.key)
    # An unpaired value adds nothing, and its board is outside the row's provenance.
    kept = [(v, i) for v, i in values if len(graders_of[(v.config, v.task)]) > 1]
    return [v for v, _ in kept], {i for _, i in kept}


async def _renumber_groups(session: AsyncSession, benchmark: CustomBenchmark) -> None:
    """Drop the boards of groups no longer saved and number the rest in saved order."""
    # One row per benchmark: two groups' commits take turns, after any group lock.
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"analyze-judge:{benchmark.benchmark_id}")
            )
        )
    )
    # Read after the lock, not from `benchmark`: a refresh that loaded it before a save
    # removed a group must not keep that group's board or pair its trials.
    stored = await benchmark_owner(benchmark).definitions(session)
    order = [g.group_id for g in saved_groups(stored)]
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id.not_in(order),
        )
    )
    position = sa.case(
        {group_id: index for index, group_id in enumerate(order)},
        value=AnalyzeGroupStats.group_id,
    )
    # One statement, so a save that only reorders or removes still numbers every row;
    # a row already in place takes no write.
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id.in_(order),
            AnalyzeGroupStats.group_position.is_distinct_from(position),
        )
        .values(group_position=position)
    )


async def _refresh_judge(session: AsyncSession, benchmark: CustomBenchmark) -> None:
    """Drop the boards of groups no longer saved and number the rest in saved order,
    then re-pair them: every two graders of a case."""
    await _renumber_groups(session, benchmark)
    # In group and partition order: two boards tying on a cell's trials resolve alike.
    rows = await _judged_boards(
        session,
        sa.select(
            AnalyzeGroupStats.board_id,
            AnalyzeGroupStats.trial_ids,
            AnalyzeGroupStats.run_group_ids,
        )
        .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
        .order_by(AnalyzeGroupStats.group_id, AnalyzeGroupStats.partition_id),
    )
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    await _store_judge(
        session,
        judge or AnalyzeJudgeStats(benchmark_id=benchmark.benchmark_id),
        judge is not None,
        rows,
    )


#: The parts the judge pairing reads from each board: its task list and cells, of which
#: it keeps the reward rows (cells split by run group and task, not by measure).
_JUDGED_PARTS = (("tasks",), ("cells",))


async def _judged_boards(
    session: AsyncSession, query: sa.Select[Any]
) -> list[tuple[dict[str, Any], list[UUID], list[UUID]]]:
    """Each (board id, trials, runs) row as the (document, trials, runs) the pairing
    reads, its document holding only the parts the pairing needs."""
    listed = list(await session.execute(query))
    documents = await read_documents(
        session, [board for board, *_ in listed], _JUDGED_PARTS
    )
    return [(documents.get(board, {}), trials, runs) for board, trials, runs in listed]


async def _store_judge(
    session: AsyncSession,
    judge: AnalyzeJudgeStats | AnalyzeDatasetJudgeStats,
    stored: bool,
    rows: Sequence[tuple[dict[str, Any], list[UUID], list[UUID]]],
) -> None:
    """Pair *rows* into *judge*, keeping its `board_id`; a stored judge with nothing
    left to pair is removed."""
    paired = await _judge_pairing(rows)
    if paired is None:
        if stored:
            await session.delete(judge)
        await session.flush()
        return
    await _store_board(session, judge, *paired)


async def _judge_pairing(
    rows: Sequence[Any],
) -> tuple[list[UUID], list[UUID], dict[str, Any]] | None:
    """Grader agreement over stored boards (document, trials, runs), with the trials
    and runs of the boards it reads; None when no case has two graders."""
    values, used = _judge_values([document for document, *_ in rows])
    if not values:
        return None
    # Only boards the pairing reads, so one it never reads refuses none of its readers.
    drawn = [rows[index] for index in sorted(used)]
    return (
        sorted({t for _, trials, _ in drawn for t in trials}),
        sorted({r for *_, runs in drawn for r in runs}),
        await asyncio.to_thread(judge_agreement, values),
    )


async def _dataset_groups(
    session: AsyncSession, dataset_id: UUID
) -> list[LeaderboardGroup]:
    """Every group saved on a public dataset, public and custom, in group id order."""
    return list(
        await session.scalars(
            sa.select(LeaderboardGroup)
            .where(LeaderboardGroup.dataset_id == dataset_id)
            .order_by(LeaderboardGroup.group_id)
        )
    )


def _compared_families(group: LeaderboardGroup) -> set[Family]:
    """The families a dataset group compares, as its save recorded them."""
    return {
        (org, name)
        for org, name in (group.definition.get("task_families") or {}).values()
    }


def _compared_dataset_tasks(group: LeaderboardGroup) -> set[UUID]:
    """The tasks a dataset group compares, as its save recorded them."""
    return {UUID(task) for task in group.definition.get("task_families") or {}}


async def _refresh_dataset_group(
    session: AsyncSession, dataset_id: UUID, group: LeaderboardGroup, revision: str
) -> None:
    """Replace one dataset group's board: a public group as no one sees it, over the
    community pool, and a custom one as its creator does, with the creator's runs."""
    # The deferred columns come along so a page that did not change is seen as equal.
    kept = await session.scalar(
        sa.select(AnalyzeDatasetStats)
        .options(*undeferred_page(AnalyzeDatasetStats))
        .where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id == group.group_id,
        )
    )
    viewer = None
    if group.kind == "custom":
        viewer = await DatabasePrincipalRepository.read_principal(
            session, group.created_by or ""
        )
    page = None
    if group.kind == "public" or viewer is not None:
        try:
            page = await score_saved_group(
                session,
                dataset_id,
                group,
                viewer,
                partition_id=None,
                limit=ALL_ROWS,
                offset=0,
            )
        except BenchmarkRevisionNotFound:
            page = None
    if page is None:
        # Unavailable, or its creator is gone: the row's delete trigger drops its parts.
        if kept is not None:
            await session.delete(kept)
        return
    scope = (
        community_scope(dataset_id)
        if viewer is None
        else creator_scope(dataset_id, viewer.user_id)
    )
    trials, runs, document, inputs = await _document(
        session,
        BoardSource(scope, runs=False),
        page.items,
        page.incomplete,
        {
            "id": str(group.group_id),
            "name": group.definition["name"],
            "partition_id": page.partition_id or "",
            "revision": revision,
            "default": True,
            "kind": group.kind,
        },
        board=kept.board_id if kept else None,
    )
    # A group has one partition, so the kept row is the one to rewrite.
    row = kept or AnalyzeDatasetStats(dataset_id=dataset_id, group_id=group.group_id)
    partition = page.partition_id or ""
    row.partition_id, row.revision = partition, revision
    covered, named = _carried(trials, (*page.items, *page.incomplete))
    tasks = {*_compared_dataset_tasks(group), *await _trial_tasks(session, covered)}
    await _keep_page(
        session,
        row,
        page,
        (dataset_id, group.group_id, partition),
        covered,
        runs,
        named,
        sorted(tasks),
    )
    await _store_board(session, row, trials, runs, document, inputs)


async def store_model_setup(
    session: AsyncSession,
    settings: LeaderboardModelSettings,
    viewer: Principal | None,
    page: BenchmarkLeaderboardPage | None,
    compared: Sequence[UUID] = (),
) -> None:
    """Store a model setup's page over its *compared* tasks and the board over its
    groups, as *viewer* (the benchmark's owner, the creator, or None for a public setup)
    sees them; no page drops the row, whose delete trigger drops its parts."""
    kind = setup_kind(settings)
    table, column = SETUP_KINDS[kind].table, SETUP_KINDS[kind].owner_column
    owner_id = settings.custom_benchmark_id or settings.dataset_id
    assert owner_id is not None
    kept: AnalyzeModelStats | AnalyzeDatasetModelStats | None = await session.get(
        table, settings.id, options=undeferred_page(table)
    )
    if page is None:
        if kept is not None:
            await session.delete(kept)
        return
    if kind == "benchmark":
        assert viewer is not None
        benchmark = await session.get(CustomBenchmark, owner_id)
        assert benchmark is not None
        source = BoardSource(
            private_group_scope(owner_id, benchmark.owner_id, viewer), runs=True
        )
    else:
        scope = (
            community_scope(owner_id)
            if viewer is None
            else creator_scope(owner_id, viewer.user_id)
        )
        source = BoardSource(scope, runs=False)
    # Model groups lists an unranked group among its items too: it counts once.
    ranked = [row for row in page.items if row.completed_rounds]
    windows = {
        saved.group_id: (
            saved.definition["task_version_from"],
            saved.definition["task_version_to"],
        )
        for saved in await session.scalars(
            sa.select(LeaderboardModelGroup).where(
                LeaderboardModelGroup.settings_id == settings.id
            )
        )
    }
    trials, runs, document, inputs = await _document(
        session,
        source,
        ranked,
        [row for row in page.items if not row.completed_rounds],
        {
            "id": str(settings.id),
            "name": "Model groups",
            "partition_id": "",
            "revision": page.revision,
            "default": True,
            "kind": "model",
        },
        windows,
        kept.board_id if kept else None,
    )
    covered, named = _carried(trials, page.items)
    tasks = sorted({*await _trial_tasks(session, covered)} | set(compared))
    row = kept or table(settings_id=settings.id)
    setattr(row, column, owner_id)
    await _keep_page(
        session, row, page, (owner_id, settings.id, ""), covered, runs, named, tasks
    )
    await _store_board(
        session, row, trials, runs if source.runs else [], document, inputs
    )


async def _lock_dataset(session: AsyncSession, dataset_id: UUID) -> None:
    """Take the dataset's board lock, so two rebuilds or a save take turns."""
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"analyze-dataset:{dataset_id}")
            )
        )
    )


async def _drop_unsaved_dataset_boards(
    session: AsyncSession,
    dataset_id: UUID,
    groups: Sequence[LeaderboardGroup],
    unpublished: bool,
) -> None:
    """Delete the boards of groups no longer saved, and the judge row of a dataset
    that is no longer published."""
    await session.execute(
        sa.delete(AnalyzeDatasetStats).where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id.not_in([g.group_id for g in groups]),
        )
    )
    if unpublished:
        await session.execute(
            sa.delete(AnalyzeDatasetJudgeStats).where(
                AnalyzeDatasetJudgeStats.dataset_id == dataset_id
            )
        )


async def _pair_dataset_judge(
    session: AsyncSession, dataset_id: UUID, groups: Sequence[LeaderboardGroup]
) -> None:
    """Pair a dataset's public group boards' graders into its judge row."""
    # Only public groups pair: a custom board is its creator's, and pairing it would
    # show its creator's runs to every reader of the public judge.
    public = [g.group_id for g in groups if g.kind == "public"]
    rows = await _judged_boards(
        session,
        sa.select(
            AnalyzeDatasetStats.board_id,
            AnalyzeDatasetStats.trial_ids,
            AnalyzeDatasetStats.run_group_ids,
        )
        .where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id.in_(public),
        )
        .order_by(AnalyzeDatasetStats.group_id, AnalyzeDatasetStats.partition_id),
    )
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset_id)
    await _store_judge(
        session,
        judge or AnalyzeDatasetJudgeStats(dataset_id=dataset_id),
        judge is not None,
        rows,
    )


async def mark_dataset_boards(
    session: AsyncSession, dataset_id: UUID, group_ids: set[UUID] | None = None
) -> None:
    """A group save or a publish changed what a dataset's groups compare: mark their
    boards stale by definition and ask for the rebuild once the save commits."""
    await _lock_dataset(session, dataset_id)
    # A publish can change a model setup's members; a Standard group save cannot.
    if group_ids is None:
        await mark_model_group_settings(session, "dataset", dataset_id, DEFINITION)
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    groups = [] if publication is None else await _dataset_groups(session, dataset_id)
    await _drop_unsaved_dataset_boards(session, dataset_id, groups, publication is None)
    if publication is None:
        return
    due = [g.group_id for g in groups if group_ids is None or g.group_id in group_ids]
    await mark_boards(
        session, await _dataset_group_boards(session, dataset_id, due), DEFINITION
    )
    judge = await session.scalars(
        sa.select(AnalyzeDatasetJudgeStats.board_id).where(
            AnalyzeDatasetJudgeStats.dataset_id == dataset_id
        )
    )
    await mark_boards(session, judge, DATA)
    request_rebuilds(session, [("dataset", dataset_id)])


async def _dataset_holdings(
    session: AsyncSession, families: Iterable[Family], dataset_id: UUID | None = None
) -> dict[UUID, set[Family]]:
    """Each public dataset with a member of one of these families, mapped to the ones
    it holds, in dataset id order; only *dataset_id* when named."""
    keys = sorted(set(families))
    if not keys:
        return {}
    query = (
        sa.select(CanonicalDatasetTask.dataset_id, Task.org, Task.name)
        .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
        .where(sa.tuple_(Task.org, Task.name).in_(keys))
    )
    if dataset_id is not None:
        query = query.where(CanonicalDatasetTask.dataset_id == dataset_id)
    held: dict[UUID, set[Family]] = {}
    for held_by, org, name in await session.execute(query):
        held.setdefault(held_by, set()).add((org, name))
    return dict(sorted(held.items()))


async def backfill_stored_pages(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark each owner still holding a built board stored before pages, in its own
    commit, and ask for its rebuild; a placeholder is not one. Returns how many."""
    built = sa.select(AnalyzeBoardPart.board_id).where(
        AnalyzeBoardPart.part == BOARD_PART
    )
    done = 0
    for owner in BOARD_OWNERS:
        table = owner.tables[0]
        column = getattr(table, owner.owner_column)
        old = (table.page_orders.is_(None), table.board_id.in_(built))
        async with sessions() as session:
            pending = list(
                await session.scalars(
                    sa.select(column).where(*old).distinct().order_by(column)
                )
            )
        for owner_id in pending:
            try:
                async with sessions() as session, session.begin():
                    boards = await session.scalars(
                        sa.select(table.board_id).where(column == owner_id, *old)
                    )
                    await mark_boards(session, boards, DATA)
                    request_rebuilds(session, [(owner.kind, owner_id)])
                    done += 1
            except Exception as exc:
                logger.warning(
                    "stored page backfill failed kind=%s owner=%s type=%s error=%s",
                    owner.kind,
                    owner_id,
                    type(exc).__name__,
                    exc,
                )
    return done


def _untimed(table: str, key: str, page: str) -> str:
    """Rows of *table* whose *page* holds an attempt with no time though its run's root
    has stored usage: a page stored before every attempt was timed (2026-11-01)."""
    arms = " UNION ALL ".join(
        f"SELECT s.{key} AS id, e #>> '{{trial_id}}' AS trial_id FROM {table} s, "
        f"jsonb_path_query(s.{page}, '{path}[*].evidence[*] ?"
        " (@.completion_seconds == null)') AS e"
        for path in ("$.items", "$.incomplete")
    )
    return (
        f"SELECT DISTINCT a.id FROM ({arms}) a "
        "JOIN trial_outcomes o ON o.trial_id = a.trial_id::uuid "
        "JOIN trial_outcomes r ON r.trial_id = o.root_trial_id "
        # A root with no usage stores JSON null (2,261 of 6,616 rows, 2026-11-01).
        # Review (#1362, usage without timestamps re-marked each start): none of 4,355
        # usage objects lacks either timestamp; one would cost a rebuild per start.
        "WHERE jsonb_typeof(r.usage) = 'object'"
    )


async def _mark_pages(
    sessions: async_sessionmaker[AsyncSession],
    find: Callable[[str, str, str], str],
    what: str,
) -> int:
    """Mark each board whose stored page `find(table, key, page)` selects, dirtying a
    model setup's own row for its owner's rebuild; returns how many boards."""
    try:
        async with sessions() as session, session.begin():
            marked = 0
            for owner in BOARD_OWNERS:
                table = owner.tables[0]
                found = sa.text(find(table.__tablename__, "board_id", "page"))
                boards = set((await session.execute(found)).scalars().all())
                holders = set(
                    await session.scalars(
                        sa.select(getattr(table, owner.owner_column)).where(
                            table.board_id.in_(boards)
                        )
                    )
                )
                await mark_boards(session, boards, DATA)
                request_rebuilds(session, [(owner.kind, h) for h in sorted(holders)])
                marked += len(boards)
            # A model setup's page is stored as a Standard board's is: checked alike.
            for kind, setup in SETUP_KINDS.items():
                found = sa.text(find(setup.table.__tablename__, "settings_id", "page"))
                ids = set((await session.execute(found)).scalars().all())
                if not ids:
                    continue
                owners = await session.scalars(
                    sa.select(getattr(setup.table, setup.owner_column)).where(
                        setup.table.settings_id.in_(ids)
                    )
                )
                request_rebuilds(session, [(kind, owner) for owner in set(owners)])
                await mark_setups(session, kind, ids)
                marked += len(ids)
    except Exception as exc:
        logger.warning(
            "%s page repair failed type=%s error=%s", what, type(exc).__name__, exc
        )
        return 0
    return marked


async def mark_untimed_pages(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark each board, a model setup's too, whose stored page lacks a time its run's
    usage gives; the score worker's start runs it. Returns how many."""
    # Review (#1362, a migration's marks taken by the older release mid-deploy): only
    # the new code's start-up pass runs this, and a rebuilt page no longer matches, so
    # each such page is marked once (8 boards, 1 model page, 37-75 ms, 2026-11-01).
    return await _mark_pages(sessions, _untimed, "untimed")


def _roundless(table: str, key: str, page: str) -> str:
    """Rows of *table* whose *page* holds a row with attempts, no complete round and no
    usage: the shape of a page stored before such a row summed its covered tasks."""
    test = (
        "(@.completed_rounds == 0 && @.evidence.size() > 0"
        " && @.usage.scored_attempts == 0)"
    )
    return f"SELECT s.{key} FROM {table} s WHERE " + " OR ".join(
        f"jsonb_path_exists(s.{page}, '{path}[*] ? {test}')"
        for path in ("$.items", "$.incomplete")
    )


async def mark_roundless_pages(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark each board, a model setup's too, whose stored roundless row has no usage;
    the score worker's start runs it. Returns how many."""
    # A rebuilt row counts its attempts, so each page is marked once (9 of 14 Standard
    # pages, 0 of 1 model page, 26 ms warm on production, 2026-11-02).
    return await _mark_pages(sessions, _roundless, "roundless")


#: The fields the current build writes into every stored leaderboard row; a page stored
#: without one predates it, and `mark_pages_missing_row_fields` has it rebuilt once.
PAGE_ROW_FIELDS = ("unfinished", "usage.retried_attempts")


def _missing_row_fields(table: str, key: str, page: str) -> str:
    """Rows of *table* whose *page* holds a leaderboard row without a field
    `PAGE_ROW_FIELDS` names."""
    absent = " || ".join(f"!(exists(@.{field}))" for field in PAGE_ROW_FIELDS)
    found = " OR ".join(
        f"jsonb_path_exists(s.{page}, '{path}[*] ? ({absent})')"
        for path in ("$.items", "$.incomplete")
    )
    return f"SELECT s.{key} AS id FROM {table} s WHERE {found}"


async def mark_pages_missing_row_fields(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Mark each board, a model setup's too, whose stored rows lack a field
    `PAGE_ROW_FIELDS` names; the score worker's start runs it. Returns how many."""
    # Read-only on production (2026-11-02): 14 boards of 8 benchmarks and 1 model page,
    # 0.06 s; a rebuilt page has every field, so each is marked once.
    return await _mark_pages(sessions, _missing_row_fields, "row field")


def _defaulted(table: str, key: str, page: str) -> str:
    """Rows of *table* whose *page* shows a run group that left its effort to the
    CLI, so its label may now be a level."""
    shown = f'@.configuration.reasoning_effort == "{PROVIDER_DEFAULT}"'
    found = " OR ".join(
        f"jsonb_path_exists(s.{page}, '{path}[*] ? ({shown})')"
        for path in ("$.items", "$.incomplete")
    )
    return f"SELECT s.{key} AS id FROM {table} s WHERE {found}"


async def mark_default_effort_pages(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark each board, a model setup's too, whose stored page shows a default effort,
    for a rebuild naming its level; the effort backfill runs it. Returns how many."""
    return await _mark_pages(sessions, _defaulted, "default effort")


#: The sections the current build writes into every board document; a built board stored
#: without one predates it, and `backfill_board_sections` has it rebuilt once.
BOARD_SECTIONS = ("usage", "compared", "tool_names")
#: The fields the current build writes into every usage round, held to the same rule: a
#: round without `retried` summed its retried attempts into its total.
USAGE_ROUND_FIELDS = ("retried", "retried_tasks")
#: The fields the current build writes into every board's statistics; a board whose
#: statistics lack one predates the 2026-11-03 tests and is rebuilt once.
STATS_FIELDS = ("task_corr_marks",)
#: The fields the current build writes into every frontier row; a board whose rows lack
#: `complete` predates the 2026-11-06 complete-groups-only rule and is rebuilt once.
FRONTIER_FIELDS = ("complete",)


async def backfill_board_sections(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark each built board, a model setup's too, missing a field `BOARD_SECTIONS`,
    `USAGE_ROUND_FIELDS`, `STATS_FIELDS` or `FRONTIER_FIELDS` names; a count."""
    # Group, dataset and model setup boards get these sections; a judge board's never.
    # Review finding (PR 1371, batch or cap these rebuilds) does not hold: on production
    # (read-only, 2026-11-01) the pass finds 15 boards of 9 owners, once, and this repo
    # caps nothing without a measured problem.
    # The round check (read-only, 2026-11-02) finds 13 boards: 10 group, 2 dataset and
    # 1 model, in 34 to 61 ms; a rebuilt round has the fields, so each is marked once.
    built = sa.union_all(
        sa.select(AnalyzeGroupStats.board_id), sa.select(AnalyzeDatasetStats.board_id)
    )
    absent = " || ".join(f"!(exists(@.{field}))" for field in USAGE_ROUND_FIELDS)
    unfielded = sa.cast(f"$.usage.rounds[*] ? ({absent})", JSONPATH)
    stale = " || ".join(f"!(exists(@.{field}))" for field in STATS_FIELDS)
    # Read-only on production (2026-11-03): 17 boards with statistics, 50 to 89 ms.
    unstated = sa.cast(f"$.stats ? ({stale})", JSONPATH)
    # Read-only on production (2026-11-06): 15 of 20 boards, every one with a frontier,
    # in 48 to 58 ms.
    unranked = " || ".join(f"!(exists(@.{field}))" for field in FRONTIER_FIELDS)
    unflagged = sa.cast(f"$.frontier[*] ? ({unranked})", JSONPATH)
    old = (
        AnalyzeBoardPart.part == BOARD_PART,
        sa.or_(
            sa.not_(AnalyzeBoardPart.content.has_all(array(BOARD_SECTIONS))),
            sa.func.jsonb_path_exists(AnalyzeBoardPart.content, unfielded),
            sa.func.jsonb_path_exists(AnalyzeBoardPart.content, unstated),
            sa.func.jsonb_path_exists(AnalyzeBoardPart.content, unflagged),
            # A board built before its configurations, trials and cells were stored.
            # One naming none stores no rows (4 on production, 2026-11-04): skipped.
            sa.and_(
                ~sa.exists().where(
                    AnalyzeBoardConfig.board_id == AnalyzeBoardPart.board_id
                ),
                sa.func.jsonb_array_length(AnalyzeBoardPart.content["configurations"])
                > 0,
            ),
        ),
    )
    async with sessions() as session, session.begin():
        boards = list(
            await session.scalars(
                sa.select(AnalyzeBoardPart.board_id).where(
                    AnalyzeBoardPart.board_id.in_(built), *old
                )
            )
        )
        if boards:
            await mark_boards(session, boards, DATA)
            request_rebuilds(session, await marked_owners(session, boards))
        marked = len(boards)
        # A model setup's board is built as a Standard board's is: checked alike.
        for kind, setup in SETUP_KINDS.items():
            owner = getattr(setup.table, setup.owner_column)
            held = (
                await session.execute(
                    sa.select(setup.table.settings_id, owner)
                    .join(
                        AnalyzeBoardPart,
                        AnalyzeBoardPart.board_id == setup.table.board_id,
                    )
                    .where(*old)
                )
            ).all()
            if held:
                await mark_setups(session, kind, [settings for settings, _ in held])
                request_rebuilds(session, [(kind, o) for o in {o for _, o in held}])
                marked += len(held)
    return marked


async def _saved_families(
    session: AsyncSession, benchmark: CustomBenchmark, group_ids: set[UUID]
) -> set[Family]:
    """Every current member's family these saved groups compare, as their boards do; a
    legacy one compares the whole task list."""
    families: set[Family] = set()
    stored = await benchmark_owner(benchmark).definitions(session)
    members = await benchmark_member_families(session, benchmark)
    for group in saved_groups(stored):
        if group.group_id in group_ids:
            compared = await _group_families(session, stored, group)
            families |= members if compared is None else compared & members
    return families


async def mark_saved_groups(
    session: AsyncSession, benchmark: CustomBenchmark, group_ids: set[UUID]
) -> None:
    """A save changed what these groups compare: mark their boards and the pairing,
    drop a removed group's board, and ask for the rebuild once the save commits."""
    await _renumber_groups(session, benchmark)
    saved = {
        g.group_id
        for g in saved_groups(await benchmark_owner(benchmark).definitions(session))
    }
    boards = await _group_boards(
        session, benchmark.benchmark_id, sorted(group_ids & saved)
    )
    await mark_boards(session, boards, DEFINITION)
    judge = await session.scalars(
        sa.select(AnalyzeJudgeStats.board_id).where(
            AnalyzeJudgeStats.benchmark_id == benchmark.benchmark_id
        )
    )
    await mark_boards(session, judge, DATA)
    request_rebuilds(session, [("benchmark", benchmark.benchmark_id)])


async def mark_member_boards(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    changed: Mapping[UUID, Family] | None = None,
) -> None:
    """Mark the legacy group, each saved group naming a `changed` (added or dropped)
    member version or comparing its family, and every model setup, by definition."""
    if await mark_model_group_settings(
        session, "benchmark", benchmark.benchmark_id, DEFINITION
    ):
        request_rebuilds(session, [("benchmark", benchmark.benchmark_id)])
    changed = changed or {}
    families = set(changed.values())
    groups: set[UUID] = set()
    stored = await benchmark_owner(benchmark).definitions(session)
    for group in saved_groups(stored):
        if (
            group.legacy
            or changed.keys() & set(group.task_ids)
            or (
                families
                and families & (await _group_families(session, stored, group) or set())
            )
        ):
            groups.add(group.group_id)
    if groups:
        await mark_saved_groups(session, benchmark, groups)


async def _owner_marks(
    session: AsyncSession, boards: sa.Select[Any]
) -> tuple[list[Any], dict[UUID, tuple[str, str]]]:
    """The (group, board) rows *boards* selects and the marks those boards carry."""
    rows = list((await session.execute(boards)).all())
    return rows, await marks_of(session, [row.board_id for row in rows])


async def _remarked(
    session: AsyncSession, boards: sa.Select[Any], seen: Mapping[UUID, tuple[str, str]]
) -> bool:
    """Whether a board of this owner carries a mark newer than the digest *seen*."""
    rows, marks = await _owner_marks(session, boards)
    return any(
        marks[row.board_id][0] != seen.get(row.board_id, (None,))[0]
        for row in rows
        if row.board_id in marks
    )


async def _rebuild_step(
    sessions: async_sessionmaker[AsyncSession],
    owner: tuple[str, UUID],
    step: Any,
    refresh: Callable[[AsyncSession], Awaitable[None]],
    boards: Iterable[UUID],
    marks: Mapping[UUID, tuple[str, str]],
) -> None:
    """Run one rebuild step in its own commit, clearing the marks it saw only if their
    digest is still there; a failure is logged and keeps them for the next ask."""
    held = list(boards)
    try:
        async with sessions() as session, session.begin():
            token = SCORED.set(await scored_changes(session, held))
            try:
                await refresh(session)
            finally:
                SCORED.reset(token)
            for board in held:
                if board in marks:
                    await clear_mark(session, board, marks[board][0])
    except Exception as exc:
        logger.warning(
            "analyze board rebuild failed kind=%s owner=%s step=%s type=%s error=%s",
            *owner,
            step,
            type(exc).__name__,
            exc,
        )


async def _rebuild_marked(
    sessions: async_sessionmaker[AsyncSession],
    owner: tuple[str, UUID],
    boards: tuple[sa.Select[Any], sa.Select[Any]],
    read_saved: Callable[[AsyncSession], Awaitable[Sequence[Any]]],
    refresh_group: Callable[[Any, AsyncSession], Awaitable[None]],
    refresh_judge: Callable[[AsyncSession], Awaitable[None]],
    judge_always: bool = False,
) -> bool:
    """Rebuild an owner's marked or missing group boards one commit each, then its judge
    pairing; True when a mark arrived meanwhile, so the caller runs one more."""
    groups, judges = boards
    async with sessions() as session:
        rows, marks = await _owner_marks(session, groups)
        judge_rows, judge_marks = await _owner_marks(session, judges)
        # After the marks: a mark seen here has its group in this list, and a save this
        # read missed moves or adds a mark, which keeps it and runs one more pass.
        saved = await read_saved(session)
    held: dict[UUID, list[UUID]] = {}
    for row in rows:
        held.setdefault(row.group_id, []).append(row.board_id)
    for group in saved:
        ids = held.get(group.group_id, [])
        if ids and not any(board in marks for board in ids):
            continue
        refresh = partial(refresh_group, group)
        await _rebuild_step(sessions, owner, group.group_id, refresh, ids, marks)
    if marks or judge_marks or not judge_rows or judge_always:
        ids = [row.board_id for row in judge_rows]
        await _rebuild_step(sessions, owner, "judge", refresh_judge, ids, judge_marks)
    seen = {**marks, **judge_marks}
    async with sessions() as session:
        return await _remarked(session, groups, seen) or await _remarked(
            session, judges, seen
        )


async def _refresh_benchmark_group(
    benchmark_id: UUID, group: Any, session: AsyncSession
) -> None:
    """Rebuild one group as the benchmark's owner; with no owner the step fails, so the
    board keeps its mark."""
    current = await session.get(CustomBenchmark, benchmark_id)
    if current is None:
        return
    owner = await DatabasePrincipalRepository.read_principal(session, current.owner_id)
    if owner is None:
        raise AnalyzeStatsUnavailable("the benchmark's owner is gone")
    await _refresh_group(session, current, owner, group)


async def rebuild_benchmark(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> bool:
    """Rebuild a custom benchmark's marked or missing group boards, each in its own
    commit, then its judge pairing; True when a mark arrived meanwhile."""

    async def read_saved(session: AsyncSession) -> list[Any]:
        """The benchmark's saved groups by id, none once it is gone."""
        benchmark = await session.get(CustomBenchmark, benchmark_id)
        if benchmark is None:
            return []
        stored = await benchmark_owner(benchmark).definitions(session)
        return sorted(saved_groups(stored), key=lambda g: g.group_id)

    refresh_group = partial(_refresh_benchmark_group, benchmark_id)

    async def refresh_judge(session: AsyncSession) -> None:
        """Re-pair the benchmark's graders, if it is still there."""
        current = await session.get(CustomBenchmark, benchmark_id)
        if current is not None:
            await _refresh_judge(session, current)

    remarked = await _rebuild_marked(
        sessions,
        ("benchmark", benchmark_id),
        (
            sa.select(AnalyzeGroupStats.group_id, AnalyzeGroupStats.board_id).where(
                AnalyzeGroupStats.benchmark_id == benchmark_id
            ),
            sa.select(AnalyzeJudgeStats.benchmark_id, AnalyzeJudgeStats.board_id).where(
                AnalyzeJudgeStats.benchmark_id == benchmark_id
            ),
        ),
        read_saved,
        refresh_group,
        refresh_judge,
    )
    model_remarked = await rebuild_model_group_settings(
        sessions, "benchmark", benchmark_id
    )
    return remarked or model_remarked


async def _refresh_dataset_group_locked(
    dataset_id: UUID, group: Any, session: AsyncSession
) -> None:
    """Rebuild one group as the lock leaves it: a save holding it has committed, so its
    definition and version are read after it, as a custom group's are."""
    await _lock_dataset(session, dataset_id)
    if await session.get(CanonicalDatasetPublication, dataset_id) is None:
        return
    saved = {g.group_id: g for g in await _dataset_groups(session, dataset_id)}
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    if group.group_id in saved and publication is not None:
        await _refresh_dataset_group(
            session, dataset_id, saved[group.group_id], publication.version
        )


async def rebuild_dataset(
    sessions: async_sessionmaker[AsyncSession], dataset_id: UUID
) -> bool:
    """As `rebuild_benchmark` for a public dataset: its marked or missing group boards,
    each in its own commit, then drop unsaved groups' boards and re-pair the judge."""

    async def read_saved(session: AsyncSession) -> list[LeaderboardGroup]:
        """The dataset's saved groups, none once it is unpublished."""
        if await session.get(CanonicalDatasetPublication, dataset_id) is None:
            return []
        return await _dataset_groups(session, dataset_id)

    refresh_group = partial(_refresh_dataset_group_locked, dataset_id)

    async def refresh_judge(session: AsyncSession) -> None:
        """Drop unsaved groups' boards and, while published, re-pair the judge, reading
        the groups after the lock so a group saved meanwhile keeps its placeholder."""
        await _lock_dataset(session, dataset_id)
        saved = await read_saved(session)
        publication = await session.get(CanonicalDatasetPublication, dataset_id)
        await _drop_unsaved_dataset_boards(
            session, dataset_id, saved, publication is None
        )
        if publication is not None:
            await _pair_dataset_judge(session, dataset_id, saved)

    async with sessions() as session:
        unpublished = await session.get(CanonicalDatasetPublication, dataset_id) is None
    remarked = await _rebuild_marked(
        sessions,
        ("dataset", dataset_id),
        (
            sa.select(AnalyzeDatasetStats.group_id, AnalyzeDatasetStats.board_id).where(
                AnalyzeDatasetStats.dataset_id == dataset_id
            ),
            sa.select(
                AnalyzeDatasetJudgeStats.dataset_id, AnalyzeDatasetJudgeStats.board_id
            ).where(AnalyzeDatasetJudgeStats.dataset_id == dataset_id),
        ),
        read_saved,
        refresh_group,
        refresh_judge,
        judge_always=unpublished,
    )
    model_remarked = await rebuild_model_group_settings(sessions, "dataset", dataset_id)
    return remarked or model_remarked


async def _follow_step(
    sessions: async_sessionmaker[AsyncSession],
    follow: Follow,
    refresh: Callable[[AsyncSession], Awaitable[None]],
) -> None:
    """Run one board's builder narrowed to the followed configurations, in a session
    that is rolled back: it writes nothing, and hands its inputs to *follow*. A
    failure is logged; the board's stored rows stay as they were until the next
    change."""
    token = FOLLOW.set(follow)
    try:
        async with sessions() as session:
            # Nothing the builder touches on the board's rows may reach the database.
            session.sync_session.autoflush = False
            try:
                await refresh(session)
            finally:
                await session.rollback()
    except Exception as exc:
        logger.warning(
            "analyze board follow failed type=%s error=%s", type(exc).__name__, exc
        )
    finally:
        FOLLOW.reset(token)


async def _store_followed(
    sessions: async_sessionmaker[AsyncSession], follow: Follow
) -> None:
    """Store what a follow found: a board's vanished configurations in one commit, then
    each configuration holding a followed digest, each in a commit of its own."""
    tasks = {f"{org}/{name}" for org, name in follow.families}
    found, follow.found = follow.found, []
    for table, board, seen, inputs in found:
        async with sessions() as session:
            built = await session.scalar(
                sa.select(sa.exists().where(AnalyzeBoardConfig.board_id == board))
            )
        # A board no build has stored inputs for waits for its start-up rebuild, which
        # writes all of them; a follow would leave it half stored and never marked.
        if not built:
            continue
        async with sessions() as session, session.begin():
            if not await _as_read(session, table, board, seen):
                continue
            # Read under the board's lock, before the prune drops any of them.
            rows = (
                await session.execute(
                    sa.select(
                        AnalyzeBoardConfig.config_key,
                        AnalyzeBoardConfig.digests,
                        AnalyzeBoardConfig.sampled_tasks,
                        AnalyzeBoardConfig.sampled_versions,
                        AnalyzeBoardConfig.sampled_runs,
                    ).where(AnalyzeBoardConfig.board_id == board)
                )
            ).all()
            stored = {key: set(digests) for key, digests, *_ in rows}
            covered = {key: tuple(found) for key, _, *found in rows}
            # Other rows' errors count on what a row covers and a follow rebuilds none
            # of them: a row with no coverage stored, or one that moved, needs a build.
            named = {c.key for c in inputs.configs}
            stale = any(None in found for found in covered.values()) or any(
                # A Standard row that lost every sample is pruned, coverage and all.
                key not in named and follow.digests & digests and any(covered[key])
                for key, digests in stored.items()
            )
            await prune_inputs(session, board, named, whole=False, follow=follow)
        for config in inputs.configs:
            # A row the narrowing left without samples (a model board lists every saved
            # group) was not rebuilt; storing it would delete its trials and cells.
            if not follow.held & {*config.digests, *stored.get(config.key, ())}:
                continue
            stale = stale or covered.get(config.key) != (
                config.sampled_tasks,
                config.sampled_versions,
                config.sampled_runs,
            )
            one = BoardInputs(
                [config], [m for m in inputs.members if m[0] == config.key]
            )
            async with sessions() as session, session.begin():
                if not await _as_read(session, table, board, seen):
                    break
                await store_inputs(
                    session,
                    board,
                    one,
                    whole=False,
                    tasks=tasks,
                    follow=follow,
                    prune=False,
                )
        if stale:
            async with sessions() as session, session.begin():
                # A rebuild that landed since the read already stored every row.
                stale = await _as_read(session, table, board, seen)
                if stale:
                    await mark_boards(session, [board], DATA)
        if stale:
            async with sessions() as session:
                await start_marked(session, [board])


async def _as_read(session: AsyncSession, table: Any, board: UUID, seen: Any) -> bool:
    """Whether the board row is as the follow read it, locked until this commit: a
    rebuild or delete since then stored newer inputs, or none, and wins."""
    now = await session.scalar(
        sa.select(table.computed_at).where(table.board_id == board).with_for_update()
    )
    return now is not None and now == seen


async def follow_benchmark(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID, follow: Follow
) -> None:
    """Follow a change through a custom benchmark's group boards and model setups."""
    async with sessions() as session:
        benchmark = await session.get(CustomBenchmark, benchmark_id)
        if benchmark is None:
            return
        stored = await benchmark_owner(benchmark).definitions(session)
        groups = []
        for group in saved_groups(stored):
            compared = await _group_families(session, stored, group)
            if compared is None or compared & follow.families:
                groups.append(group)
    for group in groups:
        step = partial(_refresh_benchmark_group, benchmark_id, group)
        await _follow_step(sessions, follow, step)
    await _follow_model_setups(sessions, "benchmark", benchmark_id, follow)
    await _store_followed(sessions, follow)


async def follow_dataset(
    sessions: async_sessionmaker[AsyncSession], dataset_id: UUID, follow: Follow
) -> None:
    """Follow a change through a public dataset's group boards and model setups."""
    async with sessions() as session:
        if await session.get(CanonicalDatasetPublication, dataset_id) is None:
            return
        groups = [
            g
            for g in await _dataset_groups(session, dataset_id)
            if _compared_families(g) & follow.families
        ]
    for group in groups:
        step = partial(_refresh_dataset_group_locked, dataset_id, group)
        await _follow_step(sessions, follow, step)
    await _follow_model_setups(sessions, "dataset", dataset_id, follow)
    await _store_followed(sessions, follow)


def _setup_families(definition: Mapping[str, Any]) -> set[Family] | None:
    """The task families a model setup saved; None when it reads its tasks as they are
    now: it follows its members, or a saved task has no family (an older save)."""
    if definition.get("follows_members"):
        return None
    families = definition.get("task_families", {})
    held: set[Family] = set()
    for task_id in definition.get("task_ids", []):
        family = families.get(str(task_id))
        if family is None:
            return None
        held.add((family[0], family[1]))
    return held


async def _follow_model_setups(
    sessions: async_sessionmaker[AsyncSession],
    kind: str,
    owner_id: UUID,
    follow: Follow,
) -> None:
    """Follow a change through the owner's model setups that saved a changed family."""
    from ge_api.services.leaderboard_model_groups import refresh_model_group_settings

    column = SETUP_KINDS[kind].settings_column
    async with sessions() as session:
        setups = [
            setup
            for setup, definition in await session.execute(
                sa.select(
                    LeaderboardModelSettings.id, LeaderboardModelSettings.definition
                ).where(column == owner_id)
            )
            if (held := _setup_families(definition)) is None or held & follow.families
        ]

    async def refresh(setup: UUID, session: AsyncSession) -> None:
        """Build one setup's page and board narrowed to the follow."""
        settings = await session.get(LeaderboardModelSettings, setup)
        if settings is not None:
            await refresh_model_group_settings(session, settings)

    for setup in setups:
        await _follow_step(sessions, follow, partial(refresh, setup))


@dataclass(frozen=True, slots=True)
class BoardOwner:
    """One kind of stored board (custom benchmarks or public datasets): who holds a task
    family, the boards a change makes stale, and the kind's tables and owner column."""

    kind: str
    holdings: Callable[
        [AsyncSession, Iterable[Family], UUID | None],
        Awaitable[dict[UUID, set[Family]]],
    ]
    affected: Callable[[AsyncSession, UUID, set[Family]], Awaitable[list[UUID]]]
    #: Rebuild the owner's marked boards, each in its own commit; True when a mark
    #: arrived meanwhile.
    rebuild: Callable[[async_sessionmaker[AsyncSession], UUID], Awaitable[bool]]
    #: Recalculate the stored inputs of the owner's boards a change touched.
    follow: Callable[[async_sessionmaker[AsyncSession], UUID, Follow], Awaitable[None]]
    #: The kind's stored tables, the one holding its Standard pages first.
    tables: tuple[Any, ...]
    owner_column: str
    #: The owner's column on `LeaderboardGroup`, which a saved group's watch reads.
    saved_column: str


async def _benchmark_boards(
    session: AsyncSession, benchmark_id: UUID, families: set[Family]
) -> list[UUID]:
    """The stored boards of a custom benchmark's groups comparing one of these families
    (every partition of each), and its judge pairing when any group is one."""
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    if benchmark is None:
        return []
    stored = await benchmark_owner(benchmark).definitions(session)
    groups = []
    for group in saved_groups(stored):
        compared = await _group_families(session, stored, group)
        if compared is None or compared & families:
            groups.append(group.group_id)
    if not groups:
        return []
    return [
        *await _group_boards(session, benchmark_id, groups),
        *await session.scalars(
            sa.select(AnalyzeJudgeStats.board_id).where(
                AnalyzeJudgeStats.benchmark_id == benchmark_id
            )
        ),
    ]


async def _held_boards(
    session: AsyncSession,
    table: Any,
    column: str,
    owner_id: UUID,
    groups: Sequence[UUID],
) -> list[UUID]:
    """The boards of these groups, every partition; a group with none gets a placeholder
    (a row holding only a mark), so there is always a board to mark and subscribe to."""
    owned = (getattr(table, column) == owner_id, table.group_id.in_(groups))
    built = set(await session.scalars(sa.select(table.group_id).where(*owned)))
    missing = [
        {
            column: owner_id,
            "group_id": group_id,
            "partition_id": "",
            "trial_ids": [],
            "run_group_ids": [],
        }
        for group_id in groups
        if group_id not in built
    ]
    if missing:
        # Two first job ends of one group race here: the later takes the earlier's row.
        await session.execute(insert(table.__table__).on_conflict_do_nothing(), missing)
    return list(await session.scalars(sa.select(table.board_id).where(*owned)))


async def _group_boards(
    session: AsyncSession, benchmark_id: UUID, groups: Sequence[UUID]
) -> list[UUID]:
    """The boards of these custom benchmark groups, as `_held_boards`."""
    return await _held_boards(
        session, AnalyzeGroupStats, "benchmark_id", benchmark_id, groups
    )


async def _dataset_boards(
    session: AsyncSession, dataset_id: UUID, families: set[Family]
) -> list[UUID]:
    """The stored boards of a public dataset's groups comparing one of these families,
    and the dataset's judge pairing when any group is one."""
    groups = [
        g.group_id
        for g in await _dataset_groups(session, dataset_id)
        if _compared_families(g) & families
    ]
    if not groups or await session.get(CanonicalDatasetPublication, dataset_id) is None:
        return []
    return [
        *await _dataset_group_boards(session, dataset_id, groups),
        *await session.scalars(
            sa.select(AnalyzeDatasetJudgeStats.board_id).where(
                AnalyzeDatasetJudgeStats.dataset_id == dataset_id
            )
        ),
    ]


async def _dataset_group_boards(
    session: AsyncSession, dataset_id: UUID, groups: Sequence[UUID]
) -> list[UUID]:
    """The boards of these dataset groups, as `_held_boards`."""
    return await _held_boards(
        session, AnalyzeDatasetStats, "dataset_id", dataset_id, groups
    )


#: Every kind of stored board; a new kind is one row here.
BOARD_OWNERS = (
    BoardOwner(
        "benchmark",
        _holdings,
        _benchmark_boards,
        rebuild_benchmark,
        follow_benchmark,
        (AnalyzeGroupStats, AnalyzeJudgeStats, AnalyzeModelStats),
        "benchmark_id",
        "custom_benchmark_id",
    ),
    BoardOwner(
        "dataset",
        _dataset_holdings,
        _dataset_boards,
        rebuild_dataset,
        follow_dataset,
        (AnalyzeDatasetStats, AnalyzeDatasetJudgeStats, AnalyzeDatasetModelStats),
        "dataset_id",
        "dataset_id",
    ),
)


async def marked_owners(
    session: AsyncSession, board_ids: Iterable[UUID] | None = None
) -> set[tuple[str, UUID]]:
    """The (kind, owner) of every owner holding a marked board among *board_ids*, or
    anywhere when none are named."""
    marked = sa.select(AnalyzeBoardPart.board_id).where(AnalyzeBoardPart.part == MARK)
    if board_ids is not None:
        named = list(board_ids)
        if not named:
            return set()
        marked = marked.where(AnalyzeBoardPart.board_id.in_(named))
    owners: set[tuple[str, UUID]] = set()
    for kind in BOARD_OWNERS:
        for table in kind.tables:
            found = await session.scalars(
                sa.select(getattr(table, kind.owner_column)).where(
                    table.board_id.in_(marked)
                )
            )
            owners |= {(kind.kind, owner) for owner in found}
    if board_ids is None:
        owners |= await marked_model_group_owners(session)
    return owners


async def start_marked(session: AsyncSession, board_ids: Iterable[UUID]) -> None:
    """Ask for the rebuild of every owner holding a marked board among these; the
    permission pass and the reads call it after their read rule has passed."""
    start_rebuilds(await marked_owners(session, board_ids))


async def start_marked_pages(session: AsyncSession, page_ids: Iterable[UUID]) -> None:
    """As `start_marked`, for the boards of these stored leaderboard pages; one read
    finds the marked ones, so an unmarked page costs no owner scan."""
    ids = list(page_ids)
    if not ids:
        return
    tables = (
        AnalyzeGroupStats,
        AnalyzeDatasetStats,
        *(setup.table for setup in SETUP_KINDS.values()),
    )
    boards = sa.union_all(
        *(sa.select(table.board_id).where(table.page_id.in_(ids)) for table in tables)
    ).subquery()
    marked = await session.scalars(
        sa.select(AnalyzeBoardPart.board_id).where(
            AnalyzeBoardPart.part == MARK,
            AnalyzeBoardPart.board_id.in_(sa.select(boards.c.board_id)),
        )
    )
    await start_marked(session, list(marked))


def owner_of(row: StoredBoard) -> tuple[str, UUID]:
    """The (kind, owner) a stored board row belongs to."""
    for kind in BOARD_OWNERS:
        if isinstance(row, kind.tables):
            return kind.kind, getattr(row, kind.owner_column)
    raise TypeError(f"not a stored board: {type(row).__name__}")


async def family_owners(
    session: AsyncSession, families: Iterable[Family]
) -> set[tuple[str, UUID]]:
    """The (kind, owner) of every owner holding one of these families; marks nothing."""
    changed = set(families)
    return {
        (kind.kind, owner_id)
        for kind in BOARD_OWNERS
        for owner_id in await kind.holdings(session, changed, None)
    }


async def _with_returned_parents(
    session: AsyncSession, families: Iterable[Family]
) -> set[Family]:
    """*families* plus the family each returned fork among them counts under."""
    changed = set(families)
    if not changed:
        return changed
    parents = await session.execute(
        sa.select(TaskRunReturn.parent_org, TaskRunReturn.parent_name)
        .join(Task, Task.task_id == TaskRunReturn.fork_task_id)
        .where(sa.tuple_(Task.org, Task.name).in_(sorted(changed)))
    )
    return changed | {(org, name) for org, name in parents}


async def mark_family_boards(
    session: AsyncSession,
    families: Iterable[Family],
    why: str = DATA,
    changes: Sequence[tuple[str, str, Iterable[str]]] = (),
) -> list[tuple[str, UUID]]:
    """Mark stale every stored board holding one of these families or the parent of a
    returned fork among them (a score mark with its *changes*); returns each owner
    marked. Nothing is rebuilt."""
    changed = await _with_returned_parents(session, families)
    owners: list[tuple[str, UUID]] = []
    for kind in BOARD_OWNERS:
        for owner_id in await kind.holdings(session, changed, None):
            boards = await kind.affected(session, owner_id, changed)
            models = await mark_model_group_settings(
                session, kind.kind, owner_id, why, changes
            )
            if boards:
                await mark_boards(session, boards, why, changes)
            if boards or models:
                owners.append((kind.kind, owner_id))
    return owners


def _trim_hidden_sectors(board: dict[str, Any], hidden: set[str]) -> None:
    """Drop a thin sector's figures when one of its tasks is hidden from the viewer,
    since a mean over fewer than three tasks would reveal it (sector plan Q5)."""
    for axis in (board.get("sectors") or {}).get("axes", []):
        gone = {
            t["key"]
            for t in axis["terms"]
            if t["tasks"] < 3 and hidden & set(t["task_keys"])
        }
        for field in ("cells", "marks"):
            axis[field] = [r for r in axis[field] if r["term"] not in gone]


def _relabel(value: Any, names: dict[str, str]) -> Any:
    """`value` with every string and key in `names` replaced by its alias."""
    if isinstance(value, str):
        return names.get(value, value)
    if isinstance(value, list):
        return [_relabel(v, names) for v in value]
    if isinstance(value, dict):
        return {names.get(k, k): _relabel(v, names) for k, v in value.items()}
    return value


async def _hidden_tasks(
    session: AsyncSession, principal: Principal, trial_ids: Iterable[UUID]
) -> tuple[dict[str, str], dict[str, str]]:
    """Aliases for the `org/name` keys, then the case keys, of the covered tasks the
    viewer cannot see, which the trial-set read leaves out too."""
    covered = sa.select(Trial.task_id).where(
        Trial.trial_id == sa.any_(uuid_array(list(trial_ids)))
    )
    hidden = await session.execute(
        sa.select(Task.org, Task.name, Task.case_key)
        .where(Task.task_id.in_(covered), ~visible_to(principal))
        .order_by(Task.task_id)
    )
    names: dict[str, str] = {}
    cases: dict[str, str] = {}
    # One alias per family and per case, so a viewer cannot count hidden versions.
    for org, name, case in hidden:
        names.setdefault(f"{org}/{name}", f"hidden task {len(names) + 1}")
        if case:
            cases.setdefault(case, f"hidden case {len(cases) + 1}")
    return names, cases


async def _regrades(
    session: AsyncSession, principal: Principal, trial_ids: Sequence[UUID]
) -> dict[str, int]:
    """How many of the trials' runs have a grade, and more than one, counting only the
    grades this viewer may read, as the leaderboard's grade counts do."""
    runs = sa.select(TrialOutcome.root_trial_id).where(
        TrialOutcome.trial_id == sa.any_(uuid_array(list(trial_ids)))
    )
    per_run = (
        sa.select(TrialGrade.run_trial_id, sa.func.count().label("n"))
        .join(Trial, Trial.trial_id == TrialGrade.grade_trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialGrade.grading_job_id)
        .where(
            TrialGrade.run_trial_id.in_(runs),
            job_visible_to(principal),
            trial_visible_to(principal),
        )
        .group_by(TrialGrade.run_trial_id)
        .subquery()
    )
    regraded, graded = (
        await session.execute(
            sa.select(
                sa.func.count().filter(per_run.c.n > 1), sa.func.count()
            ).select_from(per_run)
        )
    ).one()
    return {"regraded": regraded, "graded": graded}


async def zero_readable_boards(
    session: AsyncSession, principal: Principal, board_ids: Iterable[UUID]
) -> set[UUID]:
    """The boards Zero may serve *principal*: each only to the viewers it is computed
    for, and none in which *principal* would see a task aliased (REST serves those)."""
    # A refresh adds newly scored runs without moving the epoch, so a board goes only to
    # the viewers it is calculated for, who read every run it can come to cover.
    ids = list(board_ids)
    datasets: list[StoredBoard] = [
        *await session.scalars(
            sa.select(AnalyzeDatasetStats)
            .join(
                LeaderboardGroup,
                sa.and_(
                    LeaderboardGroup.dataset_id == AnalyzeDatasetStats.dataset_id,
                    LeaderboardGroup.group_id == AnalyzeDatasetStats.group_id,
                ),
            )
            .where(
                AnalyzeDatasetStats.board_id.in_(ids),
                sa.or_(
                    LeaderboardGroup.kind == "public",
                    LeaderboardGroup.created_by == principal.user_id,
                ),
            )
        ),
        *await session.scalars(
            sa.select(AnalyzeDatasetJudgeStats).where(
                AnalyzeDatasetJudgeStats.board_id.in_(ids)
            )
        ),
        # A dataset's model setup under its group rule: public, or the viewer's own.
        *await session.scalars(
            sa.select(AnalyzeDatasetModelStats)
            .join(
                LeaderboardModelSettings,
                LeaderboardModelSettings.id == AnalyzeDatasetModelStats.settings_id,
            )
            .where(
                AnalyzeDatasetModelStats.board_id.in_(ids),
                sa.or_(
                    LeaderboardModelSettings.kind == "public",
                    LeaderboardModelSettings.created_by == principal.user_id,
                ),
            )
        ),
    ]
    rows: list[tuple[StoredBoard, CustomBenchmark | None]] = [
        (row, None) for row in datasets
    ]
    # The owner alone: an admin may not read the owner's owner-only runs, so reads REST.
    for table in (AnalyzeGroupStats, AnalyzeJudgeStats, AnalyzeModelStats):
        rows += [
            (row, benchmark)
            for row, benchmark in await session.execute(
                sa.select(table, CustomBenchmark)
                .join(
                    CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id
                )
                .where(
                    table.board_id.in_(ids),
                    CustomBenchmark.deletion_started_at.is_(None),
                    CustomBenchmark.owner_id == principal.user_id,
                )
            )
        ]
    granted: set[UUID] = set()
    for row, benchmark in rows:
        # The board read's rules too: a run deleted since the last refresh hides its
        # trials until the worker recounts the board without it.
        if (await _hidden_tasks(session, principal, row.trial_ids))[0]:
            continue
        readable = (
            await viewer_reads_all(
                session, principal, benchmark, row.trial_ids, row.run_group_ids
            )
            if benchmark
            else await trial_set_readable(session, principal, frozenset(row.trial_ids))
        )
        # A dataset setup's board follows its page's rule: every selected task too.
        if readable and isinstance(row, AnalyzeDatasetModelStats):
            readable = await viewer_sees_every_task(
                session, principal, row.task_ids or []
            )
        if readable:
            granted.add(row.board_id)
    return granted


#: A board row checked for its viewer, its judge row, and the tasks its flags cover.
Checked = tuple[StoredBoard, StoredBoard | None, sa.Select[Any], bool]


async def read_group_stats(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> dict[str, Any]:
    """The stored board document and judge pairing for one group partition or model
    setup; a viewer who cannot read every trial or run either covers is refused, and a
    covered task the viewer cannot see is named by an alias only."""
    return await _served(
        session,
        principal,
        *await _checked_benchmark_board(
            session, principal, benchmark, group_id, partition_id, settings_id
        ),
    )


async def read_group_status(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> dict[str, Any]:
    """One group partition's or model setup's board status under the board read's rule:
    ids, the score flags and this viewer's regrade counts, without the document."""
    return await _replication(
        session,
        principal,
        await _status(
            session,
            principal,
            *await _checked_benchmark_board(
                session, principal, benchmark, group_id, partition_id, settings_id
            ),
        ),
    )


async def read_group_new_trials(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> dict[str, list[UUID]]:
    """One group partition's or model setup's new trials under the board read's rule."""
    stored, _, _, pending = await _checked_benchmark_board(
        session, principal, benchmark, group_id, partition_id, settings_id
    )
    return await _built_new_trials(session, principal, stored, pending)


async def _checked_benchmark_board(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
) -> Checked:
    """The benchmark board a read names, a model setup's or a group partition's, once
    the viewer passes its read rule."""
    if settings_id is not None:
        return await _checked_setup(
            session,
            principal,
            "benchmark",
            benchmark.benchmark_id,
            settings_id,
            benchmark,
        )
    assert group_id is not None
    return await _checked_group(session, principal, benchmark, group_id, partition_id)


async def _checked_setup(
    session: AsyncSession,
    principal: Principal,
    kind: str,
    owner_id: UUID,
    settings_id: UUID,
    benchmark: CustomBenchmark | None,
) -> Checked:
    """A saved model setup's board, without a judge pairing, once the viewer passes the
    setup's read rule: a benchmark reader's, or a public or own dataset setup."""
    settings = await session.get(LeaderboardModelSettings, settings_id)
    if (
        settings is None
        or setup_kind(settings) != kind
        or (settings.custom_benchmark_id or settings.dataset_id) != owner_id
        or (
            kind == "dataset"
            and settings.kind != "public"
            and settings.created_by != principal.user_id
        )
    ):
        raise AnalyzeStatsUnavailable("no such model setup")
    table = SETUP_KINDS[kind].table
    stored: AnalyzeModelStats | AnalyzeDatasetModelStats | None = await session.get(
        table, settings_id
    )
    if stored is None:
        raise AnalyzeStatsUnavailable("no statistics stored for this setup yet")
    # No judge pairing: it is built per configuration over all its runs, and groups of
    # one model share a configuration, so it would land on one group arbitrarily.
    covered = set(stored.trial_ids)
    if benchmark is not None:
        # Review finding (PR 1383, a reader's own extra run is missing from the owner's
        # board) is Standard's Analyze rule too (`viewer_reads_all` in its board read):
        # the reader sees less, never more, and refusing them would be a new rule.
        runs = set(stored.run_group_ids)
        if not await viewer_reads_all(session, principal, benchmark, covered, runs):
            raise AnalyzeStatsUnavailable("Trials unavailable")
    else:
        await authorize_trial_set(session, principal, frozenset(covered))
    # The flags cover every task the setup compares, as its stored page records them.
    compared = sa.select(Task.task_id).where(
        Task.task_id == sa.any_(uuid_array(list(stored.task_ids or ())))
    )
    return stored, None, compared, False


async def _partition_rows(
    session: AsyncSession,
    table: Any,
    owned: sa.ColumnElement[bool],
    group_id: UUID,
    partition_id: str | None,
) -> tuple[list[Any], bool]:
    """A group's rows for `partition_id` (all when None), and True when it is not stored
    yet: the rows are then the group's marked ones, which the page waits on."""
    query = (
        sa.select(table)
        .where(owned, table.group_id == group_id)
        .order_by(table.partition_id)
    )
    named = query.where(table.partition_id == partition_id) if partition_id else query
    rows = list(await session.scalars(named))
    if rows:
        return rows, False
    rows = list(await session.scalars(query)) if partition_id else []
    marks = await marks_of(session, [r.board_id for r in rows])
    rows = [r for r in rows if r.board_id in marks]
    if not rows:
        raise AnalyzeStatsUnavailable("no statistics stored for this group yet")
    return rows, True


async def _checked_group(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID,
    partition_id: str | None,
) -> Checked:
    """A group partition's board and judge rows once the viewer passes the read rule."""
    # A row can outlive its group when a refresh fails after the save removed it.
    listed = await benchmark_owner(benchmark).definitions(session)
    if group_id not in {g.group_id for g in saved_groups(listed)}:
        raise AnalyzeStatsUnavailable("no statistics stored for this group yet")
    rows, pending = await _partition_rows(
        session,
        AnalyzeGroupStats,
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        group_id,
        partition_id,
    )
    groups = await read_groups(session, [r.board_id for r in rows])
    stored = next(
        (r for r in rows if groups.get(r.board_id, {}).get("default")), rows[0]
    )
    # Review finding (PR 1174, two reads can pair an older board with a newer judge) is
    # an edge case: both rows are complete, the checks below cover exactly the two
    # served, and the page draws them apart; the next read agrees.
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    # The trial-set rule and the leaderboard's run rule (a run with one private job is
    # owner-only), shared with the stored leaderboard page.
    # Review finding (PR 1174, this refusal skips the router's 404) does not hold: the
    # router maps this to a 404 with the run rule's body.
    runs = {*stored.run_group_ids, *(judge.run_group_ids if judge else ())}
    if not await viewer_reads_all(
        session,
        principal,
        benchmark,
        {*stored.trial_ids, *(judge.trial_ids if judge else ())},
        runs,
    ):
        raise AnalyzeStatsUnavailable("Trials unavailable")
    # A board covering no trial is still served: it then holds only the group's name and
    # revision, which the groups summary already gives every reader of the benchmark.
    # The flags cover every task the group compares, trial or not, as the leaderboard's
    # flags cover its member tasks.
    families = sorted(await _saved_families(session, benchmark, {group_id}))
    compared = sa.select(Task.task_id).where(
        sa.tuple_(Task.org, Task.name).in_(families)
    )
    return stored, judge, compared, pending


async def read_dataset_stats(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> dict[str, Any]:
    """One dataset group's or model setup's stored board and the public judge pairing,
    refused for a source or covered trial the viewer cannot read; a hidden task is
    aliased."""
    return await _served(
        session,
        principal,
        *await _checked_dataset_board(
            session, principal, dataset_id, group_id, partition_id, settings_id
        ),
    )


async def read_dataset_status(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> dict[str, Any]:
    """One dataset group's or model setup's board status under the board read's rule,
    as the custom status read gives it."""
    return await _replication(
        session,
        principal,
        await _status(
            session,
            principal,
            *await _checked_dataset_board(
                session, principal, dataset_id, group_id, partition_id, settings_id
            ),
        ),
    )


async def read_dataset_new_trials(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> dict[str, list[UUID]]:
    """One dataset group's or model setup's new trials under the board read's rule."""
    stored, _, _, pending = await _checked_dataset_board(
        session, principal, dataset_id, group_id, partition_id, settings_id
    )
    return await _built_new_trials(session, principal, stored, pending)


async def _checked_dataset_board(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
) -> Checked:
    """The dataset board a read names, a model setup's or a group's, once the viewer
    passes its read rule."""
    if settings_id is not None:
        return await _checked_setup(
            session, principal, "dataset", dataset_id, settings_id, None
        )
    assert group_id is not None
    return await _checked_dataset(
        session, principal, dataset_id, group_id, partition_id
    )


async def _replication(
    session: AsyncSession, principal: Principal, status: dict[str, Any]
) -> dict[str, Any]:
    """*status* with whether Zero serves its board and pairing to *principal*, so the
    page waits for the replica only when its grant will come."""
    ids = {UUID(status["board_id"])}
    if status["judge_board_id"]:
        ids.add(UUID(status["judge_board_id"]))
    return {
        **status,
        "replicated": ids <= await zero_readable_boards(session, principal, ids),
    }


async def _checked_dataset(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID,
    partition_id: str | None,
) -> Checked:
    """A dataset group's board and judge rows once the viewer passes the read rule."""
    group = await readable_group(session, dataset_id, principal, group_id)
    if group is None:
        raise AnalyzeStatsUnavailable("no such leaderboard group")
    rows, pending = await _partition_rows(
        session,
        AnalyzeDatasetStats,
        AnalyzeDatasetStats.dataset_id == dataset_id,
        group_id,
        partition_id,
    )
    stored = rows[0]
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset_id)
    # A public board stores no run, and a custom board's runs are its creator's, the
    # one reader its group has, so the trial-set check is the whole rule.
    await authorize_trial_set(
        session,
        principal,
        frozenset(stored.trial_ids) | frozenset(judge.trial_ids if judge else ()),
    )
    # The flags cover every task the group compares, as a custom group's flags do.
    families = sorted(_compared_families(group))
    compared = sa.select(Task.task_id).where(
        sa.tuple_(Task.org, Task.name).in_(families)
    )
    return stored, judge, compared, pending


async def _building(session: AsyncSession, stored: StoredBoard, pending: bool) -> bool:
    """Whether the page waits for parts: a placeholder holds only its mark, and a
    pending partition's row is another partition's board."""
    return pending or stored.board_id not in await built_boards(
        session, [stored.board_id]
    )


async def _built_new_trials(
    session: AsyncSession, principal: Principal, stored: StoredBoard, pending: bool
) -> dict[str, list[UUID]]:
    """The new trials of a built board, refused as the board read refuses otherwise."""
    if await _building(session, stored, pending):
        raise AnalyzeStatsUnavailable("this board is being built")
    return await new_trials(session, principal, list(stored.trial_ids))


async def _status(
    session: AsyncSession,
    principal: Principal,
    stored: StoredBoard,
    judge: StoredBoard | None,
    compared: sa.Select[Any],
    pending: bool,
) -> dict[str, Any]:
    """A checked board's ids, when it was calculated, the score flags over its covered
    trials' tasks and `compared`, and this viewer's regrade counts."""
    covered = [*stored.trial_ids, *(judge.trial_ids if judge else ())]
    task_ids = await session.scalars(
        sa.select(Trial.task_id)
        .where(Trial.trial_id == sa.any_(uuid_array(covered)))
        .union(compared)
    )
    updating, stale = await scores_state(
        session, [t for t in task_ids if t is not None]
    )
    boards = [stored.board_id, *([judge.board_id] if judge else [])]
    marked = bool(await marks_of(session, boards))
    if marked:
        start_rebuilds([owner_of(stored)])
    return {
        "board_id": str(stored.board_id),
        "judge_board_id": str(judge.board_id) if judge else None,
        "computed_at": stored.computed_at.isoformat(),
        "scores_updating": updating or marked,
        "scores_stale": stale,
        "building": await _building(session, stored, pending),
        # Per viewer, so the count reveals no grade from a job this viewer cannot read.
        "regrades": await _regrades(session, principal, stored.trial_ids),
        # Per viewer like the regrades, so the shared document cannot hold it. It took
        # 25 ms warm on the largest board (1,388 trials, 2026-11-04 production copy),
        # and the page reads status on a replica change, never a timer.
        "judging": await board_judging(
            session, principal, stored.board_id, stored.trial_ids
        ),
    }


async def _served(
    session: AsyncSession,
    principal: Principal,
    stored: StoredBoard,
    judge: StoredBoard | None,
    compared: sa.Select[Any],
    pending: bool,
) -> dict[str, Any]:
    """A checked board as its viewer reads it, assembled from its parts: the status,
    hidden tasks aliased, and this viewer's regrade counts in its statistics."""
    status = await _status(session, principal, stored, judge, compared, pending)
    if status["building"]:
        raise AnalyzeStatsUnavailable("this board is being built")
    covered = [*stored.trial_ids, *(judge.trial_ids if judge else ())]
    documents = await read_documents(
        session, [stored.board_id, *([judge.board_id] if judge else [])]
    )
    names, cases = await _hidden_tasks(session, principal, covered)
    # Review finding (hidden tasks' `judge:<criterion>` keys stay unaliased) does not
    # hold: the trial-set read serves the same viewer every trial's `criterion_results`
    # under the same check and hides only the task's org, name and digest, as this does.
    board = _relabel(documents.get(stored.board_id, {}), names)
    # By key, not bare name: another org's visible task of the same name keeps it. A
    # case is any author's string, so only the board's case fields are replaced.
    for task in board.get("tasks", []):
        if task["task"] in names.values():
            task["name"], task["org"] = task["task"], None
        task["case"] = cases.get(task["case"], task["case"])
    _trim_hidden_sectors(board, set(names.values()))
    board.setdefault("stats", {})["regrades"] = status["regrades"]
    board["stats"]["judging"] = status["judging"]
    judged = documents.get(judge.board_id) if judge else None
    return {
        **{
            k: v
            for k, v in status.items()
            if k not in ("regrades", "judging", "building")
        },
        "board": board,
        "judge": _relabel(judged, names) if judged is not None else None,
    }


async def follow_owner(
    sessions: async_sessionmaker[AsyncSession],
    kind: str,
    owner_id: UUID,
    changes: Iterable[tuple[str, str, Iterable[str]]],
) -> None:
    """Recalculate the stored inputs a burst of scored trials touched on an owner's
    boards: per (family, digests) of *changes*, only the configurations holding a digest
    and only the cells of the families."""
    listed = list(changes)
    digests = frozenset(d for _, _, found in listed for d in found)
    if not digests:
        return
    async with sessions() as session:
        stored = await session.scalars(
            sa.select(AnalyzeBoardConfig.digests).where(
                AnalyzeBoardConfig.digests.overlap(sorted(digests))
            )
        )
        narrowing = digests.union(*stored)
    follow = Follow(
        digests=digests,
        families=frozenset((org, name) for org, name, _ in listed),
        narrowing=narrowing,
    )
    [owner] = [row for row in BOARD_OWNERS if row.kind == kind]
    await owner.follow(sessions, owner_id, follow)
