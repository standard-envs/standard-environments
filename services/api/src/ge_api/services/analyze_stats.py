"""Analyze board documents per saved leaderboard group, recalculated when anything the
group covers changes, and stored for the page to read (see the analyze-board note)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from heapq import nsmallest
from math import fsum
from statistics import fmean, median, stdev
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH, array, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from ge_api.db.background import retry_beside
from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.read_each import reading
from ge_api.db.tables import (
    AnalyzeBoardCell,
    AnalyzeBoardConfig,
    AnalyzeBoardGrant,
    AnalyzeBoardKey,
    AnalyzeBoardPart,
    AnalyzeBoardState,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    AnalyzeReaderGroupStats,
    AnalyzeReaderModelStats,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardGroup,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    PublicAnalyzeAsk,
    PublicAnalyzeBoard,
    PublicAnalyzeState,
    RunGroup,
    RunGroupTask,
    StoredBenchmarkRoundRow,
    StoredBenchmarkRounds,
    StoredDatasetRoundRow,
    StoredDatasetRounds,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
    TrialReward,
    TrialTeamMember,
)
from ge_api.db.tables.analyze_stats import ReaderPage, StoredBoard, StoredPage
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
)
from ge_api.services import analyze_queries as q
from ge_api.services import dataset_groups
from ge_api.services.agent_receipts import replaced_attempts
from ge_api.services.analyze_cells import (
    BoardInputs,
    board_inputs,
    config_keys,
    prune_inputs,
    public_keys,
    read_cells,
    store_inputs,
)
from ge_api.services.analyze_invented_claims import board_invented_claims
from ge_api.services.analyze_judging import (
    board_judging,
    scored_grades,
    visible_grades,
)
from ge_api.services.analyze_new_trials import new_trials
from ge_api.services.analyze_parts import (
    BOARD_PART,
    COVERED,
    DATA,
    DEFINITION,
    FIRST_VIEW,
    HELD,
    MARK,
    OWED,
    SCORE,
    SCORED,
    TEAM_APART,
    TEAM_ROLES_PART,
    TEAM_SEATS_PART,
    CountedBy,
    assemble_text,
    built_boards,
    clear_mark,
    document_parts,
    hold_mark,
    holding,
    lock_marks,
    mark_boards,
    marks_of,
    read_digests,
    read_documents,
    read_documents_digested,
    read_groups,
    read_texts,
    scored_changes,
    store_parts,
    view_parts_digest,
)
from ge_api.services.analyze_rebuild import RebuildPass, request_rebuilds
from ge_api.services.analyze_relaunches import (
    Launch,
    as_open,
    launched_again,
    launches,
    run_access,
)
from ge_api.services.analyze_sectors import board_sectors, labels_query
from ge_api.services.analyze_statistics import (
    TrialValue,
    clean,
    compared_set,
    group_statistics,
    judge_agreement,
    mean_interval,
)
from ge_api.services.analyze_team import (
    MAX_MATCH_CONFIGS,
    build_team_sections,
    extract_team_option,
    select_seat_task_budget,
)
from ge_api.services.benchmark_access import shared_group
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.custom_benchmark_run_scores import (
    StoredRoundsWrite,
    private_group_scope,
    rounds_for_store,
    stored_rounds_behind,
)
from ge_api.services.dataset_groups import (
    AUTOMATIC_GROUP_KEY,
    automatic_group_id,
    readable_group,
    score_saved_group,
)
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    attempted_datasets,
    community_scope,
    creator_scope,
    eligible_round_trials,
    numbered_stored_trials,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.group_owners import benchmark_owner, benchmarks_hold
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_evidence_parts import (
    restore_evidence,
    split_evidence,
    store_evidence,
)
from ge_api.services.leaderboard_groups import (
    OUTSIDE,
    attempted_benchmarks,
    benchmark_member_families,
    group_rows,
    merged_field_label,
    outside_exclusions,
    saved_definitions,
    saved_groups,
    selected_families,
    selected_family_rows,
    visible_run_scope,
    without_removed_members,
)
from ge_api.services.leaderboard_groups import (
    read_groups as read_saved_groups,
)
from ge_api.services.leaderboard_model_refresh import (
    SetupBuildSnapshot,
    lock_and_verify_setup,
    mark_model_group_settings,
    mark_model_settings_of,
    mark_setups,
    marked_model_group_owners,
    rebuild_model_group_settings,
)
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
)
from ge_api.services.leaderboard_workflows import (
    WORKFLOW_ENRICHED,
    scored_step_candidate,
)
from ge_api.services.leaderboard_workflows import row_group as _row_group
from ge_api.services.leaderboard_workflows import row_id as _row_id
from ge_api.services.lock_order import lock_owners
from ge_api.services.metric_registry import (
    MEDIAN_KEYS,
    REWARD_PREFIX,
    STORED_METRICS,
    USAGE_KEYS,
    MetricRow,
    metric_row,
)
from ge_api.services.model_setup_tables import SETUP_KINDS, lock_setup, setup_kind
from ge_api.services.observability import authorize_trial_set, trial_set_readable
from ge_api.services.pass_timing import (
    DRAIN_BOARD_TIMING,
    drain_board_lap,
    pass_count,
    pass_lap,
    pass_marks,
)

# Review (this import closes a cycle through the retry scheduler) does not hold: the
# scheduler loads the score projection, which loads neither this module nor it.
from ge_api.services.run_group_reruns import run_going_on
from ge_api.services.run_visibility import (
    EVIDENCE_KEY,
    MEMBER_KEY,
    counted_trials,
    viewer_run_keys,
)
from ge_api.services.score_state import scores_state
from ge_api.services.stored_dataset_rounds import (
    WORKFLOWS,
    _lock_header,
    create_dataset_headers,
    dataset_rounds_for_store,
    refresh_task_modes,
    write_dataset_rounds,
)
from ge_api.services.stored_leaderboard import (
    group_entry,
    page_id_for,
    page_orders,
    viewer_reads_all,
    viewer_sees_every_task,
)
from ge_api.services.task_access import (
    benchmark_member_tasks_query,
    is_live_public,
    normalize_public_task_ids,
    public_benchmark,
    public_task,
)
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.services.trace_tool_metrics import tool_class
from ge_api.services.visibility import public_history, public_task_clause, visible_to
from ge_api.services.worker_wakes import LIVE_CHANNEL
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

logger = logging.getLogger(__name__)

#: Every row of a group: the statistics cover the whole group, not one page of it.
ALL_ROWS = 2**31 - 1
Family = tuple[str, str]


class AnalyzeStatsUnavailable(Exception):
    """No statistics are stored for this group yet."""


class AnalyzeSetupTrialsUnavailable(AnalyzeStatsUnavailable):
    """The viewer can read the stored setup but cannot read all the trials it covers."""


@dataclass(frozen=True, slots=True)
class BoardSource:
    """What differs between a custom group's board and a public dataset's: its scope,
    round-pool kind, counted-trial predicate, and visible listed tasks."""

    scope: RoundScope
    #: A custom pool is one run, which the read checks; the community pool is shared.
    runs: bool
    #: The trials its builder counts (`counted_trials`): only their runs hold it.
    counted: sa.ColumnElement[bool]
    #: Visible task versions listed by the benchmark or dataset for sector labels.
    listed: sa.Select[tuple[UUID]] | None = None
    #: The runs a saved group's run list and partition admit; None for every run in
    #: scope. A run none of whose attempts is counted joins only from these.
    admitted_runs: frozenset[str] | None = None


def _benchmark_listed_tasks(
    benchmark: CustomBenchmark, viewer: Principal
) -> sa.Select[tuple[UUID]]:
    """Visible task versions currently listed by *benchmark*."""
    return (
        sa.select(Task.task_id)
        .join(
            CustomBenchmarkTask,
            sa.and_(
                CustomBenchmarkTask.task_id == Task.task_id,
                CustomBenchmarkTask.task_digest == Task.digest,
            ),
        )
        .where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            public_task() if is_live_public(benchmark) else visible_to(viewer),
        )
    )


def _dataset_listed_tasks(
    dataset_id: UUID, viewer: Principal | None
) -> sa.Select[tuple[UUID]]:
    """Visible task versions currently listed by canonical dataset *dataset_id*."""
    return (
        sa.select(Task.task_id)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            public_task_clause() if viewer is None else visible_to(viewer),
        )
    )


def _family_in(keys: Sequence[Family]) -> sa.ColumnElement[bool]:
    """Match `(Task.org, Task.name)` against *keys* via paired array binds."""
    return in_arrays(
        (Task.org, Task.name),
        text_array(org for org, _ in keys),
        text_array(name for _, name in keys),
    )


def _compared_tasks(families: Iterable[Family]) -> sa.Select[tuple[UUID]]:
    """Task ids in *families*, bound once as JSONB so large groups avoid tuple-IN."""
    family_rows = selected_family_rows({family: "" for family in sorted(set(families))})
    return sa.select(Task.task_id).join(
        family_rows,
        sa.and_(Task.org == family_rows.c.org, Task.name == family_rows.c.name),
    )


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
        .where(_family_in(keys))
    )
    run = (
        sa.select(RunGroup.custom_benchmark_id, Task.org, Task.name)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .where(
            _family_in(keys),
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
    rows = await _group_tasks(session, [group])
    return _saved_compared(saved_definitions(stored), group, rows)


async def _group_tasks(
    session: AsyncSession, groups: Iterable[LeaderboardComparisonGroup]
) -> list[Any]:
    """The task rows every one of these saved groups lists, in one read."""
    ids = sorted({task for group in groups for task in group.task_ids})
    if not ids:
        return []
    found = sa.select(Task).where(Task.task_id == sa.any_(uuid_array(ids)))
    return list((await session.execute(found)).all())


def _saved_compared(
    definitions: Mapping[str, dict[str, Any]],
    group: LeaderboardComparisonGroup,
    rows: list[Any],
) -> set[Family] | None:
    """The families a saved group compares among task *rows* holding its tasks; None
    for a legacy group, which holds all."""
    if group.legacy:
        return None
    return set(selected_families(definitions, group, rows).values())


def _groups_compared(
    stored: Mapping[UUID, list[dict[str, Any]]],
    saved: Mapping[UUID, list[LeaderboardComparisonGroup]],
    rows: list[Any],
) -> dict[tuple[UUID, UUID], set[Family] | None]:
    """Each holder's saved groups' compared families, each group given only its own
    task *rows* and stored definition, so the work grows with groups plus rows."""
    by_task = {row[0].task_id: row for row in rows}
    definitions = {owner: saved_definitions(found) for owner, found in stored.items()}
    return {
        (owner, group.group_id): _saved_compared(
            definitions[owner], group, group_rows(group, by_task)
        )
        for owner, groups in saved.items()
        for group in groups
    }


async def _compared_task_ids(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    stored: list[dict[str, Any]],
    group: LeaderboardComparisonGroup,
) -> list[UUID]:
    """A saved group's task ids without those whose family left the benchmark, which
    is what its leaderboard compares (`without_removed_members`)."""
    if group.legacy:
        return await normalize_public_task_ids(session, benchmark, group.task_ids)
    rows = await _group_tasks(session, [group])
    members = await benchmark_member_families(session, benchmark)
    chosen = selected_families(saved_definitions(stored), group, rows)
    kept = without_removed_members(group, chosen, members).task_ids
    return await normalize_public_task_ids(session, benchmark, kept, families=chosen)


def _admitted(
    sampled: set[tuple[UUID, int | None]], window: tuple[int, int] | None
) -> set[tuple[UUID, int | None]]:
    """The sampled (task, version) pairs a complete row admits: a model group's window,
    else every sampled pair (None version admits any version of that task)."""
    # Review note (Standard known-version narrowing): Saved Standard and Dataset narrow
    # failures to board-wide included (task, version) pairs, while private Legacy
    # Standard drops `executed_version` (custom_benchmark_leaderboard.py:305) and stays
    # versionless via `(task, None)` without widening Model windows.
    if window is None:
        return set(sampled)
    return {
        (task, version)
        for task, version in sampled
        if version is None or window[0] <= version <= window[1]
    }


def _included_labels(
    row: BenchmarkLeaderboardRow, included_digests: set[str]
) -> tuple[str, str | None, str | None]:
    """Authoritative (harness, harness_version, effort_label) for included digests,
    reusing `merged_field_label` and build-only `included_effort_label`."""
    cfg = row.configuration
    effort_label = (
        row.included_effort_label
        if row.included_effort_label is not None
        else cfg.effective_reasoning_effort
    )
    originals = [
        item
        for item in row.original_configurations
        if item.get("configuration_id") in included_digests
    ]
    if not originals:
        return cfg.harness, cfg.harness_version, effort_label
    return (
        merged_field_label(originals, "harness") or "",
        merged_field_label(originals, "harness_version"),
        effort_label,
    )


def _selection(
    items: Sequence[BenchmarkLeaderboardRow],
    windows: Mapping[UUID, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Included complete-round trials of complete rows under short keys; incomplete
    rows stay on the leaderboard page and never enter Analyze (STA-867)."""
    configs, trials, trial_runs, complete, meta = [], [], [], [], []
    row_ids: dict[str, str] = {}
    team_options: dict[str, dict[str, Any]] = {}
    match_candidates: dict[str, BenchmarkLeaderboardRow] = {}
    runs: set[UUID] = set()
    row_runs: dict[str, set[str]] = {}
    digests: dict[str, list[str]] = {}
    tasks: set[UUID] = set()
    # Board-wide complete-round sampled pairs; overlapping complete model windows still
    # admit versions sampled by a complete sibling (`analyze-board.md`).
    sampled: set[tuple[UUID, int | None]] = set()
    compares: dict[str, UUID | None] = {}
    complete_items = [row for row in items if row.completed_rounds]
    keys = config_keys([_row_id(row) for row in complete_items])
    for row in complete_items:
        key, cfg = keys[_row_id(row)], row.configuration
        row_ids[key] = _row_id(row)
        included_digests = {
            evidence.configuration_id or row.configuration_id
            for evidence in row.evidence
            if evidence.included
        }
        if (team_opt := extract_team_option(row, included_digests)) is not None:
            team_options[key] = team_opt
            if team_opt["seats"]:
                match_candidates[key] = row
        harness, harness_version, effort_label = _included_labels(row, included_digests)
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
                "harness": harness,
                "harness_version": harness_version,
                "effort": cfg.reasoning_effort,
                # What the board prints; `effort` stays the request it matches on.
                "effort_label": effort_label,
                "complete": True,
                "compared": True,
                "rank": row.rank,
                "tasks": row.covered_tasks,
                "task_count": row.task_count,
            }
        )
        complete.append(key)
        compares[key] = _row_group(row)
        mine_runs = row_runs.setdefault(key, set())
        for evidence in row.evidence:
            if not evidence.included:
                continue
            # Two complete model groups may admit one digest: each counts its errors.
            owners = digests.setdefault(
                evidence.configuration_id or row.configuration_id, []
            )
            if key not in owners:
                owners.append(key)
            tasks.add(evidence.task_id)
            sampled.add((evidence.task_id, evidence.task_version))
            configs.append(key)
            trials.append(str(evidence.trial_id))
            trial_runs.append([str(evidence.group_id), str(evidence.job_id)])
            runs.add(evidence.group_id)
            mine_runs.add(str(evidence.group_id))
    for key in nsmallest(MAX_MATCH_CONFIGS, match_candidates):
        cfg = match_candidates[key].configuration
        team_options[key]["configuration"] = cfg.model_dump(
            mode="json", exclude={"digest"}
        )
    return {
        "configs": configs,
        "trials": trials,
        "trial_runs": trial_runs,
        "runs": sorted(runs),
        "row_runs": row_runs,
        "complete": complete,
        "meta": meta,
        "row_ids": row_ids,
        "team_options": team_options,
        "digests": digests,
        "tasks": tasks,
        "versions": {
            key: _admitted(sampled, (windows or {}).get(group) if group else None)
            for key, group in compares.items()
        },
    }


