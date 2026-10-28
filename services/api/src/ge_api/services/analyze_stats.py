"""Analyze board documents per saved leaderboard group, recalculated when anything the
group covers changes, and stored for the page to read (see the analyze-board note)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupTask,
    Task,
    Trial,
    TrialGrade,
    TrialOutcome,
)
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
)
from ge_api.services import analyze_queries as q
from ge_api.services.analyze_statistics import (
    TrialValue,
    clean,
    group_statistics,
    judge_agreement,
    mean_interval,
)
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    community_scope,
    eligible_round_trials,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_groups import (
    read_groups,
    saved_groups,
    selected_families,
    visible_run_scope,
)
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    incomplete_rows,
    leaderboard_row,
    rank_rows,
    score_samples,
)
from ge_api.services.metric_registry import (
    REWARD_PREFIX,
    STORED_METRICS,
    MetricRow,
    metric_row,
)
from ge_api.services.observability import authorize_trial_set
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.score_projection import queue_board_retry
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import (
    group_entry,
    page_id_for,
    page_orders,
    viewer_reads_all,
)
from ge_api.services.visibility import (
    public_task_clause,
    trial_visible_to,
    visible_to,
)
from ge_core.harbor.reward_errors import JUDGE_KINDS
from ge_core.metering.payer import failure_class
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION
from ge_core.ports.identity import Principal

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
    session: AsyncSession, benchmark: CustomBenchmark, group: LeaderboardComparisonGroup
) -> set[Family] | None:
    """The families a saved group compares; None for a legacy group, which holds all."""
    if group.legacy:
        return None
    rows = (
        await session.execute(
            sa.select(Task).where(Task.task_id == sa.any_(uuid_array(group.task_ids)))
        )
    ).all()
    return set(selected_families(benchmark, group, list(rows)).values())


def _selection(
    items: Sequence[BenchmarkLeaderboardRow],
    incomplete: Sequence[BenchmarkLeaderboardRow],
) -> dict[str, Any]:
    """The configurations and trials leaderboard rows count, under short keys: a
    complete row's included attempts, and every attempt of an incomplete one."""
    configs, trials, trial_runs, complete, meta = [], [], [], [], []
    runs: set[UUID] = set()
    digests: dict[str, str] = {}
    tasks: set[UUID] = set()
    rows = [(row, True) for row in items] + [(row, False) for row in incomplete]
    for index, (row, finished) in enumerate(rows):
        key, cfg = f"c{index}", row.configuration
        meta.append(
            {
                "key": key,
                "id": row.configuration_id,
                "model": cfg.model_name,
                "provider": cfg.model_provider,
                "harness": cfg.harness,
                "harness_version": cfg.harness_version,
                "effort": cfg.reasoning_effort,
                "complete": finished,
                "rank": row.rank,
                "tasks": row.covered_tasks,
                "task_count": row.task_count,
            }
        )
        if finished:
            complete.append(key)
        for evidence in row.evidence:
            digests.setdefault(evidence.configuration_id or row.configuration_id, key)
            tasks.add(evidence.task_id)
            # Review finding (PR 1174, values from runs a viewer cannot see) does not
            # hold: a skipped attempt adds no value, and every attempt that adds one is
            # in `runs`, which the read checks against the viewer's own run scope.
            if finished and not evidence.included:
                continue
            configs.append(key)
            trials.append(str(evidence.trial_id))
            trial_runs.append([str(evidence.group_id), str(evidence.job_id)])
            runs.add(evidence.group_id)
    return {
        "configs": configs,
        "trials": trials,
        "trial_runs": trial_runs,
        "runs": sorted(runs),
        "complete": complete,
        "meta": meta,
        "digests": digests,
        "tasks": tasks,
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
            failed.c.config_digest, failed.c.trial_id, failed.c.round_pool, Trial.job_id
        )
        .join(TrialOutcome, TrialOutcome.trial_id == failed.c.trial_id)
        .join(Trial, Trial.trial_id == failed.c.trial_id)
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
        (chosen["digests"][digest], str(trial), [pool, str(job)])
        for digest, trial, pool, job in rows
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


