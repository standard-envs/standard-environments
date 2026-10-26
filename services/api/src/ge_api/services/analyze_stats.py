"""Analyze board documents per saved leaderboard group, recalculated when anything the
group covers changes, and stored for the page to read (see the analyze-board note)."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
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
from ge_api.schemas import BenchmarkLeaderboardPage, LeaderboardComparisonGroup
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
from ge_api.services.dataset_leaderboard import eligible_round_trials
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_groups import (
    saved_groups,
    selected_families,
    visible_run_scope,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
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
from ge_api.services.visibility import trial_visible_to, visible_to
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


async def _benchmarks(
    session: AsyncSession, families: Iterable[Family], benchmark_id: UUID | None = None
) -> list[tuple[CustomBenchmark, set[Family]]]:
    """Each benchmark holding one of these families with the ones it holds, only
    *benchmark_id* when named, so a pass over many benchmarks reads each once."""
    held = await _holdings(session, families, benchmark_id)
    if not held:
        return []
    rows = await session.scalars(
        sa.select(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id.in_(held))
        .order_by(CustomBenchmark.benchmark_id)
    )
    return [(benchmark, held[benchmark.benchmark_id]) for benchmark in rows]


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


def _selection(page: BenchmarkLeaderboardPage) -> dict[str, Any]:
    """The configurations and trials a leaderboard page counts, under short keys: a
    complete row's included attempts, and every attempt of an incomplete one."""
    configs, trials, complete, meta = [], [], [], []
    runs: set[UUID] = set()
    digests: dict[str, str] = {}
    tasks: set[UUID] = set()
    rows = [(row, True) for row in page.items] + [
        (row, False) for row in page.incomplete
    ]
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
            runs.add(evidence.group_id)
    return {
        "configs": configs,
        "trials": trials,
        "runs": sorted(runs),
        "complete": complete,
        "meta": meta,
        "digests": digests,
        "tasks": tasks,
    }


async def _failed_attempts(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    owner: Principal,
    chosen: dict[str, Any],
) -> list[tuple[str, str]]:
    """The errored attempts the run scores count, as (key, trial id), of the counted
    configurations in the runs and on the task versions their samples come from."""
    if not chosen["digests"] or not chosen["runs"]:
        return []
    failed = eligible_round_trials(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, owner),
        ungraded=True,
        include_run_metrics=False,
    )
    # The versions the samples ran: the leaderboard already left out every other one.
    # Errors only: a failed job's scored sibling, which it also left out, is none.
    rows = await session.execute(
        sa.select(failed.c.config_digest, failed.c.trial_id)
        .join(TrialOutcome, TrialOutcome.trial_id == failed.c.trial_id)
        .where(
            failed.c.config_digest.in_(list(chosen["digests"])),
            failed.c.round_pool.in_([str(run) for run in chosen["runs"]]),
            failed.c.task_id == sa.any_(uuid_array(list(chosen["tasks"]))),
            TrialOutcome.outcome_class.in_(("failed", "void")),
        )
        .order_by(failed.c.trial_id)
    )
    return [(chosen["digests"][digest], str(trial)) for digest, trial in rows]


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
    page: BenchmarkLeaderboardPage,
    group: LeaderboardComparisonGroup,
    benchmark: CustomBenchmark,
    owner: Principal,
) -> tuple[list[UUID], list[UUID], dict[str, Any]]:
    """One partition's counted trials and runs, and its board document from the stored
    rows its leaderboard counts and their configurations' errored attempts."""
    chosen = _selection(page)
    # The leaderboard samples only graded attempts; the outcome tables count failures.
    for key, trial in await _failed_attempts(session, benchmark, owner, chosen):
        chosen["configs"].append(key)
        chosen["trials"].append(trial)
    trials = chosen["trials"]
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
        "group": {
            "id": str(group.group_id),
            "name": group.name,
            "partition_id": page.partition_id or "",
            "revision": page.revision,
        },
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
    return [UUID(t) for t in trials], chosen["runs"], clean(document)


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
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id == group.group_id,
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
    stale = [
        c
        for c, value in zip(_DEFINITION, stored, strict=True)
        if value != getattr(benchmark, c)
    ]
    if stale:
        await session.refresh(benchmark, stale)
    saved = next(
        (g for g in saved_groups(benchmark) if g.group_id == group.group_id), None
    )
    if saved is None:
        return
    group = saved

    async def page(partition_id: str | None) -> BenchmarkLeaderboardPage:
        """The whole group's leaderboard for one partition, usage left out."""
        return await benchmark_leaderboard(
            session,
            benchmark,
            owner,
            revision=None,
            group_id=group.group_id,
            partition_id=partition_id,
            limit=ALL_ROWS,
            offset=0,
            include_usage=False,
        )

    try:
        first = await page(None)
        pages = [first] + [
            await page(p.partition_id)
            for p in first.partitions
            if p.partition_id != first.partition_id
        ]
    except BenchmarkRevisionNotFound:
        return
    for current in pages:
        trials, runs, document = await _document(
            session, current, group, benchmark, owner
        )
        # The leaderboard's own first partition, which a read naming none returns.
        document["group"]["default"] = current is first
        session.add(
            AnalyzeGroupStats(
                benchmark_id=benchmark.benchmark_id,
                group_id=group.group_id,
                partition_id=current.partition_id or "",
                revision=current.revision,
                trial_ids=trials,
                run_group_ids=runs,
                document=document,
            )
        )
    await session.flush()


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