async def _failed_attempts(
    session: AsyncSession, source: BoardSource, chosen: dict[str, Any]
) -> list[tuple[str, str, list[str]]]:
    """Errored attempts as (key, trial, [round pool, job]) for complete configurations
    in admitted sampled task versions, from every run *source* admits."""
    if not chosen["digests"] or not chosen["runs"] or not chosen["tasks"]:
        return []
    if source.runs:
        failed = eligible_round_trials(
            source.scope, ungraded=True, include_run_metrics=False
        )
    else:
        # One digest's owners admit its rows so another digest never wins a rank.
        admitted = {
            (digest, task, version)
            for digest, keys in chosen["digests"].items()
            for key in keys
            for task, version in chosen["versions"][key]
        }
        if not admitted:
            return []
        versioned = sorted(
            (digest, task, version)
            for digest, task, version in admitted
            if version is not None
        )
        versionless = sorted(
            (digest, task) for digest, task, version in admitted if version is None
        )
        raw = numbered_stored_trials(source.scope, ungraded=True)
        clauses: list[sa.ColumnElement[bool]] = []
        # Review note (PR #4026 r1, admit by run_family version) shown invalid: Dataset
        # evidence admits on executed `Task.version` (leaderboard_groups.py:320,
        # leaderboard_model_groups.py:830); `numbered.c.task_version` only ranks reps.
        if versioned:
            clauses.append(
                in_arrays(
                    (raw.c.config_digest, raw.c.task_id, Task.version),
                    text_array(digest for digest, _, _ in versioned),
                    uuid_array(task for _, task, _ in versioned),
                    sa.literal(
                        [version for _, _, version in versioned],
                        sa.ARRAY(sa.Integer),
                    ),
                )
            )
        if versionless:
            clauses.append(
                in_arrays(
                    (raw.c.config_digest, raw.c.task_id),
                    text_array(digest for digest, _ in versionless),
                    uuid_array(task for _, task in versionless),
                )
            )
        filtered = (
            sa.select(raw)
            .join(Trial, Trial.trial_id == raw.c.trial_id)
            .outerjoin(Task, Task.task_id == Trial.task_id)
            .where(sa.or_(*clauses))
            .cte("admitted_ungraded_trials")
        )
        failed = eligible_round_trials(
            source.scope, ungraded=True, include_run_metrics=False, numbered=filtered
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
    if source.admitted_runs is not None:
        query = query.where(
            failed.c.round_pool.in_(
                sorted({*map(str, chosen["runs"]), *source.admitted_runs})
            )
        )
    rows = await session.execute(query)
    # Review note (same-pool unpositioned boundary): `trial_outcomes.ungraded` has no
    # round identity and `trials` has no attempt slot; cutoffs and stored membership
    # freeze were rejected, so same-pool/same-digest/same-version errors count.
    return [
        (key, str(trial), [pool, str(job)])
        for digest, task, version, trial, pool, job in rows
        for key in chosen["digests"][digest]
        if (task, version) in chosen["versions"][key]
        or (task, None) in chosen["versions"][key]
    ]


async def _add_attempts(
    session: AsyncSession, source: BoardSource, chosen: dict[str, Any]
) -> None:
    """Add to a selection the attempts its rows errored on, naming those launched again
    in `relaunched`, then those a retry replaced, named in `replaced`."""
    errored = await _failed_attempts(session, source, chosen)
    known = (
        await launches(
            session, {*chosen["trials"], *(trial for _, trial, _ in errored)}
        )
        if errored
        else {}
    )
    samples: dict[str, list[Launch]] = defaultdict(list)
    for key, trial in zip(chosen["configs"], chosen["trials"], strict=True):
        if trial in known:
            samples[key].append(known[trial])
    # A legacy group's rows name no version: only a counted one was launched again.
    ran = {(by.task, by.version) for held in samples.values() for by in held}
    again = {
        (key, trial): {by.run for by in launched_again(failed, samples[key])}
        for key, trial, _ in errored
        if (failed := known.get(trial)) and (failed.task, failed.version) in ran
    }
    outside = {
        (key, trial): UUID(run[0])
        for key, trial, run in errored
        if source.runs and run[0] not in chosen["row_runs"][key]
    }
    asked = {
        r for at, run in outside.items() if again.get(at) for r in (run, *again[at])
    }
    access = await run_access(session, asked) if asked else {}
    relaunched: dict[str, list[str]] = defaultdict(list)
    runs = set(chosen["runs"])
    for key, trial, run in errored:
        later = again.get((key, trial), set())
        if at := outside.get((key, trial)):
            # A run group deleted since the page was read has no access row: not open.
            held_runs = later & access.keys() if at in access else ()
            if not any(as_open(access[at], access[by]) for by in held_runs):
                continue
            # The board covers this run too, so its reader must be able to read it.
            runs.add(at)
        if later:
            relaunched[key].append(trial)
        chosen["configs"].append(key)
        chosen["trials"].append(trial)
        chosen["trial_runs"].append(run)
    chosen["runs"] = sorted(runs)
    earlier: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if chosen["trials"]:
        for trial, attempt, job in await session.execute(
            replaced_attempts(chosen["trials"], source.counted)
        ):
            earlier[str(trial)].append((str(attempt), str(job)))
    counted = list(
        zip(chosen["configs"], chosen["trials"], chosen["trial_runs"], strict=True)
    )
    held = {(key, trial) for key, trial, _ in counted}
    replaced: dict[str, list[str]] = defaultdict(list)
    for key, trial, run in counted:
        for attempt, job in earlier[trial]:
            # Two runs may share an earlier attempt; a group counts it once.
            if (key, attempt) in held:
                continue
            held.add((key, attempt))
            replaced[key].append(attempt)
            chosen["configs"].append(key)
            chosen["trials"].append(attempt)
            chosen["trial_runs"].append([run[0], job])
    for meta in chosen["meta"]:
        meta["replaced"] = sorted(replaced[meta["key"]])
        meta["relaunched"] = sorted(relaunched[meta["key"]])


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


def _server_spellings(names: Iterable[str]) -> dict[str, str]:
    """The one other name each MCP server name equals with `_` for its punctuation, as
    a harness that allows only `_` writes it; a name two others match stays itself."""
    # Read-only on production (2026-12-22): 11 servers had two names, and none of the
    # 4,551 names tasks declare equals another this way. Review findings (a trial using
    # both counts twice, join hyphens only) do not hold: no stored trial used both, and
    # Codex writes every character but a letter, a digit and `_` as `_`.
    spelled: dict[str, set[str]] = defaultdict(set)
    for name in names:
        if (plain := re.sub(r"[^A-Za-z0-9_]", "_", name)) != name:
            spelled[plain].add(name)
    return {plain: min(found) for plain, found in spelled.items() if len(found) == 1}


def tool_names(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """Each configuration's tool names and MCP servers with mean calls per read trace,
    averaged by task as its bars are, and a tool's class under its busiest harness."""
    rows = list(rows)
    spelling = _server_spellings(row.name for row in rows if row.kind == "server")
    by: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        name = spelling.get(row.name, row.name) if row.kind == "server" else row.name
        entry = by.setdefault(
            (row.config, row.kind, name),
            {
                "config": row.config,
                "kind": row.kind,
                "name": name,
                "calls": 0.0,
                "trials": 0,
                "per_trial": 0.0,
                "harnesses": defaultdict(float),
            },
        )
        calls = float(row.calls)
        entry["calls"] += calls
        entry["trials"] += row.trials
        entry["traced"] = row.traced
        entry["per_trial"] += calls / row.read / row.tasks
        entry["harnesses"][row.harness] += calls
    shown = []
    for entry in by.values():
        harnesses = entry.pop("harnesses")
        if entry["kind"] == "tool":
            busiest = max(harnesses, key=harnesses.__getitem__)
            entry["class"] = tool_class(busiest, entry["name"])
        shown.append(entry)
    return shown


def usage_totals(
    cells: Sequence[dict[str, Any]],
    ids: Sequence[str],
    retried: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Each run group's one-round usage: its counted runs' task means, summed, with the
    `RETRIED` spend per run beside it."""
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
    return {"rounds": rounds}


#: The measure each frontier card sets against reward and how a point averages it over
#: tasks, by the row field that holds a run group's own figure.
FRONTIER_MEASURES: dict[str, tuple[str, Callable[[Iterable[float]], float]]] = {
    "cost": ("cost_usd", fmean),
    "wall": ("wall_seconds", median),
}


def _covers_half(n: int, of: int) -> bool:
    """Whether *n* tasks may stand for *of*: on 2026-12-22 the board drew 0.67 precision
    for 16 groups from 3 of 362 tasks (STA-1218). Exactly half does."""
    return 2 * n >= of


def _frontier_points(
    means: Mapping[str, Mapping[str, Mapping[str, float]]],
    finished: Collection[str],
    field: str,
    board_tasks: int,
) -> dict[str, dict[str, Any] | None]:
    """Each run group's point on one frontier card, over the tasks every ranked group
    has both figures for or else its own; None where its measure covers under half."""
    key, average = FRONTIER_MEASURES[field]
    # Review finding (KeyError for a group with no cost or reward) does not hold: its
    # one caller, `frontier_rows`, builds each group's map as a defaultdict.
    both = {
        config: of["reward"].keys() & of[key].keys() for config, of in means.items()
    }
    kept = {
        config
        for config, tasks in both.items()
        if tasks and _covers_half(len(tasks), len(means[config]["reward"]))
    }
    # A thin group is left out before the intersection, so it cannot empty it.
    ranked = kept & set(finished)
    shared = set.intersection(*(both[config] for config in ranked)) if ranked else set()
    ranks = bool(shared) and _covers_half(len(shared), board_tasks)
    points: dict[str, dict[str, Any] | None] = dict.fromkeys(means)
    for config in kept:
        on_shared = ranks and config in ranked
        tasks = shared if on_shared else both[config]
        rewards = [means[config]["reward"][task] for task in tasks]
        reward = fmean(rewards)
        spread = stdev(rewards) if len(rewards) > 1 else None
        low, high = mean_interval(reward, spread, len(rewards))
        points[config] = {
            "value": average(means[config][key][task] for task in tasks),
            "reward": reward,
            "ci_low": low,
            "ci_high": high,
            "tasks": len(tasks),
            "shared": on_shared,
        }
    return points


def _on_frontier(points: Mapping[str, dict[str, Any] | None]) -> set[str]:
    """The run groups on the shared tasks that no other one matches or beats on both
    figures while beating it on one; a lower value and a higher reward are better."""
    ranked = {
        config: (point["value"], point["reward"])
        for config, point in points.items()
        if point and point["shared"]
    }
    return {
        config
        for config, (value, reward) in ranked.items()
        if not any(
            v <= value and r >= reward and (v < value or r > reward)
            for v, r in ranked.values()
        )
    }


def frontier_rows(
    cells: Sequence[dict[str, Any]], finished: Collection[str]
) -> list[dict[str, Any]]:
    """Each run group's reward, cost and median time over its own tasks, with the point
    each frontier card draws and whether it is on that card's frontier."""
    read = {"reward", *(key for key, _ in FRONTIER_MEASURES.values())}
    means: dict[str, dict[str, dict[str, float]]] = {}
    for cell in cells:
        of = means.setdefault(cell["config"], defaultdict(dict))
        if cell["key"] in read and cell["mean"] is not None:
            of[cell["key"]][cell["task"]] = float(cell["mean"])
    board_tasks = len({cell["task"] for cell in cells})
    points = {
        field: _frontier_points(means, finished, field, board_tasks)
        for field in FRONTIER_MEASURES
    }
    on = {field: _on_frontier(points[field]) for field in FRONTIER_MEASURES}
    rows: list[dict[str, Any]] = []
    for config, of in means.items():
        cost = points["cost"][config]
        rows.append(
            {
                "config": config,
                "reward": fmean(of["reward"].values()) if of["reward"] else None,
                **{
                    field: average(of[key].values()) if of[key] else None
                    for field, (key, average) in FRONTIER_MEASURES.items()
                },
                "complete": config in finished,
                "points": {field: points[field][config] for field in points},
                "cost_per_tenth": cost["value"] / (cost["reward"] / 0.1)
                if cost and cost["reward"]
                else None,
                "cost_frontier": config in on["cost"],
                "time_frontier": config in on["wall"],
            }
        )
    return sorted(
        rows, key=lambda r: (r["reward"] is None, -(r["reward"] or 0), r["config"])
    )


def _compared(
    cells: Sequence[dict[str, Any]], complete: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The board's compared configurations and shared tasks, from its reward cells."""
    coverage: dict[str, set[str]] = {}
    for cell in cells:
        if cell["key"] == "reward":
            coverage.setdefault(cell["config"], set()).add(cell["task"])
    return compared_set(coverage, complete)


#: The sections holding rows per run group, and the order a build gives them, so two
#: builds agree whatever the database's collation.
_GROUP_ROWS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "configs": lambda r: (r["key"], r["config"]),
    "outcomes": lambda r: (
        r["config"],
        r["outcome_class"],
        r["fclass"],
        str(r["no_answer"]),
        str(r["refusal"]),
    ),
}


def _with_intervals(rows: list[dict[str, Any]], medians: Collection[str]) -> None:
    """Give each configuration row its mean's t interval; a median-aggregated metric's
    value is no mean, so it has none."""
    for row in rows:
        # Review finding (local review, users lose wall and agent time's interval) does
        # not hold: no card that draws a stored interval (`metricRows`) offers either.
        median = row["key"] in medians
        interval = (
            (None, None) if median else mean_interval(row["mean"], row["sd"], row["n"])
        )
        row["ci_low"], row["ci_high"] = interval


def _metrics(configs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The board's measures: the stored ones, then the graders' own reward dimensions
    its configuration rows carry, described by their registry rows."""
    named = {m.key for m in STORED_METRICS}
    return [_described(m) for m in STORED_METRICS] + [
        _described(row)
        for key in sorted({r["key"] for r in configs} - named)
        if (row := metric_row(key)) is not None
    ]


def _task_rows(
    rows: Iterable[Any], dimensions: Mapping[str, Sequence[str]]
) -> tuple[list[dict[str, Any]], bool, bool]:
    """`TASKS` rows as document task entries plus `(has_steps, has_team_tag)` flags."""
    out: list[dict[str, Any]] = []
    has_steps = False
    has_team_tag = False
    for task, org, name, case, step_flag, team_flag in rows:
        has_steps = has_steps or bool(step_flag)
        has_team_tag = has_team_tag or bool(team_flag)
        out.append(
            {
                "task": task,
                "org": org,
                "name": name,
                "case": case,
                # Only a case's tasks are paired, so only theirs name their graders.
                # Review finding (PR 1251, a hidden task's dimensions leak) does not
                # hold: the trial-set read gives this viewer every covered trial's
                # reward dimensions under the same `authorize_trial_set` check.
                "dimensions": sorted(dimensions.get(task, ())) if case else [],
                **({"has_steps": True} if step_flag else {}),
            }
        )
    return out, has_steps, has_team_tag


async def _team_sections(
    session: AsyncSession,
    chosen: Mapping[str, Any],
    *,
    values: Sequence[TrialValue],
    has_team_tag: bool,
    has_steps: bool,
) -> dict[str, Any] | None:
    """Read team aggregates on the board session; 0 queries on plain boards."""
    team_options: Mapping[str, Any] = chosen.get("team_options") or {}
    check_team = bool(team_options) or has_team_tag
    if not chosen["trials"] or (not check_team and not has_steps):
        return None
    binds = {"configs": chosen["configs"], "trials": chosen["trials"]}
    seat_rows: list[dict[str, Any]] = []
    map_rows: list[dict[str, Any]] = []
    match_rows: list[dict[str, Any]] = []
    role_rows: list[dict[str, Any]] = []
    task_rows: list[dict[str, Any]] = []
    if check_team:
        seat_rows = [
            dict(r._mapping)
            for r in await session.execute(sa.text(q.TEAM_SEATS), binds)
        ]
        if seat_rows:
            map_rows = [
                dict(r._mapping)
                for r in await session.execute(sa.text(q.TEAM_SEAT_MAPS), binds)
            ]
            candidates = {
                k for k, opt in team_options.items() if "configuration" in opt
            }
            if len(candidates) >= 2:
                # Keep whole lineups so mixed setups remain detectable.
                configs, trials = [], []
                for key, trial in zip(binds["configs"], binds["trials"], strict=True):
                    if key in candidates:
                        configs.append(key)
                        trials.append(trial)
                match_rows = [
                    dict(r._mapping)
                    for r in await session.execute(
                        sa.text(q.TEAM_MATCH_INPUTS),
                        {"configs": configs, "trials": trials},
                    )
                ]
            role_rows = [
                dict(r._mapping)
                for r in await session.execute(sa.text(q.TEAM_ROLES), binds)
            ]
            seat_configs, seat_names = select_seat_task_budget(seat_rows)
            if seat_configs:
                task_rows = [
                    dict(r._mapping)
                    for r in await session.execute(
                        sa.text(q.TEAM_SEAT_TASKS),
                        {
                            **binds,
                            "seat_configs": seat_configs,
                            "seat_names": seat_names,
                        },
                    )
                ]
    if not seat_rows and not team_options and not has_steps:
        return None
    step_rows = []
    if has_steps:
        sql = q.TEAM_STEP_SEATS if seat_rows else q.WORKFLOW_STEPS
        step_rows = [
            dict(r._mapping) for r in await session.execute(sa.text(sql), binds)
        ]
    return await asyncio.to_thread(
        build_team_sections,
        configs_meta=chosen["meta"],
        team_options=team_options,
        values=values,
        map_rows=map_rows,
        match_rows=match_rows,
        seat_rows=seat_rows,
        role_rows=role_rows,
        task_rows=task_rows,
        step_rows=step_rows,
        has_steps=has_steps,
    )


def _binds(chosen: Mapping[str, Any]) -> dict[str, Any]:
    """The bind parameters the board's descriptive queries read for a selection."""
    return {
        "configs": chosen["configs"],
        "trials": chosen["trials"],
        "medians": list(MEDIAN_KEYS),
        "lower": [m.key for m in STORED_METRICS if m.direction == "lower"],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "reward": REWARD_PREFIX,
    }


def _again(chosen: Mapping[str, Any]) -> dict[str, list[str]]:
    """The binds naming each run group's attempts that were launched again."""
    pairs = [(m["key"], trial) for m in chosen["meta"] for trial in m["relaunched"]]
    return {
        "again_configs": [key for key, _ in pairs],
        "again_trials": [trial for _, trial in pairs],
    }


async def _document(
    session: AsyncSession,
    source: BoardSource,
    items: Sequence[BenchmarkLeaderboardRow],
    group: dict[str, Any],
    windows: Mapping[UUID, tuple[int, int]] | None = None,
    board: UUID | None = None,
) -> tuple[list[UUID], list[UUID], dict[str, Any] | None, BoardInputs]:
    """One board's counted trials and runs, its document and the stored inputs that
    choice makes; no document for a built *board* held for a run still going."""
    with pass_lap("selection"):
        chosen = _selection(items, windows)
    samples = len(chosen["trials"])
    # The leaderboard samples only graded attempts; the outcome tables count every one.
    with pass_lap("selection"):
        await _add_attempts(session, source, chosen)
    trials = chosen["trials"]
    inputs = board_inputs(chosen, samples, source.runs)
    counted = list(zip(chosen["configs"], trials, chosen["trial_runs"], strict=True))
    # What Export writes for a run group: its trials (on custom with each one's run and
    # job), in id order: the samples' own order moves with the plan (copy, 2026-11-12).
    for meta in chosen["meta"]:
        mine = sorted(
            ((trial, run) for key, trial, run in counted if key == meta["key"]),
            key=lambda found: found[0],
        )
        meta["trial_ids"] = [trial for trial, _ in mine]
        if source.runs:
            meta["trial_runs"] = dict(mine)
    params = _binds(chosen)
    document: dict[str, Any] = {
        "group": group,
        "configurations": chosen["meta"],
        "metrics": [_described(m) for m in STORED_METRICS],
        "full_rounds": True,
        "matched_intervals": True,
        "tested_leaders": True,
        "shuffled_marks": True,
        "rounded_ties": True,
        "written_calls": True,
        "listed_sectors": True,
        "team_analytics": True,
        TOOLS_BY_TASK: True,
    }
    runs = chosen["runs"] if source.runs else []
    changes = (SCORED.get() or {}).get(board) if board is not None else None
    # A run still going: its statistics wait for the run's end, when a data mark builds
    # them once. A score mark that outlived its run builds whole: no board stays held.
    # Review (decide the hold before the selection) does not hold: the stored page
    # needs these trials and runs, and what follows them here is the statistics.
    # Review (one of two overlapping runs ends and the other's scores so far are
    # built) stands as decided: each run's end builds the board, so a finished run
    # is built without waiting for every other run, and the next score holds it again.
    if (
        board is not None
        and changes is not None
        and await built_boards(session, [board])
        and await run_going_on(
            session, {(org, name) for org, name, _ in changes}, source.counted
        )
    ):
        if (kept := HELD.get()) is not None:
            kept.add(board)
        pass_count("held")
        return [UUID(t) for t in trials], runs, None, inputs
    with pass_lap("descriptive"):
        for name, sql in q.DESCRIPTIVE:
            result = await session.execute(sa.text(sql), params)
            document[name] = [dict(row._mapping) for row in result]
            # The field queries after `cells` read the set its reward cells give.
            if name == "cells":
                compared, shared = _compared(document["cells"], chosen["complete"])
                params |= {"compared": compared, "shared": shared}
                document["compared"] = {"configs": compared, "tasks": len(shared)}
        document["frontier"] = frontier_rows(document["cells"], chosen["complete"])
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
        document["tasks"], has_steps, has_team_tag = _task_rows(
            await session.execute(sa.text(q.TASKS), {"trials": trials}), dimensions
        )
        ids = [c["key"] for c in chosen["meta"]]
        retried = await session.execute(
            sa.text(q.RETRIED), params | {"usage": list(USAGE_KEYS)} | _again(chosen)
        )
        document["tool_names"] = tool_names(
            await session.execute(sa.text(q.TOOL_NAMES), params)
        )
        document["usage"] = usage_totals(
            document["cells"], ids, [dict(row._mapping) for row in retried]
        )
        team_sections = await _team_sections(
            session,
            chosen,
            values=values,
            has_team_tag=has_team_tag,
            has_steps=has_steps,
        )
        if team_sections is not None:
            for cfg_meta in document["configurations"]:
                team_info = team_sections["team_meta"].get(cfg_meta["key"])
                if team_info is not None:
                    cfg_meta["team"] = team_info
                if skipped := team_sections["oversized"].get(cfg_meta["key"]):
                    cfg_meta["oversized_reward_records"] = skipped
            if team_sections["workflow_modes"] is not None:
                document["workflow_modes"] = team_sections["workflow_modes"]
            if team_sections["team_seats"]:
                document[TEAM_COMPARISONS] = True
                document[TEAM_SEAT_SCORES] = True
            if has_steps:
                document[STEP_ROLLUPS] = True
            for section in TEAM_APART:
                if team_sections[section]:
                    document[section] = team_sections[section]
    # Up to a second of numpy work per group: off the event loop, so requests move.
    with pass_lap("statistics"):
        stats = await asyncio.to_thread(
            group_statistics, values, ids, params["compared"]
        )
    with pass_lap("sectors"):
        labels = await session.execute(
            labels_query(trials, TAXONOMY_REGISTRY.version, source.listed)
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
    with pass_lap("clean"):
        cleaned = clean(document)
    # Read here, with the rest, so the write that stores the board runs no query on it.
    with pass_lap("inputs"):
        await read_cells(session, inputs)
    pass_count("partitions")
    return [UUID(t) for t in trials], runs, cleaned, inputs


async def _group_windows(
    session: AsyncSession, settings_id: UUID
) -> dict[UUID, tuple[int, int]]:
    """The task versions each saved model group of a setup admits."""
    return {
        saved.group_id: (
            saved.definition["task_version_from"],
            saved.definition["task_version_to"],
        )
        for saved in await session.scalars(
            sa.select(LeaderboardModelGroup).where(
                LeaderboardModelGroup.settings_id == settings_id
            )
        )
    }


async def public_sectors(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    settings_id: UUID,
    viewer: Principal,
    items: Sequence[BenchmarkLeaderboardRow],
    labels: Sequence[Any],
    chosen: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str | None]]:
    """`_document`'s sector section over *viewer*'s page *items* and *labels* rows,
    reward cells only, with each item's config key; *chosen*, their `page_selection`."""
    if chosen is None:
        chosen = await page_selection(session, benchmark, settings_id, viewer, items)
    trials = chosen["trials"]
    binds = {"configs": chosen["configs"], "trials": trials}
    cells = [
        dict(row._mapping)
        for row in await session.execute(sa.text(q.REWARD_CELLS), binds)
    ]
    compared, shared = _compared(cells, chosen["complete"])
    tasks = await session.scalars(sa.text(q.TASKS), {"trials": trials})
    # The whole build runs once per source change, 0.6-0.8 s on 330 tasks and 10 models
    # (measured 2026-11-13): splitting `_axis` would fork the math, and `tasks` takes
    # failed attempts as `_document` does, so the part's counts match the app's section.
    sectors = await asyncio.to_thread(
        board_sectors,
        labels,
        cells,
        list(tasks),
        [m["key"] for m in chosen["meta"]],
        compared,
        shared,
    )
    return clean(sectors), _item_keys(chosen, items)


async def page_selection(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    settings_id: UUID,
    viewer: Principal,
    items: Sequence[BenchmarkLeaderboardRow],
) -> dict[str, Any]:
    """`_document`'s selection over *viewer*'s page *items*, with the attempts the rows
    failed on or replaced, so a task a row only failed on is still a counted task."""
    # Review (no `admitted_runs` here) does not hold: only a model setup's rows reach
    # this, and a setup has neither a run list nor partitions; `_document` agrees.
    source = BoardSource(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, viewer),
        runs=True,
        counted=counted_trials(None, benchmark_id=benchmark.benchmark_id)
        if is_live_public(benchmark)
        else counted_trials(viewer),
    )
    chosen = _selection(items, await _group_windows(session, settings_id))
    await _add_attempts(session, source, chosen)
    return chosen


def _item_keys(
    chosen: Mapping[str, Any], items: Sequence[BenchmarkLeaderboardRow]
) -> list[str | None]:
    """Config key of each row in *items*, in order, or None for omitted incomplete."""
    keys = {row_id: key for key, row_id in chosen["row_ids"].items()}
    return [keys.get(_row_id(row)) for row in items]


def _board_row_id(meta: Mapping[str, Any]) -> str:
    """A stored board configuration's row identity, as `_row_id` gives its row."""
    group = meta.get("group_id")
    return str(meta["id"]) if group is None else f"group:{UUID(group).hex}"


async def _stored_measures(
    session: AsyncSession,
    settings_id: UUID,
    chosen: Mapping[str, Any],
    keys: Collection[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """The setup's stored `configs` and `cells` rows of *keys*, under *chosen*'s keys,
    if its unmarked board counts each chosen row's trials exactly; else None."""
    board = await session.scalar(
        sa.select(AnalyzeModelStats.board_id).where(
            AnalyzeModelStats.settings_id == settings_id
        )
    )
    if board is None or await session.scalar(
        sa.select(
            sa.exists().where(
                AnalyzeBoardPart.board_id == board, AnalyzeBoardPart.part == MARK
            )
        )
    ):
        return None
    # Copy rows are never older than the mark: the score drain writes both in one
    # savepoint (`score_projection._drain`).
    document = (await read_documents(session, [board], [("configs",), ("cells",)])).get(
        board, {}
    )
    if "configs" not in document or "cells" not in document:
        return None
    # The same trials under the same row give the same cells, task versions and n; a
    # row only the owner sees has no chosen key and is left out.
    theirs = {_board_row_id(meta): meta for meta in document["configurations"]}
    mine: dict[str, set[str]] = defaultdict(set)
    for key, trial in zip(chosen["configs"], chosen["trials"], strict=True):
        mine[key].add(str(trial))
    renamed: dict[str, str] = {}
    for key, row_id in chosen["row_ids"].items():
        meta = theirs.get(row_id)
        if meta is None or {str(t) for t in meta.get("trial_ids", ())} != mine[key]:
            return None
        renamed[meta["key"]] = key
    configs, cells = (
        [
            row | {"config": renamed[row["config"]]}
            for row in document[name]
            if row["config"] in renamed and row["key"] in keys
        ]
        for name in ("configs", "cells")
    )
    return configs, cells


async def public_measures(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    settings_id: UUID,
    viewer: Principal,
    items: Sequence[BenchmarkLeaderboardRow],
    keys: Collection[str],
    chosen: Mapping[str, Any] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[str | None],
    list[str],
    list[dict[str, Any]],
]:
    """`_document`'s `configs`, usage `rounds`, item configs, public keys and `cells`
    of *keys* over *chosen* (`page_selection`); the stored board's when it may be."""
    if chosen is None:
        chosen = await page_selection(session, benchmark, settings_id, viewer, items)
    stored = await _stored_measures(session, settings_id, chosen, keys)
    if stored is not None:
        configs, cells = stored
    else:
        params = _binds(chosen) | {"keys": sorted(keys)}
        read = (await session.execute(sa.text(q.KEYED_MEASURES), params)).one()
        # The app's asyncpg connections decode json, so each column comes back a list.
        cells, configs = read
        _with_intervals(configs, params["medians"])
    # Both paths sum the asked keys' cells, so a round never depends on which one ran;
    # with no retried spend carried, `RETRIED` is not read.
    rounds = usage_totals(cells, [m["key"] for m in chosen["meta"]])["rounds"]
    ids = [_row_id(row) for row in items]
    public = public_keys(ids)
    return (
        clean(configs),
        clean(rounds),
        _item_keys(chosen, items),
        [public[i] for i in ids],
        clean(cells),
    )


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
    document: dict[str, Any] | None,
    inputs: BoardInputs | None = None,
) -> None:
    """Store a board row's ids and document as parts, moving `computed_at` only when
    something did; with no document the row's page is stored and the board is held."""
    if document is None:
        session.add(row)
        await session.flush()
        await _store_keys(session, row)
        return
    row.trial_ids, row.run_group_ids = trials, runs
    session.add(row)
    moved = session.is_modified(row)
    if moved:
        row.computed_at = datetime.now(UTC)
    await session.flush()
    with pass_lap("parts"):
        rewritten = await store_parts(session, row.board_id, document)
    if inputs is not None:
        with pass_lap("inputs"):
            await store_inputs(session, row.board_id, inputs)
    if rewritten and not moved:
        row.computed_at = datetime.now(UTC)
        await session.flush()
    await _store_keys(session, row)


async def _store_keys(session: AsyncSession, row: StoredBoard) -> None:
    """Make *row*'s stored keys the rule's for what it covers now, in the commit that
    stores it; `board_keys` imports this module, so it is imported here."""
    from ge_api.services.board_keys import store_board_keys

    # Every key write takes one lock (`lock_board_keys`), a run pass in its last
    # statements, so this write waits for no pass's run rows and deadlocks with none.
    with pass_lap("keys"):
        await store_board_keys(session, [row.board_id])


def _carried(
    trials: Iterable[UUID], rows: Iterable[BenchmarkLeaderboardRow]
) -> tuple[list[UUID], list[UUID]]:
    """The trials and runs a stored page covers: *trials* plus every sample its *rows*
    carry, counted or not."""
    evidence = [sample for row in rows for sample in row.evidence]
    covered = {*trials, *(sample.trial_id for sample in evidence)}
    if (step := COVERED.get()) is not None:
        step |= covered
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
    audience: str = "",
) -> None:
    """Keep *page* on *row* with what a viewer must see to read it and its score flags;
    *key* (owner, group and partition) with coverage and audience derives its id."""
    with pass_lap("page"):
        if row.board_id is None:
            row.board_id = uuid4()
        # Only round completion reads `task_keys`, and it reads a group page.
        group = isinstance(row, (AnalyzeGroupStats, AnalyzeReaderGroupStats))
        if group:
            # Zero syncs `page` whole, so its grant (`task_ids`) covers each key.
            tasks = sorted({*tasks, *map(UUID, page.task_keys)})
        row.page_trial_ids = covered
        row.named_run_group_ids = list(named)
        row.task_ids = tasks
        row.page_id = page_id_for(*key, covered, runs, named, tasks, audience)
        # Each read names its board's build; stored, that key would change every page.
        row.page = json.loads(page.model_dump_json(exclude={"board_computed_at"}))
        row.page["evidence_board_id"] = str(row.board_id)
        row.page[SAVED_ORDER] = True
        row.page[WORKFLOW_ENRICHED] = True
        # `task_keys` is never dumped (no response carries it); the row keeps it here.
        if group:
            row.page["task_keys"] = page.task_keys
        parts = split_evidence(row.page, row.page_id)
        if isinstance(row, ReaderPage):
            # Keep the inline REST copy while also storing the versioned board parts.
            row.evidence_parts = {
                part.part: {"digest": part.digest, "content": part.content}
                for part in parts
            }
        await store_evidence(session, row.board_id, parts)
        row.page_orders = page_orders(page.items)
        updating, row.scores_stale = await scores_state(session, tasks)
        # A mark that outlives this rebuild (set while it ran) keeps the page updating.
        marked = row.board_id and await marks_of(session, [row.board_id])
        row.scores_updating = updating or bool(marked)


# Review finding shown invalid: no module-length rule is in CLAUDE.md or the lint
# config, this module held 3,739 lines on main before this change, and moving its
# rebuild code out is a refactor of unrelated functions, outside this PR's one purpose.
@dataclass(frozen=True, slots=True)
class Computed:
    """A step's result, built with no transaction open: the lock its short write takes
    first, the write that stores it, and whether it still holds once locked."""

    lock: Callable[[AsyncSession], Awaitable[None]]
    store: Callable[[AsyncSession], Awaitable[None]]
    fresh: Callable[[AsyncSession], Awaitable[bool]] | None = None

    async def run(self, session: AsyncSession) -> None:
        """Lock, then store, on one session, for a caller outside a rebuild pass."""
        await self.lock(session)
        await self.store(session)


async def _take(session: AsyncSession, key: str) -> None:
    """Take the advisory lock named *key* until this transaction ends."""
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(key)))
    )