async def _document(
    session: AsyncSession,
    source: BoardSource,
    items: Sequence[BenchmarkLeaderboardRow],
    incomplete: Sequence[BenchmarkLeaderboardRow],
    group: dict[str, Any],
) -> tuple[list[UUID], list[UUID], dict[str, Any]]:
    """One board's counted trials and runs, and its document from the stored rows its
    leaderboard rows count and their configurations' errored attempts."""
    chosen = _selection(items, incomplete)
    # The leaderboard samples only graded attempts; the outcome tables count failures.
    for key, trial, pool in await _failed_attempts(session, source, chosen):
        chosen["configs"].append(key)
        chosen["trials"].append(trial)
        chosen["trial_runs"].append(pool)
    trials = chosen["trials"]
    counted = list(zip(chosen["configs"], trials, chosen["trial_runs"], strict=True))
    # What Export writes for a run group: its trials, and on custom each one's run, job.
    for meta in chosen["meta"]:
        mine = [(trial, run) for key, trial, run in counted if key == meta["key"]]
        meta["trial_ids"] = [trial for trial, _ in mine]
        if source.runs:
            meta["trial_runs"] = dict(mine)
    # Only failed trials are classed, so a scored sibling in a failed job has none; one
    # with no job reason is the agent's (`failure_class`), as the failure rate counts.
    classes = {
        str(trial): failure_class(reason) if outcome == "failed" else None
        for trial, reason, outcome in await session.execute(
            sa.text(q.REASONS), {"trials": trials}
        )
    }
    params = {
        "configs": chosen["configs"],
        "trials": trials,
        "fclasses": [classes.get(t) for t in trials],
        "complete": chosen["complete"],
        "medians": [m.key for m in STORED_METRICS if m.config_aggregate == "median"],
        "lower": [m.key for m in STORED_METRICS if m.direction == "lower"],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
    }
    document: dict[str, Any] = {
        "group": group,
        "configurations": chosen["meta"],
        "metrics": [_described(m) for m in STORED_METRICS],
    }
    for name, sql in q.DESCRIPTIVE:
        result = await session.execute(sa.text(sql), params)
        document[name] = [dict(row._mapping) for row in result]
    for row in document["configs"]:
        # A t interval is of a mean, so a median-aggregated metric's value has none.
        median = row["key"] in params["medians"]
        interval = (
            (None, None) if median else mean_interval(row["mean"], row["sd"], row["n"])
        )
        row["ci_low"], row["ci_high"] = interval
    # The graders' own reward and criteria dimensions, described by their registry rows.
    # `judge:*` keys get no row on purpose (PR 1174 review): each case names its own
    # criteria, so a row apiece would offer every per-case criterion as a measure, and
    # the page already reads a `judge:` key as a higher-is-better fraction by prefix.
    named = {m.key for m in STORED_METRICS}
    document["metrics"] += [
        _described(row)
        for key in sorted({r["key"] for r in document["configs"]} - named)
        if (row := metric_row(key)) is not None
    ]
    values = [
        TrialValue(row.config, row.task, row.key, row.value, row.trial)
        for row in await session.execute(sa.text(q.TRIALS), params)
    ]
    document["tasks"] = [
        {"task": task, "org": org, "name": name, "case": case}
        for task, org, name, case in await session.execute(
            sa.text(q.TASKS), {"trials": trials}
        )
    ]
    ids = [c["key"] for c in chosen["meta"]]
    # Review finding (PR 1174, repeat pairs grow as R squared) stands without a cap:
    # none without a measured reason, and the largest stored cell holds 5 attempts.
    # Up to a second of numpy work per group: off the event loop, so requests move.
    stats = await asyncio.to_thread(group_statistics, values, ids, chosen["complete"])
    document["stats"] = stats
    runs = chosen["runs"] if source.runs else []
    return [UUID(t) for t in trials], runs, clean(document)