async def _refresh_judge(session: AsyncSession, benchmark: CustomBenchmark) -> None:
    """Drop the boards of groups no longer saved, then re-pair the rest: every two
    graders of a case."""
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
    listed = await session.scalar(
        sa.select(CustomBenchmark.leaderboard_groups).where(
            CustomBenchmark.benchmark_id == benchmark.benchmark_id
        )
    )
    current = {
        g.group_id for g in saved_groups(CustomBenchmark(leaderboard_groups=listed))
    }
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id.not_in(current),
        )
    )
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
    values, used = _judge_values([document for document, *_ in rows])
    if not values:
        return
    # Only boards the pairing reads, so one it never reads refuses none of its readers.
    drawn = [rows[index] for index in sorted(used)]
    session.add(
        AnalyzeJudgeStats(
            benchmark_id=benchmark.benchmark_id,
            trial_ids=sorted({t for _, trials, _ in drawn for t in trials}),
            run_group_ids=sorted({r for *_, runs in drawn for r in runs}),
            document=await asyncio.to_thread(judge_agreement, values),
        )
    )
    await session.flush()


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
    keeps the save and queues the groups' families for the scorer to retry."""
    try:
        async with session.begin_nested():
            await refresh_benchmark(session, benchmark, group_ids=group_ids)
    except Exception as exc:
        # A save that only removed a group changed none, so the retry is every remaining
        # group's: that refresh drops the removed board and re-pairs the judge.
        retry = group_ids or {g.group_id for g in saved_groups(benchmark)}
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


async def refresh_families(
    session: AsyncSession,
    families: Iterable[Family],
    *,
    benchmark_id: UUID | None = None,
) -> None:
    """Recalculate every stored group holding one of these families (in one benchmark,
    when named), each in its own savepoint: one that fails queues only its families."""
    changed = set(families)
    for benchmark, held in await _benchmarks(session, changed, benchmark_id):
        try:
            async with session.begin_nested():
                await refresh_benchmark(session, benchmark, changed)
        except Exception as exc:
            await queue_board_retry(session, held, exc)


async def benchmarks_for(
    sessions: async_sessionmaker[AsyncSession], families: Iterable[Family]
) -> list[UUID]:
    """The benchmarks these families feed, so a batch commits each one apart."""
    async with sessions() as session:
        return list(await _holdings(session, families))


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
    # The existing trial-set rule: one trial the viewer cannot read refuses the set.
    # Review finding (PR 1174, this refusal skips the router's 404) does not hold: it
    # raises HTTPException(404, "Trials unavailable") itself, the run rule's body.
    await authorize_trial_set(
        session,
        principal,
        frozenset(stored.trial_ids) | frozenset(judge.trial_ids if judge else ()),
    )
    # The leaderboard's run rule too: a run with one private job is owner-only, and its
    # other jobs' trials pass the trial-set check.
    runs = {*stored.run_group_ids, *(judge.run_group_ids if judge else ())}
    visible = set(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                *visible_run_scope(benchmark, principal),
                RunGroup.group_id == sa.any_(uuid_array(list(runs))),
            )
        )
    )
    if runs - visible:
        raise AnalyzeStatsUnavailable("Trials unavailable")
    # A board covering no trial is still served: it then holds only the group's name and
    # revision, which the groups summary already gives every reader of the benchmark.
    # The flags cover the judge's trials and every task the group compares, trial or
    # not, as the leaderboard's flags cover its member tasks.
    covered = [*stored.trial_ids, *(judge.trial_ids if judge else ())]
    families = sorted(await _saved_families(session, benchmark, {group_id}))
    task_ids = await session.scalars(
        sa.select(Trial.task_id)
        .where(Trial.trial_id == sa.any_(uuid_array(covered)))
        .union(
            sa.select(Task.task_id).where(sa.tuple_(Task.org, Task.name).in_(families))
        )
    )
    updating, stale = await scores_state(
        session, [t for t in task_ids if t is not None]
    )
    names, cases = await _hidden_tasks(
        session, principal, [*stored.trial_ids, *(judge.trial_ids if judge else ())]
    )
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