async def _share_benchmark(session: AsyncSession, benchmark_id: UUID) -> bool:
    """Key-share the benchmark's row before any of its board rows, as an editor takes
    it first; returns whether the row exists, which then stays held until commit."""
    found = await session.scalar(
        sa.select(CustomBenchmark.benchmark_id)
        .where(CustomBenchmark.benchmark_id == benchmark_id)
        .with_for_update(read=True, key_share=True)
    )
    return found is not None


async def _lock_group(
    session: AsyncSession, benchmark_id: UUID, group_id: UUID
) -> None:
    """Key-share the benchmark, then take a group's board lock, so two rebuilds of it
    take turns and a save holding the benchmark commits before the step locks a row."""
    with pass_lap("lock"):
        await _share_benchmark(session, benchmark_id)
        await _take(session, f"analyze:{benchmark_id}/{group_id}")


async def _lock_judge(session: AsyncSession, benchmark_id: UUID) -> None:
    """Take a benchmark's judge lock: one row per benchmark, so commits take turns."""
    await _take(session, f"analyze-judge:{benchmark_id}")


async def _lock_judge_store(session: AsyncSession, benchmark_id: UUID) -> None:
    """Key-share the benchmark's row, then take its judge lock, as an editor does, so
    the judge insert never waits on the row while holding the lock."""
    await _share_benchmark(session, benchmark_id)
    await _lock_judge(session, benchmark_id)


async def _nothing(_session: AsyncSession) -> None:
    """Store nothing, for a step whose owner is gone."""


async def _stored_partitions(
    session: AsyncSession, benchmark_id: UUID, group_id: UUID
) -> dict[str, AnalyzeGroupStats]:
    """A group's stored rows by partition; the deferred columns come along so a page
    that did not change is seen as equal."""
    rows = await session.scalars(
        sa.select(AnalyzeGroupStats)
        .options(
            *undeferred_page(AnalyzeGroupStats),
            undefer(AnalyzeGroupStats.group_summary),
        )
        .where(
            AnalyzeGroupStats.benchmark_id == benchmark_id,
            AnalyzeGroupStats.group_id == group_id,
        )
    )
    return {row.partition_id: row for row in rows}


async def _blank_board(session: AsyncSession, row: AnalyzeGroupStats) -> None:
    """Empty *row* in place, leaving a placeholder: its page, parts and inputs go; its
    `board_id`, mark, `computed_at` and `group_position` stay."""
    # Review finding shown invalid: a repeat blank costs one mark read, one delete that
    # matches nothing and one config read, only while the group stays unavailable; no
    # incident measured them, and an early return would skip the `scores_updating` read.
    row.partition_id = ""
    row.revision = row.page = row.page_orders = row.page_id = row.group_summary = None
    row.task_ids = row.named_run_group_ids = row.page_trial_ids = None
    row.trial_ids, row.run_group_ids = [], []
    row.is_default = row.scores_stale = False
    row.scores_updating = bool(await marks_of(session, [row.board_id]))
    await session.flush()
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(
            AnalyzeBoardPart.board_id == row.board_id, AnalyzeBoardPart.part != MARK
        )
    )
    await prune_inputs(session, row.board_id, ())


async def _group_pages(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    group_id: UUID,
    folded: sa.CTE | None,
) -> list[BenchmarkLeaderboardPage]:
    """Score the default partition first, then each other partition in page order."""

    async def page(partition_id: str | None) -> BenchmarkLeaderboardPage:
        """The whole group's leaderboard for one partition, as the page shows it."""
        with pass_lap("leaderboard"):
            return await benchmark_leaderboard(
                session,
                benchmark,
                principal,
                revision=None,
                group_id=group_id,
                partition_id=partition_id,
                limit=ALL_ROWS,
                offset=0,
                evidence=folded,
            )

    try:
        first = await page(None)
        return [first] + [
            await page(p.partition_id)
            for p in first.partitions
            if p.partition_id != first.partition_id
        ]
    except BenchmarkRevisionNotFound:
        return []


async def _refresh_group(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    owner: Principal,
    group: LeaderboardComparisonGroup,
) -> Computed:
    """Read and compute a group's fresh documents, as its owner sees it; the result
    replaces its stored partitions with them; an unavailable group keeps a blank row."""
    boards = {
        partition: board
        for partition, board in await session.execute(
            sa.select(AnalyzeGroupStats.partition_id, AnalyzeGroupStats.board_id).where(
                AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
                AnalyzeGroupStats.group_id == group.group_id,
            )
        )
    }
    # The groups or the legacy group's settings may have changed since `benchmark` was
    # read, so both are read again here.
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
    # Deferred, as `_rebuild_creator_totals` defers it, across the BOARD_OWNERS cycle.
    from ge_api.services.leaderboard_totals import folded_evidence

    pages: list[BenchmarkLeaderboardPage] = []
    if saved is not None:
        group = saved
        # Review finding (STA-155 pre-push, a purge whose projection failed folds its
        # trials again) shows nothing new: that savepoint dropped its marks too, so the
        # stored pages serve those trials, flagged stale, until the kept row drains,
        # which rewrites the totals and marks the boards in one commit.
        folded = await folded_evidence(
            session, ("benchmark", benchmark.benchmark_id, "")
        )

        pages = await _group_pages(session, benchmark, owner, group.group_id, folded)
    compared = await _compared_task_ids(session, benchmark, listed, group)
    if pages:
        summary = await read_saved_groups(session, benchmark, owner, summary_only=True)
        position = [g.group_id for g in saved_groups(listed)].index(group.group_id)
        named = await _named_runs(session, benchmark, owner)
    source = BoardSource(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, owner),
        runs=True,
        counted=counted_trials(None, benchmark_id=benchmark.benchmark_id)
        if is_live_public(benchmark)
        else counted_trials(owner),
        listed=_benchmark_listed_tasks(benchmark, owner),
    )
    regraded: set[UUID] = set()
    if pages and not group.legacy:
        from ge_api.services.leaderboard_totals import owner_regrade_tasks

        regraded = await owner_regrade_tasks(
            session,
            ("benchmark", benchmark.benchmark_id, ""),
            [str(run) for run in named],
            stored=folded is not None,
            scope=source.scope,
        )
    include_source = True
    if (
        pages
        and group.legacy
        and benchmark.leaderboard_source_group_id is not None
        and is_live_public(benchmark)
    ):
        include_source = bool(
            await session.scalar(
                sa.select(
                    sa.exists().where(
                        RunGroup.group_id == benchmark.leaderboard_source_group_id,
                        shared_group(None),
                    )
                )
            )
        )
    built = []
    for current in pages:
        partition = current.partition_id or ""
        trials, runs, document, inputs = await _document(
            session,
            replace(source, admitted_runs=current.admitted_runs),
            current.items,
            {
                "id": str(group.group_id),
                "name": group.name,
                "partition_id": partition,
                "revision": current.revision,
            },
            board=boards.get(partition),
        )
        # The leaderboard's own first partition, which a read naming none returns.
        if document is not None:
            document["group"]["default"] = current is pages[0]
        covered, _ = _carried(trials, (*current.items, *current.incomplete))
        tasks = {*compared, *await _trial_tasks(session, covered), *regraded}
        if group.legacy:
            tasks |= set(await _listed_task_ids(session, benchmark))
        run_ids = _page_runs(benchmark, group, runs, include_source=include_source)
        built.append(
            (current, partition, document, inputs, trials, run_ids, covered, tasks)
        )

    async def store(writer: AsyncSession) -> None:
        """Replace the group's stored partitions with the computed ones, unless the
        benchmark was deleted after the compute."""
        # `_lock_group` holds this row already, so this re-read waits on nothing; the
        # check stays by its insert because `Computed.lock` tells the store nothing.
        if not await _share_benchmark(writer, benchmark.benchmark_id):
            return
        kept = await _stored_partitions(writer, benchmark.benchmark_id, group.group_id)
        unbuilt = {row.board_id for row in kept.values()} - await built_boards(
            writer, [row.board_id for row in kept.values()]
        )
        for (
            current,
            partition,
            document,
            inputs,
            trials,
            run_ids,
            covered,
            tasks,
        ) in built:
            stored_row = kept.pop(partition, None)
            blank = kept.get("")
            # A placeholder keeps its `board_id` for the group's first partition, so a
            # page already subscribed to it receives the board.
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
                writer,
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
            await _store_board(writer, stored_row, trials, run_ids, document, inputs)
        # A saved group with no page keeps one blank row, emptied in place: an INSERT
        # would key-share its benchmark while this step holds the group lock.
        if not built and saved is not None and kept:
            await _blank_board(writer, kept.pop("" if "" in kept else min(kept)))

        # Review finding shown invalid: a dataset group's rebuild still deletes its row;
        # no editor holds the publication FOR UPDATE while waiting on the dataset lock
        # (`_lock_dataset`), so a drain's INSERT there closes no cycle.

        # Delete a partition the group no longer has, or every row of an unsaved group;
        # the rows' delete trigger removes their parts.
        for stored_row in kept.values():
            await writer.delete(stored_row)
        await writer.flush()

    # Review finding shown invalid: the judge store's cycle needs an editor waiting on
    # a lock this step holds. No editor asks `analyze:{benchmark}/{group}`, and the
    # step key-shares its benchmark before any row (`_lock_group`), as editors do.
    return Computed(
        partial(
            _lock_group, benchmark_id=benchmark.benchmark_id, group_id=group.group_id
        ),
        store,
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
            benchmark_member_tasks_query(
                benchmark.benchmark_id, public=is_live_public(benchmark)
            ).with_only_columns(CustomBenchmarkTask.task_id)
        )
    )


async def _named_runs(
    session: AsyncSession, benchmark: CustomBenchmark, owner: Principal | None
) -> list[UUID]:
    """The runs a benchmark group's pages name: every run the viewer sees, as the pages'
    exclusions count them all, those a group over selected runs leaves out too."""
    return sorted(
        await session.scalars(
            sa.select(RunGroup.group_id).where(*visible_run_scope(benchmark, owner))
        )
    )


def _page_runs(
    benchmark: CustomBenchmark,
    group: LeaderboardComparisonGroup,
    runs: list[UUID],
    *,
    include_source: bool = True,
) -> list[UUID]:
    """The runs the stored page covers: the counted ones, and a legacy group's source
    run when visible, whose visibility the page's availability flag reads."""
    source = benchmark.leaderboard_source_group_id
    return sorted(
        {*runs, *([source] if include_source and group.legacy and source else [])}
    )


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


async def _saved_order(session: AsyncSession, benchmark: CustomBenchmark) -> list[UUID]:
    """The benchmark's saved groups in saved order, read now, not from *benchmark*: a
    refresh that loaded it before a save removed a group must not keep that group."""
    stored = await benchmark_owner(benchmark).definitions(session)
    return [g.group_id for g in saved_groups(stored)]


async def _renumber_groups(session: AsyncSession, benchmark: CustomBenchmark) -> None:
    """Drop the boards of groups no longer saved and number the rest in saved order."""
    # One row per benchmark: two groups' commits take turns, after any group lock.
    await _lock_judge(session, benchmark.benchmark_id)
    order = await _saved_order(session, benchmark)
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


async def _saved_boards(
    session: AsyncSession, benchmark: CustomBenchmark
) -> sa.Select[Any]:
    """The (board id, trials, runs) of the boards of the benchmark's saved groups."""
    # In group and partition order: two boards tying on a cell's trials resolve alike.
    return (
        sa.select(
            AnalyzeGroupStats.board_id,
            AnalyzeGroupStats.trial_ids,
            AnalyzeGroupStats.run_group_ids,
        )
        .where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id.in_(await _saved_order(session, benchmark)),
        )
        .order_by(AnalyzeGroupStats.group_id, AnalyzeGroupStats.partition_id)
    )


async def _refresh_judge(session: AsyncSession, benchmark: CustomBenchmark) -> Computed:
    """Pair the boards of the benchmark's saved groups: every two graders of a case; the
    result drops the boards of groups no longer saved and numbers the rest in order."""
    rows, read = await _judged_boards(session, await _saved_boards(session, benchmark))
    paired = await _judge_pairing(rows)

    async def fresh(writer: AsyncSession) -> bool:
        """Whether the saved groups' boards, their trial and run lists and judged parts
        are those the pairing read, none removed or rebuilt."""
        return read == await _judged_now(writer, await _saved_boards(writer, benchmark))

    async def store(writer: AsyncSession) -> None:
        """Renumber the saved groups and store the pairing."""
        await _renumber_groups(writer, benchmark)
        judge = await writer.get(AnalyzeJudgeStats, benchmark.benchmark_id)
        await _store_judge(
            writer,
            judge or AnalyzeJudgeStats(benchmark_id=benchmark.benchmark_id),
            judge is not None,
            paired,
        )

    lock = partial(_lock_judge_store, benchmark_id=benchmark.benchmark_id)
    return Computed(lock, store, fresh)


#: The parts the judge pairing reads from each board: its task list and cells, of which
#: it keeps the reward rows (cells split by run group and task, not by measure).
_JUDGED_PARTS = (("tasks",), ("cells",))
#: What a pairing read: the (board id, trials, runs) rows it listed and the digest of
#: each part it judged.
_JudgedRead = tuple[
    list[tuple[UUID, list[UUID], list[UUID]]], dict[tuple[UUID, str], str]
]


async def _judged_boards(
    session: AsyncSession, query: sa.Select[Any]
) -> tuple[list[tuple[dict[str, Any], list[UUID], list[UUID]]], _JudgedRead]:
    """Each listed row whose board holds a document as the (document, trials, runs)
    the pairing reads, with only the parts it needs, and what was listed and read."""
    listed = [
        (board, trials, runs) for board, trials, runs in await session.execute(query)
    ]
    boards = [board for board, *_ in listed]
    documents, digests = await read_documents_digested(session, boards, _JUDGED_PARTS)
    # Review finding shown invalid: an unbuilt board (a placeholder or blank row) has no
    # document to pair, and the save that made it marks it, so its build's pass pairs
    # the boards again; a built board holds every part, since `store_parts` writes the
    # whole document in one transaction.
    rows = [
        (documents[board], trials, runs)
        for board, trials, runs in listed
        if board in documents
    ]
    return rows, (listed, digests)


async def _judged_now(session: AsyncSession, query: sa.Select[Any]) -> _JudgedRead:
    """The rows *query* lists now and the digest of each part the pairing judges."""
    listed = [
        (board, trials, runs) for board, trials, runs in await session.execute(query)
    ]
    boards = [board for board, *_ in listed]
    return listed, await read_digests(session, boards, _JUDGED_PARTS)


async def _store_judge(
    session: AsyncSession,
    judge: AnalyzeJudgeStats | AnalyzeDatasetJudgeStats,
    stored: bool,
    paired: tuple[list[UUID], list[UUID], dict[str, Any]] | None,
) -> None:
    """Store a *paired* grading into *judge*, keeping its `board_id`; a stored judge
    with nothing left to pair is removed."""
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
    # Only boards the pairing reads, so one it never reads withholds it from no reader.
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


async def _stored_dataset_group(
    session: AsyncSession, dataset_id: UUID, group_id: UUID
) -> AnalyzeDatasetStats | None:
    """A dataset group's stored row; the deferred columns come along so a page that did
    not change is seen as equal."""
    return await session.scalar(
        sa.select(AnalyzeDatasetStats)
        .options(*undeferred_page(AnalyzeDatasetStats))
        .where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id == group_id,
        )
    )


async def _refresh_dataset_group(
    session: AsyncSession, dataset_id: UUID, group: LeaderboardGroup, revision: str
) -> Computed:
    """Read and compute one dataset group's board: a public group as no one sees it,
    over the community pool, and a custom one as its creator does, with their runs."""
    board = await session.scalar(
        sa.select(AnalyzeDatasetStats.board_id).where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id == group.group_id,
        )
    )
    viewer = None
    if group.kind == "custom":
        viewer = await DatabasePrincipalRepository.read_principal(
            session, group.created_by or ""
        )
    # Deferred, as `_rebuild_creator_totals` defers it, across the BOARD_OWNERS cycle.
    from ge_api.services.leaderboard_totals import folded_evidence

    page = None
    if group.kind == "public" or viewer is not None:
        creator = group.created_by or "" if viewer is not None else ""
        try:
            with pass_lap("leaderboard"):
                page = await score_saved_group(
                    session,
                    dataset_id,
                    group,
                    viewer,
                    partition_id=None,
                    limit=ALL_ROWS,
                    offset=0,
                    evidence=await folded_evidence(
                        session, ("dataset", dataset_id, creator)
                    ),
                )
        except BenchmarkRevisionNotFound:
            page = None
    lock = partial(_lock_dataset_group, dataset_id=dataset_id)
    if page is None:

        async def drop(writer: AsyncSession) -> None:
            """Delete the row of a group unavailable or whose creator is gone; its
            delete trigger drops its parts."""
            row = await _stored_dataset_group(writer, dataset_id, group.group_id)
            if row is not None:
                await writer.delete(row)

        return Computed(lock, drop)
    scope = (
        community_scope(dataset_id)
        if viewer is None
        else creator_scope(dataset_id, viewer.user_id)
    )
    trials, runs, document, inputs = await _document(
        session,
        BoardSource(
            scope,
            runs=False,
            counted=counted_trials(viewer),
            listed=_dataset_listed_tasks(dataset_id, viewer),
        ),
        page.items,
        {
            "id": str(group.group_id),
            "name": group.definition["name"],
            "partition_id": page.partition_id or "",
            "revision": revision,
            "default": True,
            "kind": group.kind,
        },
        board=board,
    )
    partition = page.partition_id or ""
    covered, named = _carried(trials, (*page.items, *page.incomplete))
    tasks = {*_compared_dataset_tasks(group), *await _trial_tasks(session, covered)}

    async def store(writer: AsyncSession) -> None:
        """Store the computed board over the group's row, its one partition."""
        if await writer.get(CanonicalDatasetPublication, dataset_id) is None:
            return
        kept = await _stored_dataset_group(writer, dataset_id, group.group_id)
        row = kept or AnalyzeDatasetStats(
            dataset_id=dataset_id, group_id=group.group_id
        )
        row.partition_id, row.revision = partition, revision
        await _keep_page(
            writer,
            row,
            page,
            (dataset_id, group.group_id, partition),
            covered,
            runs,
            named,
            sorted(tasks),
        )
        await _store_board(writer, row, trials, runs, document, inputs)

    return Computed(lock, store)


async def _ask_reader_setup_rebuild(
    session: AsyncSession,
    benchmark_id: UUID,
    settings_id: UUID,
    *,
    deleted: bool,
) -> None:
    """Under `lock_setup`, ask a rebuild when an external setup change moves a
    stored reader row's stamp or adds an owner page beside an ordinary manifest."""
    from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE

    has_reader = sa.exists().where(AnalyzeReaderModelStats.settings_id == settings_id)
    predicate = (
        has_reader
        if deleted
        else sa.or_(
            has_reader,
            sa.exists().where(
                LeaderboardTotalsAudience.benchmark_id == benchmark_id,
                LeaderboardTotalsAudience.audience == ORDINARY_AUDIENCE,
            ),
        )
    )
    if await session.scalar(sa.select(predicate)):
        request_rebuilds(session, [("benchmark", benchmark_id)], cause="model_setup")


async def build_model_setup(
    session: AsyncSession,
    settings: LeaderboardModelSettings,
    viewer: Principal | None,
    page: BenchmarkLeaderboardPage | None,
    compared: Sequence[UUID] = (),
    *,
    windows: Mapping[UUID, tuple[int, int]],
    snapshot: SetupBuildSnapshot,
    ask_reader_rebuild: bool = False,
) -> Callable[[AsyncSession], Awaitable[bool]]:
    """Compute a setup's board lock-free; the result locks and stores it if its
    pre-compute snapshot still matches, and no page drops the row and its parts."""
    kind = snapshot.kind
    table, column = SETUP_KINDS[kind].table, SETUP_KINDS[kind].owner_column
    owner_id = settings.custom_benchmark_id or settings.dataset_id
    assert owner_id is not None
    # Review (#2315, two overlapping first builds read `kept=None` and skip `_document`
    # `SCORED` hold checks) does not hold: every setup mark (`mark_setups` ->
    # `setup_boards`) inserts the placeholder row with its `board_id` in the marking
    # commit before any rebuild starts, so a marked setup with groups has `kept` here.
    kept: AnalyzeModelStats | AnalyzeDatasetModelStats | None = await session.get(
        table, settings.id, options=undeferred_page(table)
    )
    if page is not None:
        benchmark: CustomBenchmark | None = None
        if kind == "benchmark":
            assert viewer is not None
            benchmark = await session.get(CustomBenchmark, owner_id)
            assert benchmark is not None
            source = BoardSource(
                private_group_scope(owner_id, benchmark.owner_id, viewer),
                runs=True,
                counted=counted_trials(None, benchmark_id=benchmark.benchmark_id)
                if is_live_public(benchmark)
                else counted_trials(viewer),
                listed=_benchmark_listed_tasks(benchmark, viewer),
            )
        else:
            scope = (
                community_scope(owner_id)
                if viewer is None
                else creator_scope(owner_id, viewer.user_id)
            )
            source = BoardSource(
                scope,
                runs=False,
                counted=counted_trials(viewer),
                listed=_dataset_listed_tasks(owner_id, viewer),
            )
        # Model groups lists unranked rows too; `_selection` keeps complete ones only.
        trials, runs, document, inputs = await _document(
            session,
            source,
            page.items,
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
        normalized = (
            await normalize_public_task_ids(session, benchmark, compared)
            if benchmark is not None
            else list(compared)
        )
        tasks = sorted({*await _trial_tasks(session, covered)} | set(normalized))

    # Review (#2315, a save committing after `lock_and_verify_setup` lets the build
    # store a stale page) does not hold: saves take no `lock_setup` by design (PR 09)
    # and mark the board `definition` (`serves_stored_page` refuses it) while moving
    # `updated_at`, so `_stamp_built` leaves `dirty=True` for the next pass.
    async def store(writer: AsyncSession) -> bool:
        """Lock the setup and store the board if its snapshot still matches."""
        if not await lock_and_verify_setup(writer, settings.id, snapshot):
            return False
        kept = await writer.get(
            table,
            settings.id,
            options=undeferred_page(table),
            populate_existing=True,
        )
        previous = kept.computed_at if kept is not None else None
        had_page = kept is not None and kept.page is not None
        if page is None:
            if kept is not None:
                await writer.delete(kept)
                if ask_reader_rebuild and kind == "benchmark":
                    await _ask_reader_setup_rebuild(
                        writer, owner_id, settings.id, deleted=True
                    )
            return True
        row = kept or table(settings_id=settings.id)
        setattr(row, column, owner_id)
        await _keep_page(
            writer, row, page, (owner_id, settings.id, ""), covered, runs, named, tasks
        )
        await _store_board(
            writer, row, trials, runs if source.runs else [], document, inputs
        )
        if (
            ask_reader_rebuild
            and kind == "benchmark"
            and (not had_page or row.computed_at != previous)
        ):
            await _ask_reader_setup_rebuild(
                writer, owner_id, settings.id, deleted=False
            )
        return True

    return store


async def _lock_dataset(session: AsyncSession, dataset_id: UUID) -> None:
    """Take the dataset's board lock, so two rebuilds or a save take turns."""
    # Review finding shown invalid: `mark_dataset_boards` does take this key, but these
    # steps only insert rows that reference the publication, and no editor holds it FOR
    # UPDATE while waiting here. Publish inserts it new, and the one FOR UPDATE on it,
    # in the licence refresh, never takes this key.
    await _take(session, f"analyze-dataset:{dataset_id}")


async def _lock_rounds(
    session: AsyncSession, dataset_id: UUID, boards: Sequence[UUID]
) -> None:
    """Take the dataset's board lock, then its header board's mark row, before the
    header: a score marks the board first and its commit locks the header last."""
    await _lock_dataset(session, dataset_id)
    await lock_marks(session, boards)


async def _lock_dataset_group(session: AsyncSession, dataset_id: UUID) -> None:
    """Take the dataset's board lock as a group's step does, counted as lock time."""
    # Review finding shown invalid: the group step's deadlock needs an editor that holds
    # the parent row FOR UPDATE and then renumbers a row the step holds. No dataset
    # editor renumbers (`group_position` is only on benchmark group rows), so this
    # step takes no key share before its lock.
    with pass_lap("lock"):
        await _lock_dataset(session, dataset_id)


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


def _public_boards(
    dataset_id: UUID, groups: Sequence[LeaderboardGroup]
) -> sa.Select[Any]:
    """The (board id, trials, runs) of the boards of a dataset's public saved groups."""
    # Only public groups pair: a custom board is its creator's, and pairing it would
    # show its creator's runs to every reader of the public judge.
    public = [g.group_id for g in groups if g.kind == "public"]
    return (
        sa.select(
            AnalyzeDatasetStats.board_id,
            AnalyzeDatasetStats.trial_ids,
            AnalyzeDatasetStats.run_group_ids,
        )
        .where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id.in_(public),
        )
        .order_by(AnalyzeDatasetStats.group_id, AnalyzeDatasetStats.partition_id)
    )