#: The benchmark columns that define its groups: the saved list, and the settings the
#: legacy group compares.
_DEFINITION = (
    "leaderboard_groups",
    "leaderboard_task_ids",
    "leaderboard_source_group_id",
    "leaderboard_ignore_task_versions",
)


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
    # A save holding this lock may have changed the groups or the legacy group's
    # settings since `benchmark` was read.
    stored = (
        await session.execute(
            sa.select(*(getattr(CustomBenchmark, c) for c in _DEFINITION)).where(
                CustomBenchmark.benchmark_id == benchmark.benchmark_id
            )
        )
    ).one()
    changed = [
        c
        for c, value in zip(_DEFINITION, stored, strict=True)
        if value != getattr(benchmark, c)
    ]
    if changed:
        await session.refresh(benchmark, changed)
    saved = next(
        (g for g in saved_groups(benchmark) if g.group_id == group.group_id), None
    )
    if saved is None:
        await _drop_partitions(session, benchmark, group.group_id, ())
        return
    group = saved

    async def page(partition_id: str | None) -> BenchmarkLeaderboardPage:
        """The whole group's leaderboard for one partition, calculated live."""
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
        await _drop_partitions(session, benchmark, group.group_id, ())
        return
    summary = await read_groups(session, benchmark, owner, summary_only=True)
    position = [g.group_id for g in saved_groups(benchmark)].index(group.group_id)
    source = BoardSource(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, owner),
        runs=True,
    )
    named = await _named_runs(session, benchmark, owner, group, pages)
    produced: list[str] = []
    for current in pages:
        trials, runs, document = await _document(
            session,
            source,
            current.items,
            current.incomplete,
            {
                "id": str(group.group_id),
                "name": group.name,
                "partition_id": current.partition_id or "",
                "revision": current.revision,
            },
        )
        # The leaderboard's own first partition, which a read naming none returns.
        document["group"]["default"] = current is first
        # The page carries every sample of a row, counted or not: all are covered.
        covered = sorted(
            {*trials}
            | {
                e.trial_id
                for row in (*current.items, *current.incomplete)
                for e in row.evidence
            }
        )
        tasks = {*group.task_ids, *await _trial_tasks(session, covered)}
        if group.legacy:
            tasks |= set(await _listed_task_ids(session, benchmark))
        partition = current.partition_id or ""
        run_ids = _page_runs(benchmark, group, runs)
        updating, stale = await scores_state(session, sorted(tasks))
        values = {
            "revision": current.revision,
            "trial_ids": trials,
            "page_trial_ids": covered,
            "run_group_ids": run_ids,
            "named_run_group_ids": sorted({*named, *run_ids}),
            "document": document,
            "page": json.loads(current.model_dump_json()),
            "task_ids": sorted(tasks),
            "page_id": page_id_for(
                benchmark.benchmark_id,
                group.group_id,
                partition,
                covered,
                run_ids,
                named,
                tasks,
            ),
            "group_position": position,
            "is_default": current is first,
            "page_orders": page_orders(current.items),
            "scores_updating": updating,
            "scores_stale": stale,
            "group_summary": group_entry(summary, group.group_id),
            "computed_at": sa.func.now(),
        }
        await session.execute(
            insert(AnalyzeGroupStats)
            .values(
                benchmark_id=benchmark.benchmark_id,
                group_id=group.group_id,
                partition_id=partition,
                **values,
            )
            .on_conflict_do_update(
                index_elements=["benchmark_id", "group_id", "partition_id"],
                set_=values,
            )
        )
        produced.append(partition)
    await _drop_partitions(session, benchmark, group.group_id, produced)
    # The upsert is Core SQL, so rows this session already loaded are now stale.
    for loaded in list(session.identity_map.values()):
        if isinstance(loaded, AnalyzeGroupStats):
            session.expire(loaded)
    await session.flush()


async def _drop_partitions(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    group_id: UUID,
    keep: Sequence[str],
) -> None:
    """Delete a group's stored partitions except those just refreshed."""
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id == group_id,
            AnalyzeGroupStats.partition_id.not_in(list(keep)),
        )
    )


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
        dimensions: dict[tuple[str, str], set[str]] = defaultdict(set)
        for cell in document["cells"]:
            task = cell["task"]
            if task not in cases or cell["mean"] is None:
                continue
            if cell["key"].startswith(REWARD_PREFIX):
                dimensions[(task, cases[task])].add(cell["key"][len(REWARD_PREFIX) :])
            elif cell["key"] == "reward":
                slot = (row[cell["config"]], task, cases[task])
                if slot not in best or cell["n"] > best[slot][0]:
                    best[slot] = (cell["n"], cell["mean"], index)
        recorded.append(dimensions)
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