async def _pair_dataset_judge(
    session: AsyncSession, dataset_id: UUID, groups: Sequence[LeaderboardGroup]
) -> tuple[Callable[[AsyncSession], Awaitable[None]], _JudgedRead]:
    """Pair a dataset's public group boards' graders: the write that stores them into
    its judge row, and what was read."""
    rows, read = await _judged_boards(session, _public_boards(dataset_id, groups))
    paired = await _judge_pairing(rows)

    async def store(writer: AsyncSession) -> None:
        """Store the pairing into the dataset's judge row."""
        judge = await writer.get(AnalyzeDatasetJudgeStats, dataset_id)
        await _store_judge(
            writer,
            judge or AnalyzeDatasetJudgeStats(dataset_id=dataset_id),
            judge is not None,
            paired,
        )

    return store, read


async def mark_dataset_boards(
    session: AsyncSession, dataset_id: UUID, group_ids: set[UUID] | None = None
) -> None:
    """A group save or a publish changed what a dataset's groups compare: mark their
    boards stale by definition and ask for the rebuild once the save commits."""
    if not await _sync_dataset_groups(session, dataset_id, group_ids):
        return
    if group_ids is None:
        # A publish changes the member tasks the rounds are over; a group save does not.
        await mark_boards(
            session,
            (await _dataset_header_boards(session, [dataset_id])).values(),
            DEFINITION,
        )
    request_rebuilds(session, [("dataset", dataset_id)], cause="definition")


async def _sync_dataset_groups(
    session: AsyncSession,
    dataset_id: UUID,
    group_ids: set[UUID] | None,
    *,
    rebuilding: bool = False,
) -> bool:
    """Serialize group changes before board writes and report publication."""
    await dataset_groups.lock_dataset_groups(session, dataset_id)
    await _lock_dataset(session, dataset_id)
    # A publish can change a model setup's members; a Standard group save cannot.
    if group_ids is None:
        await mark_model_group_settings(session, "dataset", dataset_id, DEFINITION)
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    groups = [] if publication is None else await _dataset_groups(session, dataset_id)
    changed = publication is not None and await dataset_groups.sync_automatic_group(
        session, dataset_id, groups
    )
    if rebuilding and not changed:
        return publication is not None
    if changed and group_ids is not None:
        group_ids = group_ids | {dataset_groups.automatic_group_id(dataset_id)}
    await _drop_unsaved_dataset_boards(session, dataset_id, groups, publication is None)
    if publication is None:
        return False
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
    return True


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
        .where(_family_in(keys))
    )
    if dataset_id is not None:
        query = query.where(CanonicalDatasetTask.dataset_id == dataset_id)
    held: dict[UUID, set[Family]] = {}
    for held_by, org, name in await session.execute(query):
        held.setdefault(held_by, set()).add((org, name))
    return dict(sorted(held.items()))


async def ask_regrade_coverage_rebuilds(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Request benchmark passes for stored non-legacy group pages missing an owner
    regrade task id from `task_ids` (STA-1554); returns how many were asked."""
    totals = LeaderboardTaskTotals
    attempt = (
        sa.func.unnest(totals.task_ids, totals.ran_task_ids)
        .table_valued(
            sa.column("slot_task_id", sa.Uuid),
            sa.column("ran_task_id", sa.Uuid),
        )
        .render_derived(name="attempt")
    )
    missing = (
        sa.select(AnalyzeGroupStats.benchmark_id)
        .select_from(AnalyzeGroupStats)
        .join(
            LeaderboardGroup,
            sa.and_(
                LeaderboardGroup.custom_benchmark_id == AnalyzeGroupStats.benchmark_id,
                LeaderboardGroup.group_id == AnalyzeGroupStats.group_id,
            ),
        )
        .join(
            totals,
            sa.and_(
                totals.owner_kind == "benchmark",
                totals.owner_id == AnalyzeGroupStats.benchmark_id,
                totals.creator == "",
            ),
        )
        .join(attempt, sa.true())
        .where(
            AnalyzeGroupStats.page_id.is_not(None),
            AnalyzeGroupStats.task_ids.is_not(None),
            sa.func.coalesce(
                LeaderboardGroup.definition["legacy"].as_boolean(), False
            ).is_(False),
            attempt.c.ran_task_id != attempt.c.slot_task_id,
            sa.not_(attempt.c.ran_task_id == sa.any_(AnalyzeGroupStats.task_ids)),
        )
        .distinct()
        .order_by(AnalyzeGroupStats.benchmark_id)
    )
    async with sessions() as session, session.begin():
        pending = list(await session.scalars(missing))
        if pending:
            request_rebuilds(
                session,
                [("benchmark", benchmark_id) for benchmark_id in pending],
                cause="regrade_coverage",
            )
    return len(pending)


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
                    request_rebuilds(
                        session, [(owner.kind, owner_id)], cause="page_backfill"
                    )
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


async def backfill_dataset_headers(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Create missing rounds headers and mark every unbuilt, unmarked header once for
    build; a failure logs an error, retries beside and returns 0."""
    try:
        return await _backfill_dataset_headers(sessions)
    except Exception:
        logger.exception("dataset header backfill failed")
        # No read marks unbuilt headers, so a failed backfill tries again.
        retry_beside(
            partial(_backfill_dataset_headers, sessions),
            "dataset header backfill",
            "dataset header backfill",
        )
        return 0


def _unenriched_rounds() -> sa.ColumnElement[bool]:
    """Find a round whose stored payload or public copy still needs enrichment."""
    row = StoredDatasetRoundRow
    enriched = sa.literal(True, JSONB)
    return sa.exists().where(
        row.dataset_id == StoredDatasetRounds.dataset_id,
        sa.or_(
            row.payload[WORKFLOW_ENRICHED].is_distinct_from(enriched),
            row.public_row[WORKFLOW_ENRICHED].is_distinct_from(enriched),
        ),
    )


async def _backfill_dataset_headers(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Create missing headers, mark unbuilt unmarked ones (preserving held score
    marks), and ask their builds."""
    async with sessions() as session, session.begin():
        created = await create_dataset_headers(session)
        unbuilt = (
            await session.execute(
                sa.select(
                    StoredDatasetRounds.dataset_id, StoredDatasetRounds.board_id
                ).where(
                    sa.or_(
                        StoredDatasetRounds.stored_at.is_(None),
                        ~sa.exists().where(
                            AnalyzeBoardPart.board_id == StoredDatasetRounds.board_id,
                            AnalyzeBoardPart.part == WORKFLOWS,
                        ),
                        _unenriched_rounds(),
                        StoredDatasetRounds.published.is_(False),
                    ),
                    ~sa.exists().where(
                        AnalyzeBoardPart.board_id == StoredDatasetRounds.board_id,
                        AnalyzeBoardPart.part == MARK,
                    ),
                )
            )
        ).all()
        if unbuilt:
            await mark_boards(session, [board_id for _, board_id in unbuilt], DATA)
            request_rebuilds(
                session,
                [("dataset", dataset_id) for dataset_id, _ in unbuilt],
                cause="dataset_header_backfill",
            )
    # Its own commit: a rebuild takes a header's mark before the header (ADR-0053).
    async with sessions() as session, session.begin():
        await refresh_task_modes(session, sa.true())
    logger.info(
        "created dataset rounds headers marked=%d headers=%d",
        len(unbuilt),
        created,
    )
    return len(unbuilt)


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
                request_rebuilds(
                    session,
                    [(owner.kind, h) for h in sorted(holders)],
                    cause="page_backfill",
                )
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
                request_rebuilds(
                    session,
                    [(kind, owner) for owner in set(owners)],
                    cause="page_backfill",
                )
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
PAGE_ROW_FIELDS = ("unfinished", "usage.retried_attempts", "competitor_kind")


def _missing_row_fields(table: str, key: str, page: str) -> str:
    """Find older row formats and pages built before enrichment, even empty ones."""
    absent = " || ".join(f"!(exists(@.{field}))" for field in PAGE_ROW_FIELDS)
    found = " OR ".join(
        f"jsonb_path_exists(s.{page}, '{path}[*] ? ({absent})')"
        for path in ("$.items", "$.incomplete")
    )
    return (
        f"SELECT s.{key} AS id FROM {table} s WHERE jsonb_typeof(s.{page}) = 'object' "
        f"AND (s.{page} -> '{WORKFLOW_ENRICHED}' IS DISTINCT FROM 'true'::jsonb "
        f"OR {found})"
    )


async def mark_pages_missing_row_fields(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Mark stored pages with missing row fields or no enrichment marker at startup."""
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


#: The keys the current build writes into every board's board-wide part; a built board
#: stored without one predates it, and `backfill_board_sections` has it rebuilt once.
BOARD_SECTIONS = (
    "usage",
    "compared",
    "tool_names",
    "full_rounds",
    "matched_intervals",
    "tested_leaders",
    "shuffled_marks",
    "rounded_ties",
    "written_calls",
    FIRST_VIEW,
    "listed_sectors",
    "team_analytics",
)
#: Marks a board whose Tools called averages by task (STA-1307). Not one of
#: `BOARD_SECTIONS`: a board without it is wrong only where repeats are uneven.
TOOLS_BY_TASK = "tools_by_task"
TEAM_COMPARISONS = "team_comparisons"
#: Marks a team board whose seat/role/task parts include individual seat scores.
TEAM_SEAT_SCORES = "team_seat_scores"
#: A declared multi-step board has tried the phase read, even before extraction.
STEP_ROLLUPS = "step_rollups"
#: The fields the current build writes into every usage round, held to the same rule: a
#: round without `retried` summed its retried attempts into its total.
USAGE_ROUND_FIELDS = ("retried", "retried_tasks")
#: The fields the current build writes into every frontier row; a board whose rows lack
#: one predates complete-only ranking (2026-11-06) or the shared-task points (STA-1223).
FRONTIER_FIELDS = ("complete", "points")
#: The fields the current build writes into every configuration; a board without them
#: left out attempts a retry (STA-1226) or a new launch (STA-1518) followed: built once.
CONFIGURATION_FIELDS = ("replaced", "relaunched")
#: The key the current build writes into every stored page; a group page without it may
#: list tasks and evidence in id order, and is rebuilt once.
SAVED_ORDER = "saved_order"


async def backfill_board_sections(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark each built board (a model setup's too) missing a section, field, median or
    page key the build writes, or `TOOLS_BY_TASK` where repeats are uneven."""
    # Group, dataset and model setup boards get these sections; a judge board's never.
    # Review finding (PR 1371, batch or cap these rebuilds) does not hold: on production
    # (read-only, 2026-11-01) the pass finds 15 boards of 9 owners, once, and this repo
    # caps nothing without a measured problem.
    # The round check (read-only, 2026-11-02) finds 13 boards: 10 group, 2 dataset and
    # 1 model, in 34 to 61 ms; a rebuilt round has the fields, so each is marked once.
    # Review finding (rebuild boards whose task rows lack `discrimination_significant`)
    # does not hold: it shipped with `task_corr_marks` (#1437), which this checked until
    # STA-110, and no stored board's scored task row lacks it (2026-12-01: 0 of 11).
    built = sa.union_all(
        sa.select(AnalyzeGroupStats.board_id), sa.select(AnalyzeDatasetStats.board_id)
    )
    absent = " || ".join(f"!(exists(@.{field}))" for field in USAGE_ROUND_FIELDS)
    unfielded = sa.cast(f"$.usage.rounds[*] ? ({absent})", JSONPATH)
    # Read-only on production (2026-11-06), when only `complete` was new: 15 of 20
    # boards, every one with a frontier, in 48 to 58 ms.
    unranked = " || ".join(f"!(exists(@.{field}))" for field in FRONTIER_FIELDS)
    unflagged = sa.cast(f"$.frontier[*] ? ({unranked})", JSONPATH)
    # A board stored while the registry gave one of these its mean holds that figure and
    # no sector `value`; a rebuilt one names every median, so each is marked once.
    medians = [{"key": key, "config_aggregate": "median"} for key in MEDIAN_KEYS]
    # Read-only on production (2026-12-22): 14 boards, each once.
    unnamed = " || ".join(f"!(exists(@.{field}))" for field in CONFIGURATION_FIELDS)
    unlisted = sa.cast(f"$.configurations[*] ? ({unnamed})", JSONPATH)
    # Read-only on production (2026-12-22): 3 of 32 boards, in 0.1 s (2.0 s uncached).
    # Review (a cell's `n` may count unread traces and look even) does not hold: a trial
    # stores `tool_calls` only when its trace was read (`called_tools`).
    uneven = (
        sa.select(AnalyzeBoardCell.config_key)
        .where(
            AnalyzeBoardCell.board_id == AnalyzeBoardPart.board_id,
            AnalyzeBoardCell.key == "tool_calls",
        )
        .group_by(AnalyzeBoardCell.config_key)
        .having(sa.func.min(AnalyzeBoardCell.n) != sa.func.max(AnalyzeBoardCell.n))
    )
    old = (
        AnalyzeBoardPart.part == BOARD_PART,
        sa.or_(
            sa.not_(AnalyzeBoardPart.content.has_all(array(BOARD_SECTIONS))),
            sa.func.jsonb_path_exists(AnalyzeBoardPart.content, unfielded),
            sa.func.jsonb_path_exists(AnalyzeBoardPart.content, unflagged),
            sa.not_(AnalyzeBoardPart.content["metrics"].contains(medians)),
            sa.func.jsonb_path_exists(AnalyzeBoardPart.content, unlisted),
            sa.and_(~AnalyzeBoardPart.content.has_key(TOOLS_BY_TASK), uneven.exists()),
            # Seat parts built before roles, named calls or seat scores rebuild once.
            sa.and_(
                holding(AnalyzeBoardPart.board_id, TEAM_SEATS_PART),
                sa.or_(
                    ~holding(AnalyzeBoardPart.board_id, TEAM_ROLES_PART),
                    ~AnalyzeBoardPart.content.has_key(TEAM_COMPARISONS),
                    ~AnalyzeBoardPart.content.has_key(TEAM_SEAT_SCORES),
                ),
            ),
            sa.and_(
                ~AnalyzeBoardPart.content.has_key(STEP_ROLLUPS),
                AnalyzeBoardPart.content["workflow_modes"].has_key("multi_step"),
            ),
            # A board built before its configurations, trials and cells were stored.
            # One naming none stores no rows (4 on production, 2026-11-04): skipped.
            sa.and_(
                ~sa.exists().where(
                    AnalyzeBoardConfig.board_id == AnalyzeBoardPart.board_id
                ),
                sa.func.jsonb_array_length(AnalyzeBoardPart.content["configurations"])
                > 0,
            ),
            # A group page stored before it carried `task_keys` gives round completion
            # no tasks to read.
            AnalyzeBoardPart.board_id.in_(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.page.is_not(None),
                    ~AnalyzeGroupStats.page.has_key("task_keys"),
                )
            ),
            # A group page stored before tasks and evidence followed the saved order.
            AnalyzeBoardPart.board_id.in_(
                sa.union_all(
                    *(
                        sa.select(table.board_id).where(
                            table.page.is_not(None), ~table.page.has_key(SAVED_ORDER)
                        )
                        for table in (AnalyzeGroupStats, AnalyzeDatasetStats)
                    )
                )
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
            request_rebuilds(
                session, await marked_owners(session, boards), cause="page_backfill"
            )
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
                request_rebuilds(
                    session,
                    [(kind, o) for o in {o for _, o in held}],
                    cause="page_backfill",
                )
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
    request_rebuilds(
        session, [("benchmark", benchmark.benchmark_id)], cause="definition"
    )


async def mark_publication_scope_boards(
    session: AsyncSession, benchmark_id: UUID
) -> None:
    """Mark every board/setup `DEFINITION` (dropping Zero keys and forcing live reads)
    and clear `StoredBenchmarkRounds` so stale pre-flip scores are never served."""
    await lock_owners(session, [benchmark_id])
    settings_ids = list(
        await session.scalars(
            sa.select(LeaderboardModelSettings.id).where(
                LeaderboardModelSettings.custom_benchmark_id == benchmark_id
            )
        )
    )
    if settings_ids:
        await mark_setups(session, "benchmark", settings_ids, DEFINITION)
    boards = list(
        await session.scalars(
            sa.union(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id == benchmark_id
                ),
                sa.select(AnalyzeJudgeStats.board_id).where(
                    AnalyzeJudgeStats.benchmark_id == benchmark_id
                ),
            )
        )
    )
    if boards:
        await mark_boards(session, boards, DEFINITION)
    await session.execute(
        sa.delete(StoredBenchmarkRounds).where(
            StoredBenchmarkRounds.benchmark_id == benchmark_id
        )
    )
    request_rebuilds(session, [("benchmark", benchmark_id)], cause="publication")


async def mark_member_boards(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    changed: Mapping[UUID, Family] | None = None,
    *,
    cause: str = "definition",
) -> None:
    """Mark the legacy group, each saved group naming a `changed` (added or dropped)
    member version or comparing its family, and every model setup, by definition."""
    await mark_member_boards_batch(
        session, [benchmark.benchmark_id], changed, cause=cause
    )


async def _member_group_definitions(
    session: AsyncSession, benchmark_ids: Collection[UUID]
) -> dict[UUID, list[dict[str, Any]]]:
    """Read each benchmark's saved group definitions in their editor order."""
    result: dict[UUID, list[dict[str, Any]]] = {key: [] for key in benchmark_ids}
    rows = await session.execute(
        sa.select(LeaderboardGroup.custom_benchmark_id, LeaderboardGroup.definition)
        .where(LeaderboardGroup.custom_benchmark_id.in_(benchmark_ids))
        .order_by(LeaderboardGroup.custom_benchmark_id, LeaderboardGroup.position)
    )
    for owner, definition in rows:
        if owner is not None:
            result[owner].append(definition)
    return result


async def mark_member_boards_batch(
    session: AsyncSession,
    benchmark_ids: Collection[UUID],
    changed: Mapping[UUID, Family] | None = None,
    *,
    cause: str = "definition",
) -> None:
    """Mark member-dependent groups and model setups across these benchmarks."""
    # Review finding shown invalid: member and score board marking live together here;
    # moving only the batch path would split their shared marking concern.
    owners = sorted(set(benchmark_ids))
    if not owners:
        return
    # A score takes these owners' locks before its marks (`mark_family_boards`), so a
    # repoint takes them before its first mark, whichever board order its marks use.
    await lock_owners(session, owners)
    settings = (
        await session.execute(
            sa.select(
                LeaderboardModelSettings.id,
                LeaderboardModelSettings.custom_benchmark_id,
            ).where(LeaderboardModelSettings.custom_benchmark_id.in_(owners))
        )
    ).all()
    if settings:
        await mark_setups(
            session, "benchmark", [row.id for row in settings], DEFINITION
        )
        request_rebuilds(
            session,
            [("benchmark", row.custom_benchmark_id) for row in settings],
            cause=cause,
        )
    changed = changed or {}
    families = set(changed.values())
    definitions = await _member_group_definitions(session, owners)
    groups = {owner: saved_groups(definitions[owner]) for owner in owners}
    task_ids = {
        task_id for saved in groups.values() for g in saved for task_id in g.task_ids
    }
    tasks = (
        list(
            await session.execute(
                sa.select(Task).where(Task.task_id == sa.any_(uuid_array(task_ids)))
            )
        )
        if families and task_ids
        else []
    )
    # Review finding answered: every group is compared in one pass, linear in groups
    # plus rows; one already marked costs one lookup, and `read_groups` parses the same
    # `task_families` for every group, so no malformed one first fails here.
    compared = _groups_compared(definitions, groups, tasks)
    affected: dict[UUID, set[UUID]] = {}
    for owner, saved in groups.items():
        for group in saved:
            held = compared[owner, group.group_id]
            if held is None or changed.keys() & set(group.task_ids) or families & held:
                affected.setdefault(owner, set()).add(group.group_id)
    if not affected:
        return

    positions = {
        (owner, group.group_id): position
        for owner in affected
        for position, group in enumerate(groups[owner])
    }
    pairs = sorted(positions)
    owner_group = (AnalyzeGroupStats.benchmark_id, AnalyzeGroupStats.group_id)
    position_rows = sa.select(
        sa.func.unnest(uuid_array(owner for owner, _ in pairs)).label("owner"),
        sa.func.unnest(uuid_array(group for _, group in pairs)).label("group_id"),
        sa.func.unnest(
            sa.literal([positions[pair] for pair in pairs], sa.ARRAY(sa.Integer))
        ).label("position"),
    ).subquery()
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == sa.any_(uuid_array(affected)),
            ~in_arrays(
                owner_group,
                uuid_array(owner for owner, _ in pairs),
                uuid_array(group for _, group in pairs),
            ),
        )
    )
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(
            AnalyzeGroupStats.benchmark_id == position_rows.c.owner,
            AnalyzeGroupStats.group_id == position_rows.c.group_id,
            AnalyzeGroupStats.group_position.is_distinct_from(position_rows.c.position),
        )
        .values(group_position=position_rows.c.position)
    )
    selected = sorted(
        (owner, group_id)
        for owner, ids in affected.items()
        for group_id in ids
        if (owner, group_id) in positions
    )
    selected_groups = in_arrays(
        owner_group,
        uuid_array(owner for owner, _ in selected),
        uuid_array(group for _, group in selected),
    )
    existing = set(
        (
            await session.execute(
                sa.select(
                    AnalyzeGroupStats.benchmark_id, AnalyzeGroupStats.group_id
                ).where(selected_groups)
            )
        )
        .tuples()
        .all()
    )
    missing = [
        {
            "benchmark_id": owner,
            "group_id": group_id,
            "partition_id": "",
            "trial_ids": [],
            "run_group_ids": [],
        }
        for owner, group_id in selected
        if (owner, group_id) not in existing
    ]
    if missing:
        await session.execute(
            insert(
                cast(sa.Table, AnalyzeGroupStats.__table__)
            ).on_conflict_do_nothing(),
            missing,
        )
    boards = await session.scalars(
        sa.select(AnalyzeGroupStats.board_id).where(selected_groups)
    )
    await mark_boards(session, boards, DEFINITION)
    judge = await session.scalars(
        sa.select(AnalyzeJudgeStats.board_id).where(
            AnalyzeJudgeStats.benchmark_id.in_(affected)
        )
    )
    await mark_boards(session, judge, DATA)
    request_rebuilds(session, [("benchmark", owner) for owner in affected], cause=cause)


async def _owner_marks(
    session: AsyncSession, boards: sa.Select[Any], owed: bool = False
) -> tuple[list[Any], dict[UUID, tuple[str, str]]]:
    """The (group, board) rows *boards* selects and their marks; *owed* keeps only the
    marks owing a pass."""
    rows = list((await session.execute(boards)).all())
    return rows, await marks_of(session, [row.board_id for row in rows], owed)


async def _remarked(
    session: AsyncSession, boards: sa.Select[Any], seen: Mapping[UUID, tuple[str, str]]
) -> bool:
    """Whether a board of this owner carries an owed mark newer than the digest *seen*;
    a going run's held score waits for its run's end, which marks the board owed."""
    rows, marks = await _owner_marks(session, boards, owed=True)
    return any(
        marks[row.board_id][0] != seen.get(row.board_id, (None,))[0]
        for row in rows
        if row.board_id in marks
    )


async def _moved(
    session: AsyncSession,
    held: Sequence[UUID],
    current: sa.Select[Any],
    seen: Mapping[UUID, tuple[str, str]],
) -> bool:
    """Whether the result is stale: a mark the pass saw is gone, or a definition mark of
    the step's boards, *held* or *current*, is new or has another digest."""
    ids = list({*held, *await session.scalars(current)})
    now, owed = await marks_of(session, ids), await marks_of(session, ids, owed=True)
    cleared = any(board in seen and board not in now for board in held)
    # A data mark over a definition one keeps its `why`, so its moved digest refuses.
    return cleared or any(
        why == DEFINITION and digest != seen.get(board, (None,))[0]
        for board, (digest, why) in owed.items()
    )


# Review finding shown invalid: no argument-count rule is set (ruff selects E, F, I, UP,
# B, SIM), `_rebuild_marked` took seven before this PR, and a state object would serve
# only these two callers, which pass the step's boards, marks and query side by side.
async def _rebuild_step(
    sessions: async_sessionmaker[AsyncSession],
    owner: tuple[str, UUID],
    step: Any,
    refresh: Callable[[AsyncSession], Awaitable[Computed]],
    boards: Iterable[UUID],
    marks: Mapping[UUID, tuple[str, str]],
    current: sa.Select[Any],
) -> RebuildPass:
    """One rebuild step: reads and compute hold no transaction, then one short store a
    stale result skips; failure keeps its marks, changed boards ask for another pass."""
    # Imported here, as `board_keys` is in `_store_keys`: it imports this module.
    from ge_api.services.run_list_rows import answer_unkeyed_runs

    held = list(boards)
    kept: set[UUID] = set()
    covered: set[UUID] = set()
    try:
        async with reading(sessions)() as read:
            # Read as the step begins, not as the pass did: a mark written since is in
            # the reads that follow, and a stale digest would refuse a current result.
            seen = await marks_of(read, held)
            token = SCORED.set(await scored_changes(read, held))
            holding = HELD.set(kept)
            covering = COVERED.set(covered)
            try:
                computed = await refresh(read)
            finally:
                COVERED.reset(covering)
                HELD.reset(holding)
                SCORED.reset(token)
        # Review finding (a failed read here fails the step) stands: so does each read
        # above, the page before it stays up until the retry, and a page stored without
        # its keys would be withdrawn from every open board.
        await answer_unkeyed_runs(sessions, covered)
        async with sessions() as session, session.begin():
            await computed.lock(session)
            # A cleared mark or a moved definition makes the result stale: store none.
            # A moved data mark is stored over, and stays for the next pass.
            if await _moved(session, held, current, seen):
                return RebuildPass()
            # A removed group leaves no mark on a judge row not yet built, so the check
            # reads the boards instead: a changed set drops the result and asks again.
            if computed.fresh is not None and not await computed.fresh(session):
                return RebuildPass(again=True)
            await computed.store(session)
            for board in held:
                if board not in seen:
                    continue
                # Cleared only if the digest is still the one the step saw.
                settle = hold_mark if board in kept else clear_mark
                await settle(session, board, seen[board][0])
    except Exception as exc:
        logger.warning(
            "analyze board rebuild failed kind=%s owner=%s step=%s type=%s error=%s",
            *owner,
            step,
            type(exc).__name__,
            exc,
        )
        # A judge pairing runs on its groups' marks, which their steps cleared: mark
        # its boards, so the rerun after this failure runs the step again.
        unmarked = [board for board in held if board not in marks]
        if unmarked:
            async with sessions() as session, session.begin():
                await mark_boards(session, unmarked)
        return RebuildPass(failed=True)
    return RebuildPass()


@dataclass(frozen=True, slots=True)
class Outside:
    """What lies outside one saved group now: its `OUTSIDE` counts and, for a benchmark
    group, every run the owner sees and its regraded task versions."""

    counts: dict[str, int]
    runs: list[UUID] | None = None
    compared: tuple[UUID, ...] | None = None
    regraded: frozenset[UUID] | None = None

    def over(self, exclusions: Mapping[str, int] | None) -> dict[str, int]:
        """*exclusions* with these counts in place of its own outside ones."""
        own = {k: n for k, n in (exclusions or {}).items() if k not in OUTSIDE}
        return own | self.counts

    def named(self, row: Any) -> list[UUID]:
        """The runs *row*'s page names with these counts, as its rebuild names them."""
        if self.runs is None:
            return list(row.named_run_group_ids or ())
        return sorted({*self.runs, *row.run_group_ids})

    def tasks(
        self,
        row: Any,
        *,
        task_keys: Sequence[Any] | None = None,
        covered_tasks: Collection[UUID] = (),
    ) -> list[UUID]:
        """The tasks *row*'s page covers, keeping its own tasks and current regrades."""
        if self.regraded is None:
            return list(row.task_ids or ())
        keys = (
            row.page.get("task_keys") or ()
            if task_keys is None and isinstance(getattr(row, "page", None), Mapping)
            else (task_keys or ())
        )
        return sorted(
            {*(self.compared or ()), *map(UUID, keys), *covered_tasks, *self.regraded}
        )


@dataclass(frozen=True, slots=True)
class Recount:
    """How a pass recounts one kind of owner's unmarked groups: their stored table, the
    read of what lies outside them, and the lock a group's page is written under."""

    table: type[AnalyzeGroupStats] | type[AnalyzeDatasetStats]
    outside: Callable[[AsyncSession, Sequence[Any]], Awaitable[dict[UUID, Outside]]]
    lock: Callable[[AsyncSession, UUID], Awaitable[None]]


async def _benchmark_outside(
    benchmark_id: UUID,
    session: AsyncSession,
    groups: Sequence[LeaderboardComparisonGroup],
) -> dict[UUID, Outside]:
    """Each group's `Outside` as the benchmark's owner sees it, from one count over its
    attempts; none while its owner is gone."""
    from ge_api.services.leaderboard_totals import owner_attempts

    benchmark = await session.get(CustomBenchmark, benchmark_id)
    if benchmark is None:
        return {}
    owner = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    counted = await owner_attempts(
        session, ("benchmark", benchmark_id, ""), include_regrades=True
    )
    if owner is None or counted is None:
        return {}
    # The runs, their attempts and regraded task versions come from one statement,
    # so no run or regrade version is counted that the page's coverage omits.
    held = counted.subquery("held_attempts")
    found = (
        await session.execute(
            sa.select(
                RunGroup.group_id,
                held.c.org,
                held.c.name,
                held.c.attempts,
                held.c.regraded_task_ids,
            )
            .outerjoin(held, held.c.round_pool == sa.cast(RunGroup.group_id, sa.Text))
            .where(*visible_run_scope(benchmark, owner))
        )
    ).all()
    attempts = [
        (str(run), None if org is None else (org, name), count or 0)
        for run, org, name, count, _regraded in found
    ]
    runs = sorted({run for run, *_ in found})
    regraded = frozenset(
        task_id for *_prefix, task_ids in found for task_id in (task_ids or ())
    )
    definitions = saved_definitions(
        await benchmark_owner(benchmark).definitions(session)
    )
    by_task = {row[0].task_id: row for row in await _group_tasks(session, groups)}
    members = await benchmark_member_families(session, benchmark)
    outside = {}
    for group in groups:
        # Review finding shown invalid (a task hidden from the owner must not count as
        # selected): `group_page` filters no family by visibility either, it refuses
        # the whole group (`group_unavailable`).
        chosen = selected_families(definitions, group, group_rows(group, by_task))
        kept = without_removed_members(group, chosen, members).task_ids
        compared = tuple(
            await normalize_public_task_ids(session, benchmark, kept, families=chosen)
        )
        families = {chosen[task] for task in kept if task in chosen}
        selected = group.run_group_ids
        outside[group.group_id] = Outside(
            outside_exclusions(
                attempts,
                families,
                None if selected is None else set(map(str, selected)),
            ),
            runs,
            compared=compared,
            regraded=regraded,
        )
    return outside


async def _dataset_outside(
    dataset_id: UUID, session: AsyncSession, groups: Sequence[LeaderboardGroup]
) -> dict[UUID, Outside]:
    """Each dataset group's `Outside`, from one count per pool the groups read: the
    community's, and each custom group's creator's."""
    from ge_api.services.leaderboard_totals import owner_attempts

    pools: dict[str, list[LeaderboardGroup]] = {}
    for group in groups:
        pools.setdefault(_dataset_builder(group) or "", []).append(group)
    outside = {}
    for creator, held in pools.items():
        counted = await owner_attempts(session, ("dataset", dataset_id, creator))
        if counted is None:
            continue
        attempts = [
            (pool, (org, name), count)
            for pool, org, name, count in (await session.execute(counted)).all()
        ]
        for group in held:
            counts = outside_exclusions(
                attempts, _compared_families(group), None, run_pools=False
            )
            outside[group.group_id] = Outside(counts)
    return outside


async def _recount_groups(
    sessions: async_sessionmaker[AsyncSession],
    owner: tuple[str, UUID],
    recount: Recount,
    groups: Mapping[UUID, Any],
    boards: Sequence[UUID],
) -> RebuildPass:
    """Bring the unmarked *groups*' stored *boards* to what lies outside them now, which
    marks none of them; nothing is scored, and a page already right is not written."""
    table, done = recount.table, RebuildPass()
    try:
        async with reading(sessions)() as read:
            # The pages first: one replaced since then is newer than the count.
            stored = (
                await read.execute(
                    sa.select(
                        table.group_id,
                        table.board_id,
                        table.page_id,
                        table.page["exclusions"].label("exclusions"),
                        table.page["task_keys"].label("task_keys"),
                        table.named_run_group_ids,
                        table.run_group_ids,
                        table.task_ids,
                        table.trial_ids,
                        table.page_trial_ids,
                    ).where(
                        table.board_id == sa.any_(uuid_array(boards)),
                        table.page_id.is_not(None),
                    )
                )
            ).all()
            found = await recount.outside(read, list(groups.values())) if stored else {}
            extra_rows = [
                row
                for row in stored
                if (now := found.get(row.group_id)) is not None
                and now.regraded is not None
                and set(row.task_ids or ())
                - {*(now.compared or ()), *map(UUID, row.task_keys or ())}
            ]
            trial_tasks: dict[UUID, UUID] = {}
            if extra_rows:
                covered_ids = sorted(
                    {
                        trial_id
                        for row in extra_rows
                        for trial_id in (
                            row.trial_ids
                            if row.page_trial_ids is None
                            else row.page_trial_ids
                        )
                    }
                )
                if covered_ids:
                    trial_tasks = {
                        trial_id: task_id
                        for trial_id, task_id in await read.execute(
                            sa.select(Trial.trial_id, Trial.task_id).where(
                                Trial.trial_id == sa.any_(uuid_array(covered_ids))
                            )
                        )
                    }
        moved: dict[UUID, dict[UUID, tuple[Any, Any, list[UUID]]]] = {}
        for row in stored:
            now = found.get(row.group_id)
            if now is None:
                continue
            covered = (
                row.trial_ids if row.page_trial_ids is None else row.page_trial_ids
            )
            want_tasks = now.tasks(
                row,
                task_keys=row.task_keys,
                covered_tasks={
                    trial_tasks[tid] for tid in covered if tid in trial_tasks
                },
            )
            if (
                now.over(row.exclusions) != (row.exclusions or {})
                or now.named(row) != list(row.named_run_group_ids or ())
                or want_tasks != list(row.task_ids or ())
            ):
                seen = moved.setdefault(row.group_id, {})
                seen[row.board_id] = (row.page_id, row.exclusions, want_tasks)
    except Exception as exc:
        return _recount_failed(owner, "recount", exc)
    for group_id, seen in moved.items():
        # Each group on its own, so one that cannot be written stops no other.
        try:
            async with sessions() as session, session.begin():
                await recount.lock(session, group_id)
                done |= await _store_outside(
                    session, table, owner[1], seen, found[group_id]
                )
        except Exception as exc:
            done |= _recount_failed(owner, group_id, exc)
    return done


def _recount_failed(owner: tuple[str, UUID], step: Any, exc: Exception) -> RebuildPass:
    """Log a recount's failed *step* as a rebuild's is logged, and fail the pass."""
    # Review finding (a failed recount marks no board, so its counts stay old) does not
    # hold: the workflow runs a failed pass again after 30 s, seen with a lock timeout
    # and a dropped connection, and each pass recounts every unmarked group. A CLI
    # command's pass only logs: its counts wait for the owner's next pass.
    logger.warning(
        "analyze board rebuild failed kind=%s owner=%s step=%s type=%s error=%s",
        *owner,
        step,
        type(exc).__name__,
        exc,
    )
    return RebuildPass(failed=True)


async def _store_outside(
    session: AsyncSession,
    table: type[AnalyzeGroupStats] | type[AnalyzeDatasetStats],
    owner_id: UUID,
    seen: Mapping[UUID, tuple[Any, Any, list[UUID]]],
    now: Outside,
) -> RebuildPass:
    """Write *now* over one locked group's pages *seen* as (page id, counts, tasks),
    updating its named runs, task ids and keys; a marked or moved page is left alone."""
    if await marks_of(session, list(seen)):
        return RebuildPass()
    rows: Iterable[AnalyzeGroupStats | AnalyzeDatasetStats] = await session.scalars(
        sa.select(table)
        .options(*undeferred_page(table))
        .where(table.board_id == sa.any_(uuid_array(seen)), table.page_id.is_not(None))
        .order_by(table.board_id)
    )
    again = False
    for row in rows:
        # A copy: evidence is restored into it in place, and the row must see a change.
        page = deepcopy(row.page)
        seen_page_id, seen_exclusions, tasks = seen[row.board_id]
        if page is None or (row.page_id, page.get("exclusions")) != (
            seen_page_id,
            seen_exclusions,
        ):
            continue
        page["exclusions"] = now.over(page.get("exclusions"))
        named = now.named(row)
        tasks_moved = tasks != list(row.task_ids or ())
        if named == list(row.named_run_group_ids or ()) and not tasks_moved:
            row.page = page
            continue
        # Evidence is named by the page's id, which covers the runs and tasks the owner
        # sees now, as `_keep_page` derives it: only a benchmark group's can move.
        if not await restore_evidence(session, row.board_id, page, row.page_id):
            await mark_boards(session, [row.board_id])
            again = True
            continue
        covered = row.trial_ids if row.page_trial_ids is None else row.page_trial_ids
        row.named_run_group_ids = named
        row.task_ids = tasks
        row.page_id = page_id_for(
            owner_id,
            row.group_id,
            row.partition_id,
            covered,
            row.run_group_ids,
            now.runs or (),
            tasks,
        )
        parts = split_evidence(page, row.page_id)
        row.page = page
        if tasks_moved:
            row.scores_updating, row.scores_stale = await scores_state(session, tasks)
        await session.flush()
        await store_evidence(session, row.board_id, parts)
        await _store_keys(session, row)
    return RebuildPass(again=again)


async def _rebuild_marked(
    sessions: async_sessionmaker[AsyncSession],
    owner: tuple[str, UUID],
    boards: tuple[sa.Select[Any], sa.Select[Any]],
    read_saved: Callable[[AsyncSession], Awaitable[Sequence[Any]]],
    refresh_group: Callable[[Any, AsyncSession], Awaitable[Computed]],
    refresh_judge: Callable[[AsyncSession], Awaitable[Computed]],
    recount: Recount,
    judge_always: bool = False,
) -> RebuildPass:
    """Rebuild an owner's marked or missing group boards one commit each, recount the
    others, then pair its judge, saying whether a mark arrived or a step failed."""
    groups, judges = boards
    group_boards, judge_boards = groups.subquery(), judges.subquery()
    async with sessions() as session:
        rows, marks = await _owner_marks(session, groups)
        judge_rows, judge_marks = await _owner_marks(session, judges)
        pass_marks(marks)
        pass_marks(judge_marks)
        # After the marks: a mark seen here has its group in this list, and a save this
        # read missed moves or adds a mark, which keeps it and runs one more pass.
        saved = await read_saved(session)
    held: dict[UUID, list[UUID]] = {}
    for row in rows:
        held.setdefault(row.group_id, []).append(row.board_id)
    done = RebuildPass()
    unmarked: dict[UUID, Any] = {}
    for group in saved:
        ids = held.get(group.group_id, [])
        if ids and not any(board in marks for board in ids):
            # A legacy group compares every task, so nothing lies outside it.
            if not getattr(group, "legacy", False):
                unmarked[group.group_id] = group
            continue
        refresh = partial(refresh_group, group)
        # Review finding shown invalid: `groups` counts steps run, so a failed step
        # still counts; `partitions` below `groups` is how its line shows one.
        pass_count("groups")
        with pass_lap("groups"):
            now = sa.select(group_boards.c.board_id).where(
                group_boards.c.group_id == group.group_id
            )
            step = _rebuild_step(
                sessions, owner, group.group_id, refresh, ids, marks, now
            )
            done |= await step
    # Review finding shown invalid (readers' own pages keep old counts): a run change
    # moves the generation those are built at, and the pass then builds them whole.
    if unmarked:
        outside = [board for group in unmarked for board in held[group]]
        with pass_lap("recount"):
            done |= await _recount_groups(sessions, owner, recount, unmarked, outside)
    if marks or judge_marks or not judge_rows or judge_always:
        ids = [row.board_id for row in judge_rows]
        with pass_lap("judge"):
            step = _rebuild_step(
                sessions,
                owner,
                "judge",
                refresh_judge,
                ids,
                judge_marks,
                sa.select(judge_boards.c.board_id),
            )
            done |= await step
    seen = {**marks, **judge_marks}
    async with sessions() as session:
        again = await _remarked(session, groups, seen) or await _remarked(
            session, judges, seen
        )
    return done | RebuildPass(again)


async def _refresh_benchmark_group(
    benchmark_id: UUID, group: Any, session: AsyncSession
) -> Computed:
    """Rebuild one group as the benchmark's owner; with no owner the step fails, so the
    board keeps its mark."""
    current = await session.get(CustomBenchmark, benchmark_id)
    if current is None:
        return Computed(
            partial(_lock_group, benchmark_id=benchmark_id, group_id=group.group_id),
            _nothing,
        )
    owner = await DatabasePrincipalRepository.read_principal(session, current.owner_id)
    if owner is None:
        raise AnalyzeStatsUnavailable("the benchmark's owner is gone")
    return await _refresh_group(session, current, owner, group)


async def _store_benchmark_rounds(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> RebuildPass:
    """Read the benchmark's rounds with no transaction held, then write them in one
    commit; a failure keeps the previous rows."""
    try:
        async with reading(sessions)() as read:
            written = await _read_stored_rounds(read, benchmark_id)
        if written is not None:
            async with sessions() as session, session.begin():
                await _write_stored_rounds(session, benchmark_id, written)
    except Exception as exc:
        logger.warning(
            "analyze board rebuild failed kind=%s owner=%s step=%s type=%s error=%s",
            "benchmark",
            benchmark_id,
            "rounds",
            type(exc).__name__,
            exc,
        )
        return RebuildPass(failed=True)
    return RebuildPass()


async def _read_stored_rounds(
    session: AsyncSession, benchmark_id: UUID
) -> StoredRoundsWrite | None:
    """The rounds to store for the benchmark, none once it is gone; a missing owner
    raises before the delete."""
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    if benchmark is None:
        return None
    owner = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    if owner is None:
        raise AnalyzeStatsUnavailable("the benchmark's owner is gone")
    return await rounds_for_store(session, benchmark, owner)


async def _write_stored_rounds(
    session: AsyncSession, benchmark_id: UUID, written: StoredRoundsWrite
) -> None:
    """Replace the benchmark's stored rounds with the ones read, unless it was deleted
    after the read; its row is key-shared first, as the board steps take it."""
    if not await _share_benchmark(session, benchmark_id):
        # Nothing stored, nothing to wake: before this check the failed insert rolled
        # back its notify too, and a read finding the benchmark gone skips it likewise.
        return
    await session.execute(
        sa.delete(StoredBenchmarkRounds).where(
            StoredBenchmarkRounds.benchmark_id == benchmark_id
        )
    )
    await session.flush()
    session.add(
        StoredBenchmarkRounds(
            benchmark_id=benchmark_id,
            unattributed_failures=written.unattributed,
            trial_ids=written.trial_ids,
            run_group_ids=written.run_group_ids,
            named_run_group_ids=written.named_run_group_ids,
            task_ids=written.task_ids,
            page_trial_ids=written.page_trial_ids,
            coverage_group_ids=written.coverage_group_ids,
            coverage_group_revisions=written.coverage_group_revisions,
            coverage_omissions=written.coverage_omissions,
        )
    )
    await session.flush()
    session.add_all(
        StoredBenchmarkRoundRow(
            benchmark_id=benchmark_id,
            config_digest=source.config_digest,
            round_pool=source.round_pool,
            round_number=source.read.round_number,
            group_id=source.read.group_id,
            complete=source.read.complete,
            score=source.read.score,
            completed_at=source.read.completed_at,
            payload=source.read.model_dump(mode="json"),
        )
        for source in written.sources
    )
    # An open Run scores tab waits on this subject; the commit is what wakes it.
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, "scores")))