async def _renumber_groups(session: AsyncSession, benchmark_id: UUID) -> None:
    """Drop the boards of groups no longer saved and number the rest in saved order."""
    # One row per benchmark: two groups' commits take turns, after any group lock.
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"analyze-judge:{benchmark_id}")
            )
        )
    )
    # Read after the lock, not from `benchmark`: a refresh that loaded it before a save
    # removed a group must not keep that group's board or pair its trials.
    listed = await session.scalar(
        sa.select(CustomBenchmark.leaderboard_groups).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    order = [
        g.group_id for g in saved_groups(CustomBenchmark(leaderboard_groups=listed))
    ]
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark_id,
            AnalyzeGroupStats.group_id.not_in(order),
        )
    )
    # One statement, so a save that only reorders or removes still numbers every row.
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(
            AnalyzeGroupStats.benchmark_id == benchmark_id,
            AnalyzeGroupStats.group_id.in_(order),
        )
        .values(
            group_position=sa.case(
                {group_id: index for index, group_id in enumerate(order)},
                value=AnalyzeGroupStats.group_id,
            )
        )
    )


async def _refresh_judge(session: AsyncSession, benchmark: CustomBenchmark) -> None:
    """Drop the boards of groups no longer saved and number the rest in saved order,
    then re-pair them: every two graders of a case."""
    await _renumber_groups(session, benchmark.benchmark_id)
    await session.execute(
        sa.delete(AnalyzeJudgeStats).where(
            AnalyzeJudgeStats.benchmark_id == benchmark.benchmark_id
        )
    )
    # In group and partition order: two boards tying on a cell's trials resolve alike.
    rows = list(
        await session.execute(
            sa.select(
                AnalyzeGroupStats.document,
                AnalyzeGroupStats.trial_ids,
                AnalyzeGroupStats.run_group_ids,
            )
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(AnalyzeGroupStats.group_id, AnalyzeGroupStats.partition_id)
        )
    )
    paired = await _judge_pairing(rows)
    if paired is None:
        return
    trials, runs, document = paired
    session.add(
        AnalyzeJudgeStats(
            benchmark_id=benchmark.benchmark_id,
            trial_ids=trials,
            run_group_ids=runs,
            document=document,
        )
    )
    await session.flush()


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


async def refresh_benchmark(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    families: set[Family] | None = None,
    group_ids: set[UUID] | None = None,
) -> None:
    """Recalculate the groups holding one of `families`, or named in `group_ids` (all
    when both are None), then drop removed groups' boards and re-pair the judge."""
    owner = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    if owner is None:
        return
    groups = sorted(saved_groups(benchmark), key=lambda g: g.group_id)
    for group in groups:
        if group_ids is not None and group.group_id not in group_ids:
            continue
        compared = await _group_families(session, benchmark, group)
        if families is None or compared is None or compared & families:
            await _refresh_group(session, benchmark, owner, group)
    await _refresh_judge(session, benchmark)


async def _members(session: AsyncSession, dataset_id: UUID) -> list[str]:
    """The ids of a public dataset's member tasks, the slots its rounds fill."""
    return [
        str(task)
        for task in await session.scalars(
            sa.select(CanonicalDatasetTask.task_id)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    ]


async def _community_rows(
    session: AsyncSession, dataset_id: UUID
) -> tuple[list[BenchmarkLeaderboardRow], list[BenchmarkLeaderboardRow]]:
    """A public dataset's community pool scored as one run group per configuration over
    every public round, as a custom leaderboard is: ranked rows, then the rest."""
    members = await _members(session, dataset_id)
    if not members:
        return [], []
    eligible = eligible_round_trials(
        community_scope(dataset_id), rank_samples=True, include_run_metrics=False
    )
    samples = (
        sa.select(
            eligible,
            Trial.task_digest,
            Trial.job_id,
            Trial.task_name,
            eligible.c.config_digest.label("config_key"),
            eligible.c.task_id.label("executed_task_id"),
            sa.cast(eligible.c.task_id, sa.Text).label("task_key"),
            sa.literal(0).label("match_order"),
        )
        .join(Trial, Trial.trial_id == eligible.c.trial_id)
        .cte("community_samples")
    )
    # Review (2026-10-27), no cap on run groups: the production copy's largest public
    # board has 9 and none reaches 20, and a cap here needs a measured reason first.
    scored = await score_samples(session, samples, members)
    # The community pool is no run: every attempt's round is the dataset's pool.
    rows = [
        leaderboard_row(key, configuration, members, round_group=dataset_id)
        for key, configuration in scored.items()
    ]
    return rank_rows(rows), incomplete_rows(rows)


async def refresh_dataset(session: AsyncSession, dataset_id: UUID) -> None:
    """Replace a public dataset's stored board and grader agreement with fresh ones from
    its community pool; a dataset no longer published keeps neither."""
    # Review (2026-10-27), rebuilding inside the scoring commit: on a production copy
    # the largest public board takes 5.5 s, and the largest custom one 6 s on this path
    # since #1175. Moving both out of the commit needs a background refresh loop.
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"analyze-dataset:{dataset_id}")
            )
        )
    )
    for table in (AnalyzeDatasetStats, AnalyzeDatasetJudgeStats):
        await session.execute(sa.delete(table).where(table.dataset_id == dataset_id))
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    if publication is None:
        return
    items, incomplete = await _community_rows(session, dataset_id)
    trials, runs, document = await _document(
        session,
        BoardSource(community_scope(dataset_id), runs=False),
        items,
        incomplete,
        {
            "id": str(dataset_id),
            "name": publication.name,
            "partition_id": "",
            "revision": publication.version,
            "default": True,
        },
    )
    session.add(
        AnalyzeDatasetStats(
            dataset_id=dataset_id,
            group_id=dataset_id,
            partition_id="",
            revision=publication.version,
            trial_ids=trials,
            run_group_ids=runs,
            document=document,
        )
    )
    paired = await _judge_pairing([(document, trials, runs)])
    if paired is not None:
        session.add(
            AnalyzeDatasetJudgeStats(
                dataset_id=dataset_id,
                trial_ids=paired[0],
                run_group_ids=paired[1],
                document=paired[2],
            )
        )
    await session.flush()


async def refresh_published_board(session: AsyncSession, dataset_id: UUID) -> None:
    """Store a newly published dataset's board in a savepoint, as a group save does: a
    failure keeps the publication and queues its members' families for a retry."""
    try:
        async with session.begin_nested():
            await refresh_dataset(session, dataset_id)
    except Exception as exc:
        families = await session.execute(
            sa.select(Task.org, Task.name)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
        )
        await queue_board_retry(session, {(org, name) for org, name in families}, exc)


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
    """Refresh each benchmark still holding a board stored before pages, once, each in
    its own commit; a failed one keeps its rows for the next start. Returns how many."""
    async with sessions() as session:
        pending = list(
            await session.scalars(
                sa.select(AnalyzeGroupStats.benchmark_id)
                .where(AnalyzeGroupStats.page_orders.is_(None))
                .distinct()
                .order_by(AnalyzeGroupStats.benchmark_id)
            )
        )
    done = 0
    for benchmark_id in pending:
        try:
            async with sessions() as session, session.begin():
                benchmark = await session.get(CustomBenchmark, benchmark_id)
                if benchmark is not None:
                    await refresh_benchmark(session, benchmark)
                    done += 1
        except Exception as exc:
            logger.warning(
                "stored page backfill failed benchmark=%s type=%s error=%s",
                benchmark_id,
                type(exc).__name__,
                exc,
            )
    return done


async def _listed_families(
    session: AsyncSession, benchmark: CustomBenchmark
) -> set[Family]:
    """The families of the benchmark's task list, which its legacy group compares."""
    rows = await session.execute(
        sa.select(Task.org, Task.name)
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
    )
    return {(org, name) for org, name in rows}


async def _saved_families(
    session: AsyncSession, benchmark: CustomBenchmark, group_ids: set[UUID]
) -> set[Family]:
    """Every family these saved groups compare; a legacy one compares the task list."""
    families: set[Family] = set()
    for group in saved_groups(benchmark):
        if group.group_id in group_ids:
            compared = await _group_families(session, benchmark, group)
            if compared is None:
                compared = await _listed_families(session, benchmark)
            families |= compared
    return families