async def rebuild_benchmark(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> RebuildPass:
    """Rebuild a custom benchmark's setups, marked boards and judge pairing, then store
    its rounds; each step commits alone, and a listing reads a setup."""

    async def read_saved(session: AsyncSession) -> list[Any]:
        """The benchmark's saved groups by id, none once it is gone."""
        benchmark = await session.get(CustomBenchmark, benchmark_id)
        if benchmark is None:
            return []
        stored = await benchmark_owner(benchmark).definitions(session)
        return sorted(saved_groups(stored), key=lambda g: g.group_id)

    refresh_group = partial(_refresh_benchmark_group, benchmark_id)

    async def refresh_judge(session: AsyncSession) -> Computed:
        """Re-pair the benchmark's graders, if it is still there."""
        current = await session.get(CustomBenchmark, benchmark_id)
        if current is None:
            return Computed(partial(_lock_judge, benchmark_id=benchmark_id), _nothing)
        return await _refresh_judge(session, current)

    # Setups first: a setup's build reads no group or judge board, and its stamp asks
    # the listing's refresh, which a hung group step after it no longer delays (#2008).
    # Review (PR 07, a failed setup read now skips the group boards) does not hold:
    # a failed read in the group step skipped the setups before; items fail alone.
    # Review (PR 07, the listing reads boards built after the stamp) does not hold: it
    # reads only the setup's board (`_stored_measures`) and live rows.
    # Review (PR 07, a score landing in a hung group step waits for its setup) does not
    # hold as a defect: the hung attempt ends at its 30-minute limit and the next one
    # builds setups first; the private pass's own speed is outside PR 07's spec.
    with pass_lap("setups"):
        setups = await rebuild_model_group_settings(sessions, "benchmark", benchmark_id)
    remarked = await _rebuild_marked(
        sessions,
        ("benchmark", benchmark_id),
        (
            sa.select(AnalyzeGroupStats.group_id, AnalyzeGroupStats.board_id).where(
                AnalyzeGroupStats.benchmark_id == benchmark_id,
                holding(AnalyzeGroupStats.board_id, BOARD_PART, MARK),
            ),
            sa.select(AnalyzeJudgeStats.benchmark_id, AnalyzeJudgeStats.board_id).where(
                AnalyzeJudgeStats.benchmark_id == benchmark_id
            ),
        ),
        read_saved,
        refresh_group,
        refresh_judge,
        Recount(
            AnalyzeGroupStats,
            partial(_benchmark_outside, benchmark_id),
            lambda session, group_id: _lock_group(session, benchmark_id, group_id),
        ),
    )
    with pass_lap("rounds"):
        stored = await _store_benchmark_rounds(sessions, benchmark_id)
    # The readers' answer owes a rebuild for each routed change, with a board or none.
    from ge_api.services.reader_changes import store_reader_debt
    from ge_api.services.reader_group_pages import store_reader_group_pages

    with pass_lap("readers"):
        readers = await store_reader_debt(sessions, benchmark_id)
    # Built from the answer the reader step just left, as ordinary readers see it.
    with pass_lap("reader_pages"):
        pages = await store_reader_model_pages(sessions, benchmark_id)
        pages |= await store_reader_group_pages(sessions, benchmark_id)
    return remarked | setups | stored | readers | pages


def reader_page_stamp(benchmark_id: UUID, settings_id: UUID) -> sa.Select[Any]:
    """What a setup's readers' page is built on, in one read: the readers' answer
    (generation, base generation) and the owner's page build; no row unless fresh."""
    from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
    from ge_api.services.reader_changes import reader_fresh

    manifest = LeaderboardTotalsAudience
    owner_build = (
        sa.select(AnalyzeModelStats.computed_at)
        .where(AnalyzeModelStats.settings_id == settings_id)
        .scalar_subquery()
    )
    return sa.select(manifest.generation, manifest.base_generation, owner_build).where(
        manifest.benchmark_id == benchmark_id,
        manifest.audience == ORDINARY_AUDIENCE,
        reader_fresh(benchmark_id),
    )


def enriched_reader_page(table: type[StoredPage]) -> sa.ColumnElement[bool]:
    """Keep blank reader partitions and pages built with workflow enrichment."""
    return sa.or_(
        table.page.is_(None),
        sa.func.jsonb_typeof(table.page) == "null",
        table.page[WORKFLOW_ENRICHED].is_not_distinct_from(
            sa.literal_column("'true'::jsonb")
        ),
    )


def unbuilt_reader_pages() -> sa.Select[tuple[UUID]]:
    """Find owner setup pages with an ordinary audience and a missing or stale
    reader copy, including copies built before workflow enrichment."""
    # Review finding (ask only fresh answers) shown invalid: a pass started here while
    # the answer is not fresh builds nothing and changes no page, at most once per
    # process start, which is the start pass recovery CLAUDE.md Code rule 11 allows.
    from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE

    manifest, owner, reader = (
        LeaderboardTotalsAudience,
        AnalyzeModelStats,
        AnalyzeReaderModelStats,
    )
    return (
        sa.select(owner.benchmark_id)
        .where(
            owner.page.is_not(None),
            sa.exists().where(
                manifest.benchmark_id == owner.benchmark_id,
                manifest.audience == ORDINARY_AUDIENCE,
                ~sa.exists()
                .where(
                    reader.settings_id == owner.settings_id,
                    reader.reader_generation == manifest.generation,
                    reader.base_generation == manifest.base_generation,
                    reader.owner_computed_at == owner.computed_at,
                    enriched_reader_page(reader),
                )
                .correlate(owner, manifest),
            ),
        )
        .distinct()
    )


async def store_reader_model_pages(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> RebuildPass:
    """Build a benchmark's setup as its ordinary readers see it, unless it is built on
    the current answer and owner build; a failure fails the pass."""
    from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
    from ge_api.services.leaderboard_model_groups import build_reader_model_page
    from ge_api.services.reader_page_grants import store_reader_page_grants

    built_on = (
        AnalyzeReaderModelStats.reader_generation,
        AnalyzeReaderModelStats.base_generation,
        AnalyzeReaderModelStats.owner_computed_at,
    )
    settings_id: UUID | None = None
    try:
        async with reading(sessions)() as read:
            settings_id = await read.scalar(
                sa.select(LeaderboardModelSettings.id).where(
                    LeaderboardModelSettings.custom_benchmark_id == benchmark_id
                )
            )
            if settings_id is None:
                return RebuildPass()
            stamp_of = reader_page_stamp(benchmark_id, settings_id)
            stamp = (await read.execute(stamp_of)).first()
            kept = (
                await read.execute(
                    sa.select(*built_on).where(
                        AnalyzeReaderModelStats.settings_id == settings_id,
                        enriched_reader_page(AnalyzeReaderModelStats),
                    )
                )
            ).first()
            benchmark = await read.get(CustomBenchmark, benchmark_id)
            if stamp is None or benchmark is None or tuple(kept or ()) == tuple(stamp):
                return RebuildPass()
            built = await build_reader_model_page(read, benchmark)
            if built is None:
                # Not fresh: the change still waiting asks for the next pass.
                return RebuildPass()
            covered, runs = _carried((), built.page.items if built.page else [])
            tasks = sorted({*await _trial_tasks(read, covered), *built.compared})
        async with sessions() as session, session.begin():
            if not await _share_benchmark(session, benchmark_id):
                return RebuildPass()
            await lock_owners(session, [benchmark_id])
            await lock_setup(session, settings_id)
            current = (await session.execute(stamp_of)).first()
            if current is None:
                # Benchmark gone or answer no longer fresh; waiting changes ask next.
                return RebuildPass()
            if tuple(current) != tuple(stamp):
                # A newer fresh stamp committed; retry in case its writer asked no pass.
                return RebuildPass(again=True)
            row = await session.get(AnalyzeReaderModelStats, settings_id)
            if row is None:
                row = AnalyzeReaderModelStats(
                    settings_id=settings_id, benchmark_id=benchmark_id
                )
                session.add(row)
            row.trial_ids, row.run_group_ids = covered, runs
            if built.page is None:
                # Kept with its stamp, so a start pass does not ask for it again, and
                # with nothing of a previous page left to grant or flag.
                row.page = row.page_id = row.evidence_parts = row.page_orders = None
                row.task_ids, row.page_trial_ids, row.named_run_group_ids = [], [], []
                row.scores_updating = row.scores_stale = False
            else:
                await _keep_page(
                    session,
                    row,
                    built.page,
                    (benchmark_id, settings_id, ""),
                    covered,
                    runs,
                    runs,
                    tasks,
                    audience=ORDINARY_AUDIENCE,
                )
            row.reader_generation, row.base_generation, row.owner_computed_at = stamp
            row.computed_at = sa.func.now()
            if row.page_id is not None:
                await store_reader_page_grants(
                    session, benchmark_id, AnalyzeReaderModelStats
                )
    except Exception as exc:
        logger.warning(
            "reader model page failed benchmark=%s setup=%s type=%s error=%s",
            benchmark_id,
            settings_id,
            type(exc).__name__,
            exc,
        )
        return RebuildPass(failed=True)
    return RebuildPass()


async def _refresh_dataset_group_saved(
    dataset_id: UUID, group: Any, session: AsyncSession
) -> Computed:
    """Rebuild one group as saved and published now: its definition and version are read
    here, as a custom group's are, and a save since moves its mark."""
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    saved = (
        {}
        if publication is None
        else {g.group_id: g for g in await _dataset_groups(session, dataset_id)}
    )
    if publication is None or group.group_id not in saved:
        return Computed(partial(_lock_dataset_group, dataset_id=dataset_id), _nothing)
    return await _refresh_dataset_group(
        session, dataset_id, saved[group.group_id], publication.version
    )


async def _rebuild_rounds_header(
    sessions: async_sessionmaker[AsyncSession], dataset_id: UUID
) -> RebuildPass:
    """Score the dataset's rounds when marked, withdrawn or without public rows, no
    transaction open, then write them in one commit unless `withdrawal_seq` moved."""
    header = sa.select(
        StoredDatasetRounds.dataset_id,
        StoredDatasetRounds.board_id,
        StoredDatasetRounds.published,
        StoredDatasetRounds.public_rows,
    ).where(StoredDatasetRounds.dataset_id == dataset_id)
    async with sessions() as session:
        rows, marks = await _owner_marks(session, header)
    pass_marks(marks)
    needs_publish = any(not (row.published and row.public_rows) for row in rows)
    if not marks and not needs_publish:
        # A re-indexed task asks with no mark, since it moves no round.
        # Review finding (a re-index beside a mark leaves stale modes) shown invalid:
        # the marked path's store writes them with the rows, and a store that `fresh`
        # refuses keeps its mark and asks for another pass.
        try:
            async with sessions() as session, session.begin():
                await refresh_task_modes(
                    session, StoredDatasetRounds.dataset_id == dataset_id
                )
        except Exception as exc:
            logger.warning(
                "dataset task modes refresh failed dataset=%s type=%s error=%s",
                dataset_id,
                type(exc).__name__,
                exc,
            )
            return RebuildPass(failed=True)
        return RebuildPass()
    boards = [row.board_id for row in rows]

    async def refresh(session: AsyncSession) -> Computed:
        """Capture `withdrawal_seq` before scoring; skip store if it moves first."""
        pre_seq = await session.scalar(
            sa.select(StoredDatasetRounds.withdrawal_seq).where(
                StoredDatasetRounds.dataset_id == dataset_id
            )
        )
        publication = await session.get(CanonicalDatasetPublication, dataset_id)
        built = (
            None
            if publication is None
            else await dataset_rounds_for_store(session, dataset_id)
        )

        async def fresh(writer: AsyncSession) -> bool:
            """Lock the header after `_lock_rounds` and check `withdrawal_seq`."""
            if (
                built is None
                or await writer.get(CanonicalDatasetPublication, dataset_id) is None
            ):
                return True
            current_seq = await _lock_header(writer, dataset_id)
            return pre_seq is None or current_seq == int(pre_seq)

        async def store(writer: AsyncSession) -> None:
            """Write the rounds, none if the dataset is unpublished once locked."""
            if (
                built is not None
                and await writer.get(CanonicalDatasetPublication, dataset_id)
                is not None
            ):
                await write_dataset_rounds(writer, dataset_id, built)

        return Computed(
            partial(_lock_rounds, dataset_id=dataset_id, boards=boards),
            store,
            fresh=fresh,
        )

    with pass_lap("rounds"):
        done = await _rebuild_step(
            sessions,
            ("dataset", dataset_id),
            "rounds",
            refresh,
            boards,
            marks,
            sa.select(header.subquery().c.board_id),
        )
    async with sessions() as session:
        again = await _remarked(session, header, marks)
    return done | RebuildPass(again)


async def rebuild_dataset(
    sessions: async_sessionmaker[AsyncSession], dataset_id: UUID
) -> RebuildPass:
    """Its creators' totals, then as `rebuild_benchmark` for a public dataset: marked
    rounds header, marked or missing group boards, each in its own commit, and judge."""

    async def read_saved(session: AsyncSession) -> list[LeaderboardGroup]:
        """The dataset's saved groups, none once it is unpublished."""
        if await session.get(CanonicalDatasetPublication, dataset_id) is None:
            return []
        return await _dataset_groups(session, dataset_id)

    refresh_group = partial(_refresh_dataset_group_saved, dataset_id)

    async def refresh_judge(session: AsyncSession) -> Computed:
        """Re-pair the judge while published; its store drops unsaved groups' boards."""
        saved = await read_saved(session)
        publication = await session.get(CanonicalDatasetPublication, dataset_id)
        pair, read = (
            (None, ([], {}))
            if publication is None
            else await _pair_dataset_judge(session, dataset_id, saved)
        )

        async def fresh(writer: AsyncSession) -> bool:
            """Whether the public groups' boards, trial and run lists and judged parts
            are those the pairing read."""
            now = await read_saved(writer)
            return read == await _judged_now(writer, _public_boards(dataset_id, now))

        async def store(writer: AsyncSession) -> None:
            """Drop the boards of groups unsaved as the lock leaves them, so one saved
            meanwhile keeps its placeholder, then store the pairing."""
            now = await read_saved(writer)
            published = await writer.get(CanonicalDatasetPublication, dataset_id)
            await _drop_unsaved_dataset_boards(
                writer, dataset_id, now, published is None
            )
            if pair is not None and published is not None:
                await pair(writer)

        return Computed(partial(_lock_dataset, dataset_id=dataset_id), store, fresh)

    # Review finding (STA-254 pre-push, totals first delay the header for no reader)
    # does not hold: STA-155's boards read these rows, so they commit first, and the
    # step is two reads unless a creator's private families changed; the header still
    # precedes the boards, so a hung group step cannot delay its rows.
    with pass_lap("totals"):
        totals = await _rebuild_creator_totals(sessions, dataset_id)
    rounds = await _rebuild_rounds_header(sessions, dataset_id)
    async with sessions() as session, session.begin():
        unpublished = not await _sync_dataset_groups(
            session, dataset_id, set(), rebuilding=True
        )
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
        Recount(
            AnalyzeDatasetStats,
            partial(_dataset_outside, dataset_id),
            lambda session, _group_id: _lock_dataset_group(session, dataset_id),
        ),
        judge_always=unpublished,
    )
    with pass_lap("setups"):
        setups = await rebuild_model_group_settings(sessions, "dataset", dataset_id)
    return remarked | setups | rounds | totals


async def _rebuild_creator_totals(
    sessions: async_sessionmaker[AsyncSession], dataset_id: UUID
) -> RebuildPass:
    """Store the dataset creators' private families with no totals, after their save
    commits; a failure fails the pass, so the workflow reruns it."""
    # Review finding (#3247, this import closes a cycle with leaderboard_totals) does
    # not hold as a defect: a deferred import is this module's way across that edge
    # (`mark_family_boards` defers score_projection), and moving BOARD_OWNERS out is a
    # move of its own under Git rule 3, as the #2716 note at `mark_family_boards` says.
    from ge_api.services.leaderboard_totals import store_new_creators

    # Review finding (STA-255 pre-push, each pass re-stores an empty creator) no longer
    # holds: a creator with no private trial has no family to store (STA-254).
    try:
        await store_new_creators(sessions, dataset_id)
    except Exception as exc:
        logger.warning(
            "analyze board rebuild failed kind=%s owner=%s step=%s type=%s error=%s",
            "dataset",
            dataset_id,
            "totals",
            type(exc).__name__,
            exc,
        )
        return RebuildPass(failed=True)
    return RebuildPass()


@dataclass(frozen=True, slots=True)
class BoardOwner:
    """One kind of stored board (custom benchmarks or public datasets): who holds a task
    family, the boards a change makes stale, and the kind's tables and owner column."""

    kind: str
    holdings: Callable[
        [AsyncSession, Iterable[Family], UUID | None],
        Awaitable[dict[UUID, set[Family]]],
    ]
    #: Each holder's boards a change on these families makes stale; with a holder's
    #: `CountedBy`, only the boards whose builder may count the change's jobs.
    affected: Callable[
        [AsyncSession, Mapping[UUID, CountedBy | None], set[Family]],
        Awaitable[dict[UUID, list[UUID]]],
    ]
    #: Rebuild the owner's marked boards, each in its own commit.
    rebuild: Callable[[async_sessionmaker[AsyncSession], UUID], Awaitable[RebuildPass]]
    #: The kind's stored tables, the one holding its Standard pages first.
    tables: tuple[Any, ...]
    owner_column: str
    #: The owner's column on `LeaderboardGroup`, which a saved group's watch reads.
    saved_column: str
    #: Those of these owners with an attempt their totals would hold, in one read.
    attempted: Callable[[Sequence[UUID]], sa.Select[tuple[UUID]]]


async def _benchmark_boards(
    session: AsyncSession,
    holders: Mapping[UUID, CountedBy | None],
    families: set[Family],
) -> dict[UUID, list[UUID]]:
    """Each custom benchmark's stored boards of its groups comparing one of these
    families (every partition of each), and its judge pairing when any group is one."""
    if not holders:
        return {}
    benchmarks = list(
        await session.scalars(
            sa.select(CustomBenchmark).where(
                CustomBenchmark.benchmark_id == sa.any_(uuid_array(holders))
            )
        )
    )
    if not benchmarks:
        return {}
    builders = {benchmark.benchmark_id: benchmark.owner_id for benchmark in benchmarks}
    stored: dict[UUID, list[dict[str, Any]]] = {owner: [] for owner in builders}
    for owner, definition in await session.execute(
        sa.select(LeaderboardGroup.custom_benchmark_id, LeaderboardGroup.definition)
        .where(benchmarks_hold(list(builders)))
        .order_by(LeaderboardGroup.custom_benchmark_id, LeaderboardGroup.position)
    ):
        stored[owner].append(definition)
    saved = {owner: saved_groups(definitions) for owner, definitions in stored.items()}
    rows = await _group_tasks(
        session, [g for groups in saved.values() for g in groups if not g.legacy]
    )
    compared = _groups_compared(stored, saved, rows)
    # Each group counts only the change's trials on the families it compares.
    views = {
        key: None if (c := holders[key[0]]) is None or held is None else c.on(held)
        for key, held in compared.items()
        if held is None or held & families
    }
    await CountedBy.read_all(
        session,
        [(holders[o], b) for o, b in builders.items()]
        + [(view, builders[key[0]]) for key, view in views.items()],
    )
    # Every board of a benchmark is built as its owner, who must read the change.
    owners = {
        o: b
        for o, b in builders.items()
        if (counted := holders[o]) is None or await counted(session, b)
    }
    kept: dict[UUID, list[UUID]] = {}
    for (owner, group_id), view in views.items():
        if owner in owners and (view is None or await view(session, owners[owner])):
            kept.setdefault(owner, []).append(group_id)
    boards = await _held_boards(session, AnalyzeGroupStats, "benchmark_id", kept)
    # Review (pre-push, skip this read when no group is kept) kept: it is one statement
    # a kind whatever the holders, so it never grows with them.
    for owner, board in await session.execute(
        sa.select(AnalyzeJudgeStats.benchmark_id, AnalyzeJudgeStats.board_id).where(
            AnalyzeJudgeStats.benchmark_id == sa.any_(uuid_array(kept))
        )
    ):
        boards.setdefault(owner, []).append(board)
    return boards


async def _held_boards(
    session: AsyncSession,
    table: Any,
    column: str,
    groups: Mapping[UUID, Sequence[UUID]],
) -> dict[UUID, list[UUID]]:
    """Each owner's boards of its *groups*, every partition; a group with none gets a
    placeholder (a row holding only a mark), so there is always a board to mark."""
    pairs = sorted({(owner, group) for owner, held in groups.items() for group in held})
    if not pairs:
        return {}
    owner_column = getattr(table, column)
    owned = in_arrays(
        (owner_column, table.group_id),
        uuid_array(owner for owner, _ in pairs),
        uuid_array(group for _, group in pairs),
    )
    built = set(
        (await session.execute(sa.select(owner_column, table.group_id).where(owned)))
        .tuples()
        .all()
    )
    missing = [
        {
            column: owner_id,
            "group_id": group_id,
            "partition_id": "",
            "trial_ids": [],
            "run_group_ids": [],
        }
        for owner_id, group_id in pairs
        if (owner_id, group_id) not in built
    ]
    if missing:
        # Two first job ends of one group race here: the later takes the earlier's row.
        await session.execute(insert(table.__table__).on_conflict_do_nothing(), missing)
    boards: dict[UUID, list[UUID]] = {}
    for owner_id, board in await session.execute(
        sa.select(owner_column, table.board_id).where(owned)
    ):
        boards.setdefault(owner_id, []).append(board)
    return boards


# Review (#2716, these wrappers are dead) does not hold: `mark_saved_groups` and
# `mark_dataset_boards` call them for one owner's saved groups.
async def _group_boards(
    session: AsyncSession, benchmark_id: UUID, groups: Sequence[UUID]
) -> list[UUID]:
    """The boards of these custom benchmark groups, as `_held_boards`."""
    held = {benchmark_id: groups}
    found = await _held_boards(session, AnalyzeGroupStats, "benchmark_id", held)
    return found.get(benchmark_id, [])


async def _dataset_boards(
    session: AsyncSession,
    holders: Mapping[UUID, CountedBy | None],
    families: set[Family],
) -> dict[UUID, list[UUID]]:
    """Each public dataset's stored boards of its groups comparing one of these
    families, its judge pairing when any group is one, and its rounds' header."""
    if not holders:
        return {}
    published = list(
        await session.scalars(
            sa.select(CanonicalDatasetPublication.dataset_id).where(
                CanonicalDatasetPublication.dataset_id == sa.any_(uuid_array(holders))
            )
        )
    )
    # A group id is unique only within its dataset, so the dataset keys it too.
    views: dict[tuple[UUID, UUID], tuple[LeaderboardGroup, CountedBy | None]] = {}
    for g in await session.scalars(
        sa.select(LeaderboardGroup)
        .where(LeaderboardGroup.dataset_id == sa.any_(uuid_array(published)))
        .order_by(LeaderboardGroup.dataset_id, LeaderboardGroup.group_id)
    ):
        assert g.dataset_id is not None
        if _compared_families(g) & families:
            counted = holders[g.dataset_id]
            on = None if counted is None else counted.on(_compared_families(g))
            views[g.dataset_id, g.group_id] = (g, on)
    await CountedBy.read_all(
        session,
        [(on, _dataset_builder(g)) for g, on in views.values()]
        + [(holders[dataset_id], None) for dataset_id in published],
    )
    kept: dict[UUID, list[LeaderboardGroup]] = {}
    for g, on in views.values():
        if on is None or await on(session, _dataset_builder(g)):
            assert g.dataset_id is not None
            kept.setdefault(g.dataset_id, []).append(g)
    # The rounds are the community pool's over every member, so a held family the pool
    # counts marks them whether or not a group compares it; a private run marks none.

    # Review (gitar, narrow this check to the held families) does not hold: the caller
    # passes `change.on(held)`, so `counted` is narrowed already; see the test named
    # `test_a_family_the_dataset_does_not_hold_does_not_mark_its_header`.
    pooled = [
        dataset_id
        for dataset_id in published
        if (counted := holders[dataset_id]) is None or await counted(session, None)
    ]
    # The pairing reads public groups' boards only, so a public group must count it.
    paired = [
        dataset_id
        for dataset_id, groups in kept.items()
        if holders[dataset_id] is None or any(g.kind != "custom" for g in groups)
    ]
    held = {
        dataset_id: [g.group_id for g in groups] for dataset_id, groups in kept.items()
    }
    boards = await _held_boards(session, AnalyzeDatasetStats, "dataset_id", held)
    for owner, board in await session.execute(
        sa.select(
            AnalyzeDatasetJudgeStats.dataset_id, AnalyzeDatasetJudgeStats.board_id
        ).where(AnalyzeDatasetJudgeStats.dataset_id == sa.any_(uuid_array(paired)))
    ):
        boards.setdefault(owner, []).append(board)
    for owner, board in (await _dataset_header_boards(session, pooled)).items():
        boards.setdefault(owner, []).append(board)
    return boards


def _dataset_builder(group: LeaderboardGroup) -> str | None:
    """Who a dataset group's board is built as: its creator for a custom group, the
    community pool (None) for a public one, as `_refresh_dataset_group` builds it."""
    return (group.created_by or "") if group.kind == "custom" else None


async def _dataset_group_boards(
    session: AsyncSession, dataset_id: UUID, groups: Sequence[UUID]
) -> list[UUID]:
    """The boards of these dataset groups, as `_held_boards`."""
    held = {dataset_id: groups}
    found = await _held_boards(session, AnalyzeDatasetStats, "dataset_id", held)
    return found.get(dataset_id, [])


async def _dataset_header_boards(
    session: AsyncSession, dataset_ids: Collection[UUID]
) -> dict[UUID, UUID]:
    """The rounds header board of each of these datasets, made unbuilt when it has none,
    in at most three statements however many datasets."""
    if not dataset_ids:
        return {}
    ask = sa.select(StoredDatasetRounds.dataset_id, StoredDatasetRounds.board_id).where(
        StoredDatasetRounds.dataset_id == sa.any_(uuid_array(dataset_ids))
    )
    found = dict((await session.execute(ask)).tuples().all())
    if len(found) < len(set(dataset_ids)):
        await create_dataset_headers(session, dataset_ids)
        found = dict((await session.execute(ask)).tuples().all())
    return found


async def _settled_headers(
    session: AsyncSession, dataset_ids: Collection[UUID], trials: Collection[UUID]
) -> set[UUID]:
    """Skip unmarked, published plain rounds covering these trials when the reread
    has no root members or candidate step scores."""
    header = StoredDatasetRounds
    marked = sa.exists().where(
        AnalyzeBoardPart.board_id == header.board_id, AnalyzeBoardPart.part == MARK
    )
    # A prior team or step may have lost its last member or score on this reread.
    content = AnalyzeBoardPart.content
    plain = sa.exists().where(
        AnalyzeBoardPart.board_id == header.board_id,
        AnalyzeBoardPart.part == WORKFLOWS,
        content["counts"]["team"].as_integer() == 0,
        content["counts"]["unresolved"].as_integer() == 0,
        sa.func.jsonb_array_length(content["steps"]) == 0,
    )
    grades = sa.any_(uuid_array(trials))
    members = sa.exists().where(
        TrialTeamMember.trial_id == TrialOutcome.root_trial_id,
        TrialOutcome.trial_id == grades,
    )
    steps = sa.exists().where(TrialReward.trial_id == grades, scored_step_candidate())
    found = await session.scalars(
        sa.select(header.board_id).where(
            header.dataset_id == sa.any_(uuid_array(dataset_ids)),
            header.published,
            header.public_rows,
            header.trial_ids.contains(uuid_array(trials)),
            ~marked,
            plain,
            ~_unenriched_rounds(),
            ~members,
            ~steps,
        )
    )
    return set(found)


#: Every kind of stored board; a new kind is one row here.
BOARD_OWNERS = (
    BoardOwner(
        "benchmark",
        _holdings,
        _benchmark_boards,
        rebuild_benchmark,
        (AnalyzeGroupStats, AnalyzeJudgeStats, AnalyzeModelStats),
        "benchmark_id",
        "custom_benchmark_id",
        attempted_benchmarks,
    ),
    BoardOwner(
        "dataset",
        _dataset_holdings,
        _dataset_boards,
        rebuild_dataset,
        (
            AnalyzeDatasetStats,
            AnalyzeDatasetJudgeStats,
            AnalyzeDatasetModelStats,
            StoredDatasetRounds,
        ),
        "dataset_id",
        "dataset_id",
        attempted_datasets,
    ),
)


async def marked_owners(
    session: AsyncSession,
    board_ids: Iterable[UUID] | None = None,
    owed: bool = False,
) -> set[tuple[str, UUID]]:
    """The (kind, owner) of every owner holding a marked board among *board_ids*, or
    anywhere when none are named; *owed* leaves out a board held for a run."""
    marked = sa.select(AnalyzeBoardPart.board_id).where(AnalyzeBoardPart.part == MARK)
    if owed:
        marked = marked.where(OWED)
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
        if owed:
            # A header whose rows predate `public_row` is owed as a withdrawn one is.
            withdrawn = await session.scalars(
                sa.select(StoredDatasetRounds.dataset_id).where(
                    sa.or_(
                        StoredDatasetRounds.published.is_(False),
                        StoredDatasetRounds.public_rows.is_(False),
                    )
                )
            )
            owners |= {("dataset", owner) for owner in withdrawn}
        owners |= await marked_model_group_owners(session)
    return owners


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


async def lock_family_owners(session: AsyncSession, families: Iterable[Family]) -> None:
    """Take the owner locks of every owner holding these families or a returned fork's
    parent, which is the set `mark_family_boards` marks, before any mark."""
    with drain_board_lap("holdings"):
        changed = await with_returned_parents(session, families)
        held = {owner for _, owner in await family_owners(session, changed)}
    # Review (Codex P2, #2492) does not hold: a pass repeats only when a benchmark
    # committed between its lock and re-read, and `held` only grows, so a bound on
    # passes would be a cap with no incident behind it (CLAUDE.md Code rule 12).
    while True:
        async with session.begin_nested() as attempt:
            with drain_board_lap("owner_lock"):
                await lock_owners(session, held)
            with drain_board_lap("holdings"):
                found = {owner for _, owner in await family_owners(session, changed)}
            if found <= held:
                return
            # A holder committed while a lock was awaited may sort below a held one,
            # so the rollback frees the attempt and the next locks every owner sorted.
            await attempt.rollback()
        held |= found


async def returned_parents(
    session: AsyncSession, families: Iterable[Family]
) -> dict[Family, set[Family]]:
    """Each returned fork among *families*, mapped to the families it counts under."""
    changed = set(families)
    if not changed:
        return {}
    pairs = await session.execute(
        sa.select(
            TaskRunReturn.parent_org, TaskRunReturn.parent_name, Task.org, Task.name
        )
        .join(Task, Task.task_id == TaskRunReturn.fork_task_id)
        .where(_family_in(sorted(changed)))
    )
    parents: dict[Family, set[Family]] = {}
    for parent_org, parent_name, org, name in pairs:
        parents.setdefault((org, name), set()).add((parent_org, parent_name))
    return parents


def returned_pairs(keyed: Callable[[Any, Any], sa.ColumnElement[bool]]) -> sa.Subquery:
    """Each family *keyed* picks and the families a fork return ties it to, both ways: a
    fork counts under its parent and is public while the parent is (`returned_fork`)."""
    to_parent = (
        sa.select(
            Task.org,
            Task.name,
            TaskRunReturn.parent_org.label("related_org"),
            TaskRunReturn.parent_name.label("related_name"),
        )
        .join(TaskRunReturn, TaskRunReturn.fork_task_id == Task.task_id)
        .where(keyed(Task.org, Task.name))
    )
    to_fork = (
        sa.select(
            TaskRunReturn.parent_org, TaskRunReturn.parent_name, Task.org, Task.name
        )
        .join(Task, Task.task_id == TaskRunReturn.fork_task_id)
        .where(keyed(TaskRunReturn.parent_org, TaskRunReturn.parent_name))
    )
    return sa.union(to_parent, to_fork).subquery("returned_pairs")


async def returned_relatives(
    session: AsyncSession, families: Iterable[Family]
) -> dict[Family, set[Family]]:
    """Each of *families* a fork return ties to another, mapped to those families."""
    changed = sorted(set(families))
    if not changed:
        return {}
    orgs, names = [org for org, _ in changed], [name for _, name in changed]
    rows = await session.execute(
        sa.select(
            returned_pairs(
                lambda org, name: in_arrays(
                    (org, name), text_array(orgs), text_array(names)
                )
            )
        )
    )
    related: dict[Family, set[Family]] = {}
    for org, name, related_org, related_name in rows:
        related.setdefault((org, name), set()).add((related_org, related_name))
    return related


async def with_returned_parents(
    session: AsyncSession, families: Iterable[Family]
) -> set[Family]:
    """*families* plus the family each returned fork among them counts under."""
    changed = set(families)
    return changed.union(*(await returned_parents(session, changed)).values())


async def _rounds_owners(
    session: AsyncSession,
    idle: Mapping[UUID, tuple[set[Family], CountedBy | None]],
    held_only: bool,
) -> set[UUID]:
    """The benchmarks among *idle* whose finished run on a held family changes /rounds
    and whose owner may count it, so the pass stores that run with no board marked."""
    held = [
        (b, org, name) for b, (fams, _) in idle.items() for org, name in sorted(fams)
    ]
    if not held:
        return set()
    ran = list(
        await session.scalars(
            sa.select(RunGroup.custom_benchmark_id)
            .distinct()
            .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
            .join(Task, Task.task_id == RunGroupTask.task_id)
            .where(
                in_arrays(
                    (RunGroup.custom_benchmark_id, Task.org, Task.name),
                    uuid_array(benchmark for benchmark, _, _ in held),
                    text_array(org for _, org, _ in held),
                    text_array(name for _, _, name in held),
                )
            )
        )
    )
    found: set[UUID] = set()
    owners = (
        await session.execute(
            sa.select(CustomBenchmark.benchmark_id, CustomBenchmark.owner_id).where(
                CustomBenchmark.benchmark_id
                == sa.any_(uuid_array(b for b in ran if b is not None))
            )
        )
    ).all()
    await CountedBy.read_all(session, [(idle[b][1], o) for b, o in owners])
    for benchmark_id, owner in owners:
        counted = idle[benchmark_id][1]
        if counted is not None and not await counted(session, owner):
            continue
        # A pause stores only what its stored page lacks, as it builds only held
        # boards. Review (pre-push, a pause skips a benchmark with no stored page) does
        # not hold: with no header its rounds read live, so no reader waits on a store.
        # Review (pre-push, these reads are per owner) kept: only a pause takes this
        # branch, for idle holders with nothing else marked, and the analyze-board note
        # names it as the one per-owner read left in the mark loop.
        if held_only:
            principal = await DatabasePrincipalRepository.read_principal(session, owner)
            if principal is None or not await stored_rounds_behind(
                session, benchmark_id, principal
            ):
                continue
        found.add(benchmark_id)
    return found


# Review (#2716, move these mark helpers to their own module) kept: this PR changes
# how they read, and a move is its own purpose under Git rule 3.
async def mark_family_boards(
    session: AsyncSession,
    families: Iterable[Family],
    why: str = DATA,
    changes: Sequence[tuple[str, str, Iterable[str]]] = (),
    jobs: Iterable[UUID] | None = None,
    held_only: bool = False,
    settled: Collection[UUID] | None = None,
) -> dict[tuple[str, UUID], set[Family]]:
    """Mark boards (a score mark with *changes*) of these families or returned forks'
    parents that may count *jobs*, only held if *held_only*; returns owner families."""
    with drain_board_lap("holdings"):
        changed = await with_returned_parents(session, families)
    # A board cannot count a run its builder may not read, and a mark replicates to
    # every reader, so such a run would show another account's activity (issue 1830).
    # The projection rewrites each job's whole lineage, so its retries count too.
    from ge_api.services.score_projection import lineage_jobs

    with drain_board_lap("mark_select"):
        change = (
            None if jobs is None else CountedBy(await lineage_jobs(session, [*jobs]))
        )
    # Review (#1830, batch these per-owner reads) applied: a family held by 30
    # benchmarks ran 544 statements a drain (2026-11-23), so each read covers them all.
    # Each marked owner maps to its families from this locked read, for its totals.
    owners: dict[tuple[str, UUID], set[Family]] = {}
    with drain_board_lap("holdings"):
        holdings = [
            (kind, await kind.holdings(session, changed, None)) for kind in BOARD_OWNERS
        ]
    # Every owner's lock comes before the first mark; a drain holds them already.
    with drain_board_lap("owner_lock"):
        await lock_owners(session, {owner for _, held in holdings for owner in held})
    # Review (#1830, a stored trial on a family no longer held) does not hold: a save
    # that stops comparing a family marks the group's boards (`DEFINITION`), and
    # their rebuild stops storing its trials, so no board keeps serving one unmarked.
    timing = DRAIN_BOARD_TIMING.get()
    for kind, holders in holdings:
        if not holders:
            continue
        if timing is not None:
            timing.owners.update((kind.kind, owner_id) for owner_id in holders)
        views = {
            o: None if change is None else change.on(h) for o, h in holders.items()
        }
        with drain_board_lap("mark_select"):
            boards = await kind.affected(session, views, changed)
            if change is not None:
                # Review (#1830, family-filter these) does not hold: a board storing
                # a trial counts it even if its family was not asked about, so the
                # board must see the trial's change.
                stored = await _storing(session, kind, holders, change)
                for owner_id, found in stored.items():
                    joined = [*boards.get(owner_id, []), *found]
                    boards[owner_id] = list(dict.fromkeys(joined))
            if held_only and boards:
                # A pause builds only what a score mark holds (`release_paused`).
                marks = await marks_of(session, [b for v in boards.values() for b in v])
                boards = {
                    o: [b for b in found if b in marks and marks[b][1] == SCORE]
                    for o, found in boards.items()
                }
            if settled is not None and kind.kind == "dataset":
                # *settled*: the trials of re-reads that moved nothing rounds read.
                same = await _settled_headers(session, holders, settled)
                boards = {
                    o: [b for b in found if b not in same]
                    for o, found in boards.items()
                }
        # A score mark reaches only the setups that saved a changed family.
        models = await mark_model_settings_of(
            session,
            kind.kind,
            views,
            why,
            changes,
            families=changed if why == SCORE else None,
            held_only=held_only,
        )
        marked = [b for o in holders for b in boards.get(o, [])]
        if marked:
            with drain_board_lap("mark_write"):
                await mark_boards(session, marked, why, changes)
            if why == SCORE and kind.kind == "dataset":
                # Review finding shown invalid: live_changes imports this module as it
                # loads, so the import runs at call time, as identity.py and
                # analyses.py do for the same wake. Moving the wake or its helper out
                # would change every caller and no behavior.
                from ge_api.services.live_changes import notify_leaderboard_pages

                # A held score builds no header, but the page's closest incomplete
                # round already counts it.
                await notify_leaderboard_pages(session, boards=marked)
        idle = {
            o: (held, views[o])
            for o, held in holders.items()
            if kind.kind == "benchmark" and not boards.get(o) and o not in models
        }
        with drain_board_lap("mark_select"):
            rounds = await _rounds_owners(session, idle, held_only)
        found = [o for o in holders if boards.get(o) or o in models or o in rounds]
        owners.update(((kind.kind, o), holders[o]) for o in found)
    return owners


async def _storing(
    session: AsyncSession,
    kind: BoardOwner,
    owners: Collection[UUID],
    change: CountedBy,
) -> dict[UUID, list[UUID]]:
    """Each owner's boards already storing a trial of the change's jobs, which a trial
    leaving the builder's view must still mark; setups mark through their own rows."""
    setups = {setup.table for setup in SETUP_KINDS.values()}
    found: dict[UUID, list[UUID]] = {}
    for table in kind.tables:
        if table in setups:
            continue
        column = getattr(table, kind.owner_column)
        for owner_id, board in await session.execute(
            sa.select(column, table.board_id).where(
                column == sa.any_(uuid_array(owners)),
                await change.stored_on(session, table),
            )
        ):
            found.setdefault(owner_id, []).append(board)
    return found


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
    session: AsyncSession,
    principal: Principal,
    trial_ids: Iterable[UUID],
    benchmark_id: UUID | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Aliases for the `org/name` keys, then the case keys, of the covered tasks the
    viewer cannot see, but for *benchmark_id*'s `public_history`."""
    covered = sa.select(Trial.task_id).where(
        Trial.trial_id == sa.any_(uuid_array(list(trial_ids)))
    )
    history = [] if benchmark_id is None else [~public_history(benchmark_id)]
    hidden = await session.execute(
        sa.select(Task.org, Task.name, Task.case_key)
        .where(Task.task_id.in_(covered), ~visible_to(principal), *history)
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


def _regrades(grades: Sequence[Any]) -> dict[str, int]:
    """How many runs have a scored grade, and more than one, over the `visible_grades`
    rows this viewer may read, as Judges compared counts them."""
    # Review (STA-1230): the runs tables' grade count (`run_totals._grade_counts`) still
    # counts unscored grades; this card must match Judges compared.
    per_run = Counter(g.run_trial_id for g in scored_grades(grades))
    return {
        "regraded": sum(n > 1 for n in per_run.values()),
        "graded": len(per_run),
    }


async def zero_readable_boards(
    session: AsyncSession, principal: Principal, board_ids: Iterable[UUID]
) -> set[UUID]:
    """The boards Zero may serve *principal*: each only to the viewers it is computed
    for, and none in which *principal* would see a task aliased (REST serves those)."""
    # One array bind: worker start names every stored board (asyncpg binds 32767).
    named = sa.any_(uuid_array(board_ids))
    # A refresh adds newly scored runs without moving the epoch, so a board goes only to
    # the viewers it is calculated for, who read every run it can come to cover.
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
                AnalyzeDatasetStats.board_id == named,
                sa.or_(
                    LeaderboardGroup.kind == "public",
                    LeaderboardGroup.created_by == principal.user_id,
                ),
            )
        ),
        *await session.scalars(
            sa.select(AnalyzeDatasetJudgeStats).where(
                AnalyzeDatasetJudgeStats.board_id == named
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
                AnalyzeDatasetModelStats.board_id == named,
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
                    table.board_id == named,
                    CustomBenchmark.deletion_started_at.is_(None),
                    CustomBenchmark.owner_id == principal.user_id,
                )
            )
        ]
    granted: set[UUID] = set()
    for row, benchmark in rows:
        # The board read's rules too: a run deleted since the last refresh hides its
        # trials until the worker recounts the board without it.
        held = benchmark.benchmark_id if benchmark else None
        if (await _hidden_tasks(session, principal, row.trial_ids, held))[0]:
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