async def refresh_saved_groups(
    session: AsyncSession, benchmark: CustomBenchmark, group_ids: set[UUID]
) -> None:
    """Recalculate these saved groups as a group save does, in a savepoint: a failure
    keeps the save, drops the groups' old pages and queues their families to retry."""
    try:
        async with session.begin_nested():
            await refresh_benchmark(session, benchmark, group_ids=group_ids)
    except Exception as exc:
        # The edited groups' old pages no longer match their definition: reads go live
        # until the retry stores fresh ones.
        for group_id in group_ids:
            await _drop_partitions(session, benchmark, group_id, ())
        # The rolled-back refresh took a removal or reorder with it: apply it again.
        await _renumber_groups(session, benchmark.benchmark_id)
        # A save that only removed a group changed none, so the retry is every remaining
        # group's: that refresh drops the removed board and re-pairs the judge.
        retry = group_ids or {g.group_id for g in saved_groups(benchmark)}
        # Review finding (PR 1260, a familyless group keeps no retry) does not hold:
        # production has no benchmark without tasks (2026-10-28), and adding the first
        # task refreshes the legacy group through refresh_member_boards.
        families = await _saved_families(session, benchmark, retry)
        await queue_board_retry(session, families, exc)


async def refresh_member_boards(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    changed: Mapping[UUID, Family] | None = None,
) -> None:
    """Recalculate the legacy group and each saved group naming a `changed` (added or
    dropped) member version or comparing its family, as the leaderboard resolves it."""
    changed = changed or {}
    families = set(changed.values())
    groups: set[UUID] = set()
    for group in saved_groups(benchmark):
        if (
            group.legacy
            or changed.keys() & set(group.task_ids)
            or (
                families
                and families
                & (await _group_families(session, benchmark, group) or set())
            )
        ):
            groups.add(group.group_id)
    if groups:
        await refresh_saved_groups(session, benchmark, groups)


@dataclass(frozen=True, slots=True)
class BoardOwner:
    """One kind of stored board: the owners holding a task family (custom benchmarks or
    public datasets) with the families each holds, and how one owner recalculates."""

    holdings: Callable[
        [AsyncSession, Iterable[Family], UUID | None],
        Awaitable[dict[UUID, set[Family]]],
    ]
    refresh: Callable[[AsyncSession, UUID, set[Family]], Awaitable[None]]


async def _refresh_benchmark_boards(
    session: AsyncSession, benchmark_id: UUID, families: set[Family]
) -> None:
    """Recalculate a custom benchmark's groups holding one of these families."""
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    if benchmark is not None:
        await refresh_benchmark(session, benchmark, families)


async def _refresh_dataset_board(
    session: AsyncSession, dataset_id: UUID, families: set[Family]
) -> None:
    """Recalculate a public dataset's one board, whichever member family changed."""
    await refresh_dataset(session, dataset_id)


#: Every kind of stored board, refreshed in this order; a new kind is one row here.
BOARD_OWNERS = (
    BoardOwner(_holdings, _refresh_benchmark_boards),
    BoardOwner(_dataset_holdings, _refresh_dataset_board),
)


async def refresh_families(
    session: AsyncSession,
    families: Iterable[Family],
    *,
    board_owner_id: UUID | None = None,
) -> None:
    """Recalculate every stored board holding one of these families (only the named
    owner's), each owner in a savepoint: one that fails queues only its families."""
    changed = set(families)
    for kind in BOARD_OWNERS:
        held_by = await kind.holdings(session, changed, board_owner_id)
        for board_owner, held in held_by.items():
            try:
                async with session.begin_nested():
                    await kind.refresh(session, board_owner, changed)
            except Exception as exc:
                await queue_board_retry(session, held, exc)


async def board_owners_for(
    sessions: async_sessionmaker[AsyncSession], families: Iterable[Family]
) -> list[UUID]:
    """Every board owner these families feed, of every kind, so a batch commits each
    one's boards apart."""
    changed = set(families)
    async with sessions() as session:
        return [
            board_owner
            for kind in BOARD_OWNERS
            for board_owner in await kind.holdings(session, changed, None)
        ]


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