def _public_row(
    table: type[PublicAnalyzeBoard] | type[PublicAnalyzeState],
    benchmark_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
) -> sa.ColumnElement[bool]:
    """A live public selection's stored row under the signed-in key: a model setup's, or
    a group's named partition, else its default, as the REST read names a partition."""
    chosen = (
        table.settings_id == settings_id
        if settings_id is not None
        else sa.and_(
            table.group_id == group_id,
            table.partition_id == partition_id if partition_id else table.is_default,
        )
    )
    return sa.and_(
        table.key == SIGNED_IN_KEY,
        table.benchmark_id == benchmark_id,
        chosen,
        _live_public(benchmark_id),
    )


def _live_public(benchmark_id: UUID) -> sa.ColumnElement[bool]:
    """Whether the benchmark is published and live, so its shared answer is owed."""
    return sa.exists().where(
        CustomBenchmark.benchmark_id == benchmark_id, public_benchmark()
    )


def _is_live_public_row(benchmark: Any) -> bool:
    """Whether an already-loaded benchmark row can hold a live public grant."""
    if not hasattr(benchmark, "visibility"):
        return True
    return (
        benchmark.visibility == "public"
        and getattr(benchmark, "archived_at", None) is None
        and getattr(benchmark, "deletion_started_at", None) is None
    )


def _live_benchmark(benchmark_id: UUID) -> sa.ColumnElement[bool]:
    """Whether *benchmark_id* exists and has not started deletion."""
    return sa.exists().where(
        CustomBenchmark.benchmark_id == benchmark_id,
        CustomBenchmark.deletion_started_at.is_(None),
    )


def _live_dataset(dataset_id: UUID) -> sa.ColumnElement[bool]:
    """Whether *dataset_id* is still a published canonical dataset."""
    return sa.exists().where(CanonicalDatasetPublication.dataset_id == dataset_id)


def _authorized_grant_keys(benchmark_id: UUID, held: Sequence[str]) -> list[str]:
    """Viewer keys eligible for `analyze_board_grants` / `analyze_board_states`,
    excluding sharee and org-member keys for the benchmark's owner (ADR-0125)."""
    if f"bench_owner:{benchmark_id}" not in held:
        return list(held)
    share_key = f"bench:{benchmark_id}"
    return [key for key in held if key != share_key and not key.startswith(MEMBER_KEY)]


def _authorized_grant_audience(
    principal: Principal, benchmark: Any, keys: Sequence[str]
) -> bool:
    """Whether the authorized grants writer emits outcomes for *principal*."""
    if getattr(benchmark, "deletion_started_at", None) is not None:
        return False
    owner_id = getattr(benchmark, "owner_id", None)
    org = getattr(benchmark, "organization_id", None)
    return (
        EVIDENCE_KEY in keys
        or f"bench:{benchmark.benchmark_id}" in keys
        or (
            org is not None
            and benchmark.archived_at is None
            and f"{MEMBER_KEY}{org}" in keys
        )
        or (
            owner_id is not None
            and principal.user_id == owner_id
            and f"user:{principal.user_id}" in keys
        )
    )


def _selection_boards(
    benchmark_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
) -> sa.Select[Any] | None:
    """Board-id subquery for an explicitly named setup or partition, else None."""
    if settings_id is not None:
        return sa.select(AnalyzeModelStats.board_id).where(
            AnalyzeModelStats.benchmark_id == benchmark_id,
            AnalyzeModelStats.settings_id == settings_id,
        )
    if partition_id:
        return sa.select(AnalyzeGroupStats.board_id).where(
            AnalyzeGroupStats.benchmark_id == benchmark_id,
            AnalyzeGroupStats.group_id == group_id,
            AnalyzeGroupStats.partition_id == partition_id,
        )
    return None


def _dataset_selection_boards(
    dataset_id: UUID,
    principal: Principal,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
    keys: Sequence[str],
) -> sa.Select[Any] | None:
    """Board-id subquery for an accessible dataset setup or named partition."""
    public_ok = SIGNED_IN_KEY in keys or EVIDENCE_KEY in keys
    own_ok = f"user:{principal.user_id}" in keys
    if settings_id is not None:
        access = sa.or_(
            sa.and_(LeaderboardModelSettings.kind == "public", sa.literal(public_ok)),
            sa.and_(
                LeaderboardModelSettings.kind == "custom",
                LeaderboardModelSettings.created_by == principal.user_id,
                sa.literal(own_ok),
            ),
        )
        return (
            sa.select(AnalyzeDatasetModelStats.board_id)
            .join(
                LeaderboardModelSettings,
                LeaderboardModelSettings.id == AnalyzeDatasetModelStats.settings_id,
            )
            .where(
                AnalyzeDatasetModelStats.dataset_id == dataset_id,
                AnalyzeDatasetModelStats.settings_id == settings_id,
                LeaderboardModelSettings.dataset_id == dataset_id,
                access,
            )
        )
    if partition_id:
        saved_access = sa.exists().where(
            LeaderboardGroup.dataset_id == dataset_id,
            LeaderboardGroup.group_id == group_id,
            LeaderboardGroup.system_key.is_distinct_from(AUTOMATIC_GROUP_KEY),
            sa.or_(
                sa.and_(LeaderboardGroup.kind == "public", sa.literal(public_ok)),
                sa.and_(
                    LeaderboardGroup.kind == "custom",
                    LeaderboardGroup.created_by == principal.user_id,
                    sa.literal(own_ok),
                ),
            ),
        )
        auto_access = sa.and_(
            sa.literal(group_id == automatic_group_id(dataset_id) and public_ok),
            ~sa.exists().where(
                LeaderboardGroup.dataset_id == dataset_id,
                LeaderboardGroup.kind == "public",
                LeaderboardGroup.system_key.is_distinct_from(AUTOMATIC_GROUP_KEY),
            ),
        )
        return sa.select(AnalyzeDatasetStats.board_id).where(
            AnalyzeDatasetStats.dataset_id == dataset_id,
            AnalyzeDatasetStats.group_id == group_id,
            AnalyzeDatasetStats.partition_id == partition_id,
            sa.or_(saved_access, auto_access),
        )
    return None


def _authorized_row(
    table: type[AnalyzeBoardGrant] | type[AnalyzeBoardState],
    owner_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
    keys: Sequence[str],
    *,
    owner_kind: Literal["benchmark", "dataset"] = "benchmark",
) -> sa.ColumnElement[bool]:
    """A live benchmark or dataset selection's authorized grant or state predicate."""
    chosen = (
        table.settings_id == settings_id
        if settings_id is not None
        else sa.and_(
            table.group_id == group_id,
            table.partition_id == partition_id if partition_id else table.is_default,
        )
    )
    live = (
        _live_dataset(owner_id)
        if owner_kind == "dataset"
        else _live_benchmark(owner_id)
    )
    return sa.and_(
        table.owner_kind == owner_kind,
        table.owner_id == owner_id,
        table.key == sa.any_(text_array(keys)),
        chosen,
        live,
    )


async def _public_status(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
    include_pending: bool,
) -> tuple[dict[str, Any] | None, bool]:
    """The selection's shared status, and whether its board is owed an answer (an ask
    or a waiting outcome), the grant and waiting outcome read in one statement."""
    benchmark_id = benchmark.benchmark_id
    chosen = (benchmark_id, group_id, partition_id, settings_id)
    owed: sa.ColumnElement[bool] = sa.exists().where(
        _public_row(PublicAnalyzeState, *chosen), PublicAnalyzeState.waiting
    )
    boards = _selection_boards(benchmark_id, group_id, partition_id, settings_id)
    if boards is not None:
        owed = sa.or_(_asked(boards, benchmark_id), owed)
    grant = sa.select(PublicAnalyzeBoard.status).where(
        _public_row(PublicAnalyzeBoard, *chosen)
    )
    found = await session.execute(sa.select(grant.scalar_subquery(), owed))
    status, asked = found.one()
    answered = status is not None or asked or boards is not None
    if answered or group_id is None or not include_pending:
        return status, bool(asked)
    # The grant's default is the partition `benchmark_partition` picks, whatever the
    # row's stored flag says, so its ask is looked up on that board (board_keys).
    try:
        picked, _ = await benchmark_partition(session, benchmark, group_id, None)
    except AnalyzeStatsUnavailable:
        return None, False
    found = await session.execute(sa.select(_asked([picked.board_id], benchmark_id)))
    return None, bool(found.one()[0])


async def _authorized_status(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark | None,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
    include_pending: bool,
    *,
    dataset_id: UUID | None = None,
) -> tuple[dict[str, Any] | None, bool, list[str]]:
    """Read a benchmark or dataset selection's highest-priority grant or owed state."""
    held = await viewer_run_keys(session, principal)
    owner_kind: Literal["benchmark", "dataset"] = (
        "dataset" if dataset_id is not None else "benchmark"
    )
    owner_id = dataset_id if dataset_id is not None else benchmark.benchmark_id  # type: ignore[union-attr]
    keys = (
        list(held)
        if owner_kind == "dataset"
        else _authorized_grant_keys(owner_id, held)
    )
    if not keys:
        return None, False, held
    grant = (
        sa.select(AnalyzeBoardGrant.status)
        .where(
            _authorized_row(
                AnalyzeBoardGrant,
                owner_id,
                group_id,
                partition_id,
                settings_id,
                keys,
                owner_kind=owner_kind,
            )
        )
        .order_by(AnalyzeBoardGrant.priority.asc(), AnalyzeBoardGrant.key.asc())
        .limit(1)
        .scalar_subquery()
    )
    state_waiting = (
        sa.select(AnalyzeBoardState.waiting)
        .where(
            _authorized_row(
                AnalyzeBoardState,
                owner_id,
                group_id,
                partition_id,
                settings_id,
                keys,
                owner_kind=owner_kind,
            )
        )
        .order_by(AnalyzeBoardState.priority.asc(), AnalyzeBoardState.key.asc())
        .limit(1)
        .scalar_subquery()
    )
    if owner_kind == "dataset":
        audience = include_pending and (
            SIGNED_IN_KEY in keys
            or EVIDENCE_KEY in keys
            or f"user:{principal.user_id}" in keys
        )
        boards = (
            _dataset_selection_boards(
                owner_id, principal, group_id, partition_id, settings_id, keys
            )
            if audience
            else None
        )
        live = _live_dataset(owner_id)
    else:
        audience = include_pending and _authorized_grant_audience(
            principal, benchmark, keys
        )
        boards = (
            _selection_boards(owner_id, group_id, partition_id, settings_id)
            if audience
            else None
        )
        live = _live_benchmark(owner_id)
    asked_expr: sa.ColumnElement[bool] = (
        sa.exists().where(PublicAnalyzeAsk.board_id.in_(boards), live)
        if boards is not None
        else sa.literal(False)
    )
    status, waiting, asked = (
        await session.execute(sa.select(grant, state_waiting, asked_expr))
    ).one()
    if status is not None:
        return status, False, held
    if waiting is True or (waiting is None and bool(asked)):
        return None, True, held
    if not audience or waiting is False or boards is not None or group_id is None:
        return None, False, held
    if owner_kind == "dataset":
        group = await readable_group(session, owner_id, principal, group_id)
        if group is None:
            return None, False, held
        group_ok = (
            SIGNED_IN_KEY in keys or EVIDENCE_KEY in keys
            if group.kind == "public"
            else f"user:{principal.user_id}" in keys
        )
        if not group_ok:
            return None, False, held
        try:
            picked_board: StoredBoard
            picked_board, _ = await dataset_partition(session, owner_id, group_id, None)
        except AnalyzeStatsUnavailable:
            return None, False, held
    else:
        assert benchmark is not None
        try:
            picked_board, _ = await benchmark_partition(
                session, benchmark, group_id, None
            )
        except AnalyzeStatsUnavailable:
            return None, False, held
    found = await session.execute(
        sa.select(
            sa.exists().where(
                PublicAnalyzeAsk.board_id.in_([picked_board.board_id]),
                live,
            )
        )
    )
    return None, bool(found.one()[0]), held