async def read_group_stats(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID,
    partition_id: str | None,
) -> dict[str, Any]:
    """The stored board document and judge pairing for one group partition; a viewer
    who cannot read every trial or run either covers is refused, and a covered task the
    viewer cannot see is named by an alias only."""
    # A row can outlive its group when a refresh fails after the save removed it.
    if group_id not in {g.group_id for g in saved_groups(benchmark)}:
        raise AnalyzeStatsUnavailable("no statistics stored for this group yet")
    query = sa.select(AnalyzeGroupStats).where(
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.group_id == group_id,
    )
    if partition_id:
        query = query.where(AnalyzeGroupStats.partition_id == partition_id)
    rows = list(await session.scalars(query.order_by(AnalyzeGroupStats.partition_id)))
    if not rows:
        raise AnalyzeStatsUnavailable("no statistics stored for this group yet")
    stored = next((r for r in rows if r.document["group"].get("default")), rows[0])
    # Review finding (PR 1174, two reads can pair an older board with a newer judge) is
    # an edge case: both rows are complete, the checks below cover exactly the two
    # served, and the page draws them apart; the next read, polled while scores
    # update, agrees.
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
    return await _served(session, principal, stored, judge, compared)


async def read_dataset_stats(
    session: AsyncSession, principal: Principal, dataset_id: UUID
) -> dict[str, Any]:
    """A public dataset's stored board and judge pairing; a viewer who cannot read
    every trial either covers is refused, and a hidden covered task is aliased."""
    stored = await session.get(AnalyzeDatasetStats, (dataset_id, dataset_id, ""))
    if stored is None:
        raise AnalyzeStatsUnavailable("no statistics stored for this dataset yet")
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset_id)
    # The community pool leaves out owner-only trials and jobs and stores no run, so the
    # trial-set check is the whole rule.
    await authorize_trial_set(
        session,
        principal,
        frozenset(stored.trial_ids) | frozenset(judge.trial_ids if judge else ()),
    )
    # The flags cover the public members, as the public leaderboard's status does.
    members = (
        sa.select(CanonicalDatasetTask.task_id)
        .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
        .where(CanonicalDatasetTask.dataset_id == dataset_id, public_task_clause())
    )
    return await _served(session, principal, stored, judge, members)


async def _served(
    session: AsyncSession,
    principal: Principal,
    stored: AnalyzeGroupStats | AnalyzeDatasetStats,
    judge: AnalyzeJudgeStats | AnalyzeDatasetJudgeStats | None,
    compared: sa.Select[Any],
) -> dict[str, Any]:
    """A checked board as its viewer reads it: scores flags over the covered trials'
    tasks and `compared`, hidden tasks aliased, and this viewer's regrade counts."""
    covered = [*stored.trial_ids, *(judge.trial_ids if judge else ())]
    task_ids = await session.scalars(
        sa.select(Trial.task_id)
        .where(Trial.trial_id == sa.any_(uuid_array(covered)))
        .union(compared)
    )
    updating, stale = await scores_state(
        session, [t for t in task_ids if t is not None]
    )
    names, cases = await _hidden_tasks(session, principal, covered)
    # Review finding (hidden tasks' `judge:<criterion>` keys stay unaliased) does not
    # hold: the trial-set read serves the same viewer every trial's `criterion_results`
    # under the same check and hides only the task's org, name and digest, as this does.
    board = _relabel(stored.document, names)
    # By key, not bare name: another org's visible task of the same name keeps it. A
    # case is any author's string, so only the board's case fields are replaced.
    for task in board["tasks"]:
        if task["task"] in names.values():
            task["name"], task["org"] = task["task"], None
        task["case"] = cases.get(task["case"], task["case"])
    # Per viewer, so the count reveals no grade from a job this viewer cannot read.
    board["stats"]["regrades"] = await _regrades(session, principal, stored.trial_ids)
    return {
        "computed_at": stored.computed_at.isoformat(),
        "scores_updating": updating,
        "scores_stale": stale,
        "board": board,
        "judge": _relabel(judge.document, names) if judge else None,
    }