def _asked(boards: Any, benchmark_id: UUID) -> sa.ColumnElement[bool]:
    """Whether one of *boards* holds an ask while its benchmark is live and public."""
    return sa.exists().where(
        PublicAnalyzeAsk.board_id.in_(boards), _live_public(benchmark_id)
    )


async def _grant_document_from_cte(
    session: AsyncSession, grant: sa.CTE
) -> bytes | None:
    """Splice one grant CTE's stored status and main/judge part texts as JSON."""
    ids = sa.select(grant.c.board_id).union_all(sa.select(grant.c.judge_board_id))
    texts = document_parts(ids, (), sa.cast(AnalyzeBoardPart.content, sa.Text))
    head = sa.select(
        sa.null().cast(sa.Uuid),
        sa.null().cast(sa.Text),
        sa.cast(grant.c.status, sa.Text),
    )
    status: dict[str, Any] | None = None
    parts: dict[UUID, list[tuple[str, str]]] = {}
    for board_id, name, text in await session.execute(head.union_all(texts)):
        if board_id is None:
            status = json.loads(text)
        else:
            parts.setdefault(board_id, []).append((name, text))
    if status is None:
        return None
    if status["building"]:
        raise AnalyzeStatsUnavailable("this board is being built")
    main, judge = status["board_id"], status["judge_board_id"]
    if UUID(main) not in parts or (judge and UUID(judge) not in parts):
        return None
    return _spliced(status, parts, {}, {})


async def _public_document(
    session: AsyncSession,
    benchmark_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
) -> bytes | None:
    """The selection's shared board and pairing as JSON, its status and part texts read
    in one statement; None without a grant or a named document, for the checked read."""
    row = _public_row(
        PublicAnalyzeBoard, benchmark_id, group_id, partition_id, settings_id
    )
    grant = (
        sa.select(
            PublicAnalyzeBoard.board_id,
            PublicAnalyzeBoard.judge_board_id,
            PublicAnalyzeBoard.status,
        )
        .where(row)
        .cte("grant")
    )
    return await _grant_document_from_cte(session, grant)


async def _authorized_document(
    session: AsyncSession,
    principal: Principal,
    owner_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
    *,
    owner_kind: Literal["benchmark", "dataset"] = "benchmark",
) -> bytes | None:
    """Read a benchmark or dataset selection's highest-priority grant and part texts."""
    held = await viewer_run_keys(session, principal)
    keys = (
        list(held)
        if owner_kind == "dataset"
        else _authorized_grant_keys(owner_id, held)
    )
    if not keys:
        return None
    grant = (
        sa.select(
            AnalyzeBoardGrant.board_id,
            AnalyzeBoardGrant.judge_board_id,
            AnalyzeBoardGrant.status,
        )
        .where(
            _authorized_row(
                AnalyzeBoardGrant,
                owner_id,
                group_id,
                partition_id,
                settings_id,
                keys,
                owner_kind=owner_kind,
            )
        )
        .order_by(AnalyzeBoardGrant.priority.asc(), AnalyzeBoardGrant.key.asc())
        .limit(1)
        .cte("grant")
    )
    return await _grant_document_from_cte(session, grant)


async def read_group_stats(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> bytes:
    """A selection's stored board and judge pairing as JSON: a public or authorized
    grant's answer, else refused to a viewer missing a trial or run, hidden aliased."""
    if _is_live_public_row(benchmark):
        shared = await _public_document(
            session, benchmark.benchmark_id, group_id, partition_id, settings_id
        )
        if shared is not None:
            return shared
    granted = await _authorized_document(
        session, principal, benchmark.benchmark_id, group_id, partition_id, settings_id
    )
    if granted is not None:
        return granted
    return await _served(
        session,
        principal,
        *await _checked_benchmark_board(
            session, principal, benchmark, group_id, partition_id, settings_id
        ),
        benchmark_id=benchmark.benchmark_id,
    )


async def read_group_status(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
    *,
    include_pending: bool = False,
) -> dict[str, Any]:
    """A selection's board status: a public or authorized grant's stored status,
    `{"kind": "pending"}` when owed, else the board read's ids, flags and regrades."""
    if _is_live_public_row(benchmark):
        shared, owed = await _public_status(
            session, benchmark, group_id, partition_id, settings_id, include_pending
        )
        if shared is not None:
            return await _replication(session, principal, shared)
        if include_pending and owed:
            return {"kind": "pending"}
    granted, auth_owed, held = await _authorized_status(
        session,
        principal,
        benchmark,
        group_id,
        partition_id,
        settings_id,
        include_pending,
    )
    if granted is not None:
        return await _replication(session, principal, granted, held=held)
    if include_pending and auth_owed:
        return {"kind": "pending"}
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
        held=held,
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


@dataclass
class ResolvedBenchmarkBoard:
    """Viewer-independent custom benchmark board selection shared across audiences."""

    stored: AnalyzeGroupStats | AnalyzeModelStats
    judge: AnalyzeJudgeStats | None
    pending: bool
    is_setup: bool
    group_id: UUID | None = None
    compared: sa.Select[Any] | None = None


async def _resolve_benchmark_board(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None,
) -> ResolvedBenchmarkBoard:
    """Resolve stored board, optional judge, and pending flag once per selection."""
    if settings_id is not None:
        settings = await session.get(LeaderboardModelSettings, settings_id)
        if (
            settings is None
            or setup_kind(settings) != "benchmark"
            or settings.custom_benchmark_id != benchmark.benchmark_id
        ):
            raise AnalyzeStatsUnavailable("no such model setup")
        stored_model = await session.get(AnalyzeModelStats, settings_id)
        if stored_model is None:
            raise AnalyzeStatsUnavailable("no statistics stored for this setup yet")
        # The flags cover every task the setup compares, as its stored page records.
        compared = sa.select(Task.task_id).where(
            Task.task_id == sa.any_(uuid_array(list(stored_model.task_ids or ())))
        )
        return ResolvedBenchmarkBoard(
            stored_model, None, False, True, compared=compared
        )
    assert group_id is not None
    # A row can outlive its group when a refresh fails after the save removed it.
    listed = await benchmark_owner(benchmark).definitions(session)
    if group_id not in {g.group_id for g in saved_groups(listed)}:
        raise AnalyzeStatsUnavailable("no statistics stored for this group yet")
    stored_group, pending = await benchmark_partition(
        session, benchmark, group_id, partition_id
    )
    # Review finding (PR 1174, two reads can pair an older board with a newer judge) is
    # an edge case: both rows are complete, the checks below cover exactly the two
    # served, and the page draws them apart; the next read agrees.
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    return ResolvedBenchmarkBoard(
        stored_group, judge, pending, False, group_id=group_id
    )


async def _authorize_benchmark_board(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    resolved: ResolvedBenchmarkBoard,
) -> Checked:
    """Apply `viewer_reads_all` for *principal* to a pre-resolved benchmark board."""
    stored, judge = resolved.stored, resolved.judge
    trials, runs = set(stored.trial_ids), set(stored.run_group_ids)
    if resolved.is_setup:
        # Review finding (PR 1383, a reader's own extra run is missing from the owner's
        # board) is Standard's Analyze rule too (`viewer_reads_all` in its board read):
        # the reader sees less, never more, and refusing them would be a new rule.
        if not await viewer_reads_all(session, principal, benchmark, trials, runs):
            raise AnalyzeSetupTrialsUnavailable("Trials unavailable")
        assert resolved.compared is not None
        return stored, None, resolved.compared, False
    # The trial-set rule and the leaderboard's run rule (a run with one private job is
    # owner-only), shared with the stored leaderboard page.
    # Review finding (PR 1174, this refusal skips the router's 404) does not hold: the
    # router maps this to a 404 with the run rule's body.
    if judge is None or not await viewer_reads_all(
        session,
        principal,
        benchmark,
        trials | set(judge.trial_ids),
        runs | set(judge.run_group_ids),
    ):
        judge = None
        if not await viewer_reads_all(session, principal, benchmark, trials, runs):
            raise AnalyzeStatsUnavailable("Trials unavailable")
    # Resolve compared families only after authorization passes, cached per board.
    if resolved.compared is None:
        assert resolved.group_id is not None
        families = sorted(
            await _saved_families(session, benchmark, {resolved.group_id})
        )
        resolved.compared = _compared_tasks(families)
    return stored, judge, resolved.compared, resolved.pending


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
    if benchmark is not None and kind == "benchmark":
        resolved = await _resolve_benchmark_board(
            session, benchmark, None, None, settings_id
        )
        return await _authorize_benchmark_board(session, principal, benchmark, resolved)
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
    readable = await trial_set_readable(session, principal, frozenset(covered))
    if not readable:
        raise AnalyzeSetupTrialsUnavailable("Trials unavailable")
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
    """A group's built rows for `partition_id` (all when None); with none built, its
    marked ones and True (not built), which the page waits on. A blank row is no row."""
    query = (
        sa.select(table)
        .where(owned, table.group_id == group_id)
        .order_by(table.partition_id)
    )
    named = query.where(table.partition_id == partition_id) if partition_id else query
    rows = list(await session.scalars(named.where(holding(table.board_id, BOARD_PART))))
    if rows:
        return rows, False
    rows = list(await session.scalars(query))
    marks = await marks_of(session, [r.board_id for r in rows])
    rows = [r for r in rows if r.board_id in marks]
    if not rows:
        raise AnalyzeStatsUnavailable("no statistics stored for this group yet")
    return rows, True


async def benchmark_partition(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    group_id: UUID,
    partition_id: str | None,
) -> tuple[AnalyzeGroupStats, bool]:
    """Select a built or pending partition for reads and stored defaults."""
    rows, pending = await _partition_rows(
        session,
        AnalyzeGroupStats,
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        group_id,
        partition_id,
    )
    # One partition needs no default lookup.
    groups = (
        {} if len(rows) == 1 else await read_groups(session, [r.board_id for r in rows])
    )
    stored = next(
        (r for r in rows if groups.get(r.board_id, {}).get("default")), rows[0]
    )
    return stored, pending


async def dataset_partition(
    session: AsyncSession,
    dataset_id: UUID,
    group_id: UUID,
    partition_id: str | None,
) -> tuple[AnalyzeDatasetStats, bool]:
    """Select a dataset group's built or pending partition for reads and defaults."""
    rows, pending = await _partition_rows(
        session,
        AnalyzeDatasetStats,
        AnalyzeDatasetStats.dataset_id == dataset_id,
        group_id,
        partition_id,
    )
    return rows[0], pending


async def _checked_group(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID,
    partition_id: str | None,
) -> Checked:
    """A group partition's board once the viewer passes the read rule, and the judge row
    when they pass it over both; a judge they may not read is left out, never named."""
    resolved = await _resolve_benchmark_board(
        session, benchmark, group_id, partition_id, None
    )
    return await _authorize_benchmark_board(session, principal, benchmark, resolved)


async def read_dataset_stats(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID | None,
    partition_id: str | None,
    settings_id: UUID | None = None,
) -> bytes:
    """A dataset group's or model setup's stored board and public judge pairing as JSON:
    an authorized grant, else refused for an unreadable trial with hidden aliased."""
    granted = await _authorized_document(
        session,
        principal,
        dataset_id,
        group_id,
        partition_id,
        settings_id,
        owner_kind="dataset",
    )
    if granted is not None:
        return granted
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
    *,
    include_pending: bool = False,
) -> dict[str, Any]:
    """One dataset group's or model setup's board status: an authorized grant's stored
    status, `{"kind": "pending"}` when owed, else the checked board read's status."""
    granted, auth_owed, held = await _authorized_status(
        session,
        principal,
        None,
        group_id,
        partition_id,
        settings_id,
        include_pending,
        dataset_id=dataset_id,
    )
    if granted is not None:
        return await _replication(session, principal, granted, held=held)
    if include_pending and auth_owed:
        return {"kind": "pending"}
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
        held=held,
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
    session: AsyncSession,
    principal: Principal,
    status: dict[str, Any],
    *,
    held: Sequence[str] | None = None,
) -> dict[str, Any]:
    """*status* with whether Zero serves its board and pairing to *principal*, so the
    page waits for the replica only when a stored key of each is one it holds."""
    ids = {UUID(status["board_id"])}
    if status["judge_board_id"]:
        ids.add(UUID(status["judge_board_id"]))
    keys = list(held) if held is not None else await viewer_run_keys(session, principal)
    # Review finding (a stored key serves a board the live rule now refuses) stands as
    # planned (STA-69, "Narrowed run rows"): one run-pass commit rewrites a narrowed
    # trial's keys and its boards', where the endpoint's recheck took up to 5 s, and
    # the caller's read rule has already passed here.
    served = sa.select(AnalyzeBoardKey.board_id).where(
        AnalyzeBoardKey.board_id == sa.any_(uuid_array(list(ids))),
        AnalyzeBoardKey.key == sa.any_(text_array(keys)),
    )
    replicated = ids <= set(await session.scalars(served))
    parts_digest = (
        await view_parts_digest(
            session,
            UUID(status["board_id"]),
            UUID(status["judge_board_id"]) if status["judge_board_id"] else None,
        )
        if replicated and not status.get("building")
        else None
    )
    return {**status, "replicated": replicated, "parts_digest": parts_digest}


async def _checked_dataset(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    group_id: UUID,
    partition_id: str | None,
) -> Checked:
    """A dataset group's board once the viewer passes the read rule, and the judge row
    when they pass it over both; a judge they may not read is left out, never named."""
    group = await readable_group(session, dataset_id, principal, group_id)
    if group is None:
        raise AnalyzeStatsUnavailable("no such leaderboard group")
    stored, pending = await dataset_partition(
        session, dataset_id, group_id, partition_id
    )
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset_id)
    # A public board stores no run, and a custom board's runs are its creator's, the
    # one reader its group has, so the trial-set check is the whole rule.
    trials = frozenset(stored.trial_ids)
    if judge is None or not await trial_set_readable(
        session, principal, trials | frozenset(judge.trial_ids)
    ):
        judge = None
        await authorize_trial_set(session, principal, trials)
    # The flags cover every task the group compares, as a custom group's flags do.
    families = sorted(_compared_families(group))
    compared = _compared_tasks(families)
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


#: The status fields a board read puts in its `stats`, each counted for its viewer.
_VIEWER_STATS = ("regrades", "judging", "invented_claims")


@dataclass(frozen=True)
class IntrinsicStatus:
    """Board-intrinsic status fields shared across every authorized audience."""

    scores_updating: bool
    scores_stale: bool
    run_in_progress: bool
    building: bool


async def _intrinsic_status(
    session: AsyncSession,
    stored: StoredBoard,
    judge: StoredBoard | None,
    compared: sa.Select[Any],
    pending: bool,
) -> IntrinsicStatus:
    """Compute viewer-independent score flags, marks and build state once per pair."""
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
    marks = await marks_of(session, boards)
    # Check for a placeholder before the grade read, as a build can finish during it.
    building = await _building(session, stored, pending)
    return IntrinsicStatus(
        scores_updating=updating or bool(marks),
        scores_stale=stale,
        # Review (CWE-200, a REST-only reader learns of another owner's run) does not
        # hold: this says only that a run on a board task is unsettled, naming no run,
        # owner or task, and `scores_updating` already told that reader a score landed.
        # Review (a score mark that outlived its run reads as a run going) does not
        # hold on the normal path: a run's end sets a data mark in its own projection,
        # so only a lost run end leaves one, and a run-activity check to cover that
        # adds a query to every status read.
        run_in_progress=marks.get(stored.board_id, ("", ""))[1] == SCORE,
        building=building,
    )


async def _status_with_intrinsic(
    session: AsyncSession,
    principal: Principal,
    stored: StoredBoard,
    judge: StoredBoard | None,
    intrinsic: IntrinsicStatus,
) -> dict[str, Any]:
    """Combine shared intrinsic flags with this viewer's grades and claim counts."""
    # One snapshot of the runs' roots, grades and this viewer's access; the board's
    # trial ids are from its own earlier read, a window this read does not close.
    grades = await visible_grades(session, principal, stored.trial_ids)
    return {
        "board_id": str(stored.board_id),
        "judge_board_id": str(judge.board_id) if judge else None,
        "computed_at": stored.computed_at.isoformat(),
        "scores_updating": intrinsic.scores_updating,
        "scores_stale": intrinsic.scores_stale,
        "run_in_progress": intrinsic.run_in_progress,
        "building": intrinsic.building,
        # Per viewer, so the count reveals no grade from a job this viewer cannot read.
        "regrades": _regrades(grades),
        # Per viewer like the regrades, so the shared document cannot hold it; the page
        # reads status on a replica change, never a timer.
        "judging": await board_judging(session, stored.board_id, grades),
        # Per viewer as well: a label counts only from a report this viewer may read.
        "invented_claims": await board_invented_claims(
            session, principal, stored.board_id, stored.trial_ids
        ),
    }


async def _status(
    session: AsyncSession,
    principal: Principal,
    stored: StoredBoard,
    judge: StoredBoard | None,
    compared: sa.Select[Any],
    pending: bool,
) -> dict[str, Any]:
    """A checked board's ids, when it was calculated, the score flags over its covered
    trials' tasks and `compared`, and this viewer's `_VIEWER_STATS`."""
    intrinsic = await _intrinsic_status(session, stored, judge, compared, pending)
    return await _status_with_intrinsic(session, principal, stored, judge, intrinsic)


#: A JSON string literal holding a `/` or an escape, as every `org/name` key does
#: however it is rendered: each one that could name a hidden task.
_SLASHED = re.compile(r'"[^"\\/]*(?:/|\\.)[^"\\]*(?:\\.[^"\\]*)*"')


def _alias_edits(
    names: dict[str, str],
    cases: dict[str, str],
    stats: dict[str, Any] | None,
) -> tuple[
    Callable[[list[Any], str], str | None], Callable[[dict[str, Any]], dict[str, Any]]
]:
    """`assemble_text`'s edits aliasing hidden tasks; for the board (`stats` set) they
    also rewrite its task fields, trim thin sectors and add the viewer's stats."""
    visible_steps = False

    def literal(found: re.Match[str]) -> str:
        """A string literal, its decoded value compared, aliased if it is hidden."""
        text = found.group()
        alias = names.get(json.loads(text) if "\\" in text else text[1:-1])
        return text if alias is None else json.dumps(alias)

    def edit(key: list[Any], text: str) -> str | None:
        """Alias hidden keys and omit pooled step data whenever any task is hidden."""
        nonlocal visible_steps
        if stats is not None and key[0] == "tasks" and (names or cases):
            aliased, visible_steps = _tasks_aliased(text, names, cases)
            return aliased
        if not names:
            return text
        # A hidden trial can contribute steps even if its task never declared them.
        if key[0] == "workflow_steps":
            return None
        if key[0] == "team_seats":
            seats = json.loads(text)
            for seat in seats:
                seat.pop("steps", None)
            return json.dumps(_relabel(seats, names), separators=(",", ":"))
        own = {k: json.dumps(k, ensure_ascii=False) for k in key[1:] if "/" in str(k)}
        # An escape, or a `/` outside the part's own keys, may belong to another task's
        # key, so then every literal holding either is decoded and compared.
        if "\\" in text or text.count("/") != sum(
            text.count(token) * k.count("/") for k, token in own.items()
        ):
            return _SLASHED.sub(literal, text)
        # Review finding (this replace also rewrites a key inside a longer string) does
        # not hold: the token keeps its quotes and JSON has no `/` outside strings, so
        # it matches only a whole literal; a longer string holding the key adds a `/`
        # the count above misses, and that text takes the decode path.
        for k in own.keys() & names.keys():
            text = text.replace(own[k], json.dumps(names[k]))
        return text

    def edit_rest(rest: dict[str, Any]) -> dict[str, Any]:
        """The board-wide part aliased, and for the board its sectors and stats."""
        # Review finding (parsing this part on every read keeps the stall) does not
        # hold: on a board of RandomBench's 6,172 parts it is 1.07 MB of 34.7 MB, and
        # the whole splice, this parse included, took 18-26 ms against the old 422 ms.
        if names:
            rest = _relabel(rest, names)
            rest.pop(STEP_ROLLUPS, None)
            for config in rest.get("configurations", ()):
                config.pop("oversized_reward_records", None)
        if names and not visible_steps and isinstance(rest.get("workflow_modes"), list):
            modes = [m for m in rest["workflow_modes"] if m != "multi_step"]
            if modes and modes != ["single"]:
                rest["workflow_modes"] = modes
            else:
                rest.pop("workflow_modes", None)
        if stats is not None:
            _trim_hidden_sectors(rest, set(names.values()))
            rest.setdefault("stats", {}).update(stats)
        return rest

    return edit, edit_rest


def _tasks_aliased(
    text: str, names: dict[str, str], cases: dict[str, str]
) -> tuple[str, bool]:
    """The board's `tasks` part, hidden tasks' fields aliased and step flags stripped,
    plus whether any visible task carries `has_steps`."""
    tasks = _relabel(json.loads(text), names)
    hidden = set(names.values())
    visible_steps = False
    # By key, not bare name: another org's visible task of the same name keeps it. A
    # case is any author's string, so only the board's case fields change.
    for task in tasks:
        if task["task"] in hidden:
            task["name"], task["org"] = task["task"], None
            task.pop("has_steps", None)
        elif task.get("has_steps"):
            visible_steps = True
        task["case"] = cases.get(task["case"], task["case"])
    return json.dumps(tasks, separators=(",", ":")), visible_steps


async def _served(
    session: AsyncSession,
    principal: Principal,
    stored: StoredBoard,
    judge: StoredBoard | None,
    compared: sa.Select[Any],
    pending: bool,
    benchmark_id: UUID | None = None,
) -> bytes:
    """A checked board as its viewer reads it, as JSON spliced from its parts' stored
    text: the status, hidden tasks aliased, and this viewer's regrade counts."""
    status = await _status(session, principal, stored, judge, compared, pending)
    if status["building"]:
        raise AnalyzeStatsUnavailable("this board is being built")
    covered = [*stored.trial_ids, *(judge.trial_ids if judge else ())]
    texts = await read_texts(
        session, [stored.board_id, *([judge.board_id] if judge else [])]
    )
    names, cases = await _hidden_tasks(session, principal, covered, benchmark_id)
    # Review finding (hidden tasks' `judge:<criterion>` keys stay unaliased) does not
    # hold: the trial-set read serves the same viewer every trial's `criterion_results`
    # under the same check.
    if names:
        return await asyncio.to_thread(_spliced, status, texts, names, cases)
    return _spliced(status, texts, names, cases)


def _spliced(
    status: dict[str, Any],
    texts: Mapping[UUID, list[tuple[str, str]]],
    names: dict[str, str],
    cases: dict[str, str],
) -> bytes:
    """The board read's JSON: *status*'s fields, its board and judge pairing spliced
    from their parts' *texts*, hidden tasks aliased and the viewer's stats added."""
    stats = {k: status[k] for k in _VIEWER_STATS}
    parts = texts.get(UUID(str(status["board_id"])), [])
    board = assemble_text(parts, *_alias_edits(names, cases, stats))
    judge_id = status["judge_board_id"]
    judged = texts.get(UUID(str(judge_id))) if judge_id else None
    paired = (
        "null"
        if judged is None
        else assemble_text(judged, *_alias_edits(names, cases, None))
    )
    fields = {k: v for k, v in status.items() if k not in (*_VIEWER_STATS, "building")}
    head = json.dumps(fields, separators=(",", ":"))[:-1]
    return f'{head},"board":{board},"judge":{paired}}}'.encode()
