"""Unit tests for a private benchmark's rounds: the live page, the store build and the
stored page with its updating flags, on a fake session with no database."""

from __future__ import annotations

import operator
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import ADMIN, OWNER, Result, Session, benchmark
from sqlalchemy.dialects import postgresql
from sqlglot import exp, parse_one
from sqlglot.executor import execute
from sqlglot.executor.python import ENV

import ge_api.services.custom_benchmark_run_scores as rs
from ge_api.db.tables import (
    CustomBenchmark,
    StoredBenchmarkRoundRow,
    StoredBenchmarkRounds,
    TrialOutcome,
)
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import CustomBenchmarkRoundRead, LeaderboardComparisonGroup
from ge_api.services import analyze_stats
from ge_api.services.evaluation_config import round_identity_digest
from ge_api.services.retained_metrics import RETAINED_METRIC_FIELDS
from ge_api.services.run_group_visibility import BoundViewer, viewer_statement
from ge_api.services.task_access import AudiencePrincipal
from ge_core.ports.identity import Principal, Role

AT = datetime(2026, 11, 2, 9, tzinfo=UTC)
JUDGE = {
    "backend": "task_default",
    "model": "task_default",
    "effort": "provider_default",
}


class RoundSession(Session):
    """The queued fake session, checking that each queued row carries the columns its
    statement selects, so a fixture cannot drift from the query it answers."""

    # Review finding shown invalid: the round reads' filters, order and page bounds are
    # SQL that only a database could run (Tests 5) and a text assert would pin
    # (STA-264); the PR body lists them as executed, not pinned.
    async def execute(self, statement: Any, *args: object) -> Result:
        """The next queued answer, once each row matches the statement's columns."""
        answer = await super().execute(statement, *args)
        columns = list(statement.selected_columns.keys())
        for row in answer.rows:
            if isinstance(row, tuple):
                assert len(row) == len(columns)
            else:
                names = row if isinstance(row, dict) else vars(row)
                assert sorted(names) == sorted(columns)
        return answer


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The reads the module imports by name, answered from what a test sets: task state
    by task id, marks by board, logged efforts by digest, saved comparisons."""
    state = SimpleNamespace(
        queued=set(), failed=set(), marked=set(), efforts={}, definitions=[]
    )

    async def scores_state(_session: object, task_ids: Iterable[UUID]) -> Any:
        """Updating while a task's score is queued, stale while one failed."""
        ids = set(task_ids)
        return bool(ids & state.queued), bool(ids & state.failed)

    async def marks_of(_session: object, board_ids: Iterable[UUID]) -> Any:
        """Each marked board's mark as (digest, why)."""
        return {
            board: ("sha256:mark", "rebuild")
            for board in board_ids
            if board in state.marked
        }

    async def observed_efforts(_session: object, digests: Iterable[str]) -> Any:
        """The effort levels logged for the digests asked about."""
        return {
            digest: state.efforts[digest]
            for digest in digests
            if digest in state.efforts
        }

    async def definitions(_session: object) -> Any:
        """The comparisons the owner saved."""
        return state.definitions

    monkeypatch.setattr(rs, "scores_state", scores_state)
    monkeypatch.setattr(rs, "marks_of", marks_of)
    monkeypatch.setattr(rs, "observed_efforts", observed_efforts)
    monkeypatch.setattr(
        rs, "benchmark_owner", lambda _b: SimpleNamespace(definitions=definitions)
    )
    return state


def config(model: str = "gpt-5", effort: str = "high") -> dict[str, Any]:
    """A round's configuration document as its trials record it."""
    return {
        "model_provider": "openai",
        "model_name": model,
        "harness": "codex",
        "harness_version": "1.0.0",
        "reasoning_effort": effort,
        "agent_options": {},
        "credential_source": "platform",
        "environment": {"type": "docker", "source_build": False},
        "judge": {**JUDGE, "credential_source": "platform"},
    }


def round_row(
    group: UUID, document: dict[str, Any], *, number: int = 1, **figures: Any
) -> dict[str, Any]:
    """A ranked-rounds row as its statement returns it: four of eight tasks graded 1, 1,
    0 and 0, every figure reported, with *figures* replacing any of them."""
    row: dict[str, Any] = {
        "config_digest": round_identity_digest(document),
        "config": document,
        "round_pool": str(group),
        "round_number": number,
        "score": 0.5,
        "completed_at": AT,
        "covered_tasks": 4,
        **{f"retained_{field}": None for field in RETAINED_METRIC_FIELDS},
        "retained_pricing_basis": None,
        "retained_recorded_cost_scope": None,
        "retained_missing_trajectory_inventory": False,
        "cost_usd": 4.0,
        "cost_covered_tasks": 4,
        "runtime_seconds": 120.0,
        "runtime_covered_tasks": 4,
        "attempt_count": 5,
        "best_grade": 1.0,
        "full_marks": 2,
        "reward_with_cost": 2.0,
        "input_tokens": Decimal(1000),
        "cache_tokens": Decimal(240),
        "output_tokens": Decimal(200),
        "token_covered_tasks": 4,
        "ratio_cache": Decimal(240),
        "ratio_input": Decimal(800),
        "timeout_trials": 2,
        "group_id": group,
        "group_submitted_at": AT,
        "selected_task_count": 8,
        "complete": False,
    }
    return row | figures


def stored(row: dict[str, Any]) -> dict[str, Any]:
    """*row* as a store build reads it, with the graded trials it aggregated."""
    return row | {"trial_ids": [uuid4() for _ in range(int(row["covered_tasks"]))]}


def round_read(group: UUID) -> CustomBenchmarkRoundRead:
    """A round as a rebuild stores it on the page."""
    return CustomBenchmarkRoundRead(
        group_id=group,
        group_submitted_at=AT,
        configuration=public_configuration(config(), [], levels=()),
        round_number=1,
        score=0.5,
        best_grade=1.0,
        task_count=8,
        covered_tasks=4,
        complete=False,
        completed_at=AT,
        full_marks_tasks=2,
        cost_covered_tasks=0,
        token_covered_tasks=0,
        runtime_covered_tasks=0,
        attempt_count=4,
        retry_rate=0.0,
        timeout_trials=0,
        timeout_rate=0.0,
        error_trials=0,
        error_rate=0.0,
    )


def header(held: CustomBenchmark, **columns: Any) -> StoredBenchmarkRounds:
    """The stored page's header row for *held*, covering no task or trial by default."""
    values: dict[str, Any] = {
        "benchmark_id": held.benchmark_id,
        "computed_at": AT,
        "generation": 17,
        "unattributed_failures": [],
        "trial_ids": [],
        "run_group_ids": [],
        "named_run_group_ids": [],
        "task_ids": [],
        "page_trial_ids": [],
    }
    return StoredBenchmarkRounds(**(values | columns))


async def test_a_round_reports_its_rates_and_leaves_unreported_figures_empty(
    seams: SimpleNamespace,
) -> None:
    """A round's rates come from its trials and its target's errors; figures no trial
    reported show empty, never 0, as does reward per dollar on a round that cost $0."""
    held, run = benchmark(), uuid4()
    retained: dict[str, Any] = {
        "retained_total_trajectories": Decimal(4),
        "retained_observed_trajectories": Decimal(4),
        "retained_known_cost_usd": 1.25,
        "retained_cost_usd_covered_trajectories": Decimal(4),
    }
    covered = round_row(run, config("gpt-5"), **retained)
    bare = round_row(
        run,
        config("gpt-4.1"),
        cost_usd=None,
        cost_covered_tasks=0,
        reward_with_cost=None,
        runtime_seconds=None,
        runtime_covered_tasks=0,
        input_tokens=None,
        cache_tokens=None,
        output_tokens=None,
        token_covered_tasks=0,
        ratio_cache=None,
        ratio_input=None,
    )
    free = round_row(run, config("o3"), cost_usd=0.0)
    pool = str(run)
    digests = [row["config_digest"] for row in (covered, bare, free)]
    session = RoundSession(
        scalars=[[], [run]],
        scalar=[3],
        executes=[
            [covered, bare, free],
            [(pool, digest, 4) for digest in digests],
            [(pool, digests[0], 1)],
            [],
        ],
    )

    page = await rs.custom_benchmark_rounds(session, held, OWNER, limit=10, offset=0)

    first, second, third = page.rows
    assert page.total == 3
    assert (first.cost_usd, first.cost_per_full_marks_task) == (4.0, 2.0)
    assert (first.reward_per_dollar, first.cache_ratio) == (0.5, 0.3)
    assert (first.input_tokens, first.runtime_seconds) == (1000, 120.0)
    assert (first.retry_rate, first.timeout_rate, first.error_rate) == (0.25, 0.5, 0.2)
    assert first.retained_metrics is not None
    assert (
        first.retained_metrics.total_trajectories,
        first.retained_metrics.known_cost_usd,
    ) == (4, 1.25)
    assert (second.cost_usd, second.cost_per_full_marks_task) == (None, None)
    assert (second.reward_per_dollar, second.cache_ratio) == (None, None)
    assert (second.input_tokens, second.runtime_seconds) == (None, None)
    assert (second.error_rate, second.retained_metrics) == (0.0, None)
    assert (third.cost_usd, third.reward_per_dollar) == (0.0, None)


async def test_a_round_lists_its_own_judges_and_the_effort_its_trials_logged(
    seams: SimpleNamespace,
) -> None:
    """Each round lists only its own judges, summing the shares of one public judge, and
    a provider-default request shows the effort level its trials logged."""
    held, run = benchmark(), uuid4()
    document = config(effort="provider_default")
    first, second = round_row(run, document), round_row(run, document, number=2)
    pool, digest = str(run), first["config_digest"]
    seams.efforts[digest] = ("high",)
    grader = {"backend": "openai", "model": "gpt-5-mini", "effort": "low"}
    session = RoundSession(
        scalars=[[], [run]],
        scalar=[2],
        executes=[
            [first, second],
            [(pool, digest, 8)],
            [],
            [
                (pool, digest, 1, JUDGE | {"credential_source": "platform"}, 3),
                (pool, digest, 1, JUDGE | {"credential_source": "byo_api_key"}, 1),
                (pool, digest, 2, grader | {"credential_source": "platform"}, 4),
            ],
        ],
    )

    page = await rs.custom_benchmark_rounds(session, held, OWNER, limit=10, offset=0)

    one, two = (row.configuration for row in page.rows)
    shown = [
        [judge.model_dump() for judge in configuration.judges]
        for configuration in (one, two)
    ]
    assert shown == [
        [JUDGE | {"model_quantization": None, "trial_count": 4}],
        [grader | {"model_quantization": None, "trial_count": 4}],
    ]
    assert (one.effective_reasoning_effort, two.effective_reasoning_effort) == (
        "high",
        "high",
    )


@pytest.mark.parametrize(
    ("offset", "listed"), [(0, ("shown", "idle")), (5, ("shown",))]
)
async def test_unowned_failures_show_beside_their_run_or_on_the_first_page(
    seams: SimpleNamespace, offset: int, listed: tuple[str, ...]
) -> None:
    """Failures that never resolved a configuration show beside their run's rounds; a
    run with no round at all is listed on the first page only."""
    held = benchmark()
    runs = {"shown": uuid4(), "elsewhere": uuid4(), "idle": uuid4()}
    row = round_row(runs["shown"], config())
    failed = {"shown": 2, "elsewhere": 3, "idle": 1}
    session = RoundSession(
        scalars=[[], [runs["shown"], runs["elsewhere"]]],
        scalar=[9],
        executes=[
            [row],
            [(str(runs["shown"]), row["config_digest"], 4)],
            [(str(runs[name]), None, count) for name, count in failed.items()],
            [],
        ],
    )

    page = await rs.custom_benchmark_rounds(
        session, held, OWNER, limit=1, offset=offset
    )

    assert [
        (item.group_id, item.failed_trials) for item in page.unattributed
    ] == sorted(
        ((runs[name], failed[name]) for name in listed), key=lambda item: str(item[0])
    )


async def test_a_run_with_no_round_lists_only_its_own_unowned_failures(
    seams: SimpleNamespace,
) -> None:
    """Filtered to a run that has no round, the page is empty and lists that run's
    unresolved failures, never another run's."""
    held, run, other = benchmark(), uuid4(), uuid4()
    session = RoundSession(
        scalars=[[], []],
        scalar=[0],
        executes=[[], [], [(str(run), None, 2), (str(other), None, 1)]],
    )

    page = await rs.custom_benchmark_rounds(
        session, held, OWNER, limit=10, offset=0, group_id=run
    )

    assert (page.rows, page.total) == ([], 0)
    assert [(item.group_id, item.failed_trials) for item in page.unattributed] == [
        (run, 2)
    ]


@pytest.mark.parametrize(
    ("state", "flags"),
    [
        ("queued", (True, False)),
        ("failed", (False, True)),
        ("elsewhere", (False, False)),
    ],
)
async def test_a_live_page_is_updating_or_stale_by_its_runs_task_scores(
    seams: SimpleNamespace, state: str, flags: tuple[bool, bool]
) -> None:
    """A live page is updating while a task its runs hold has a queued score, and
    stale while one failed to project; another task's state does not count."""
    held, task_id = benchmark(), uuid4()
    getattr(seams, "queued" if state == "elsewhere" else state).add(
        uuid4() if state == "elsewhere" else task_id
    )
    session = RoundSession(scalars=[[task_id], []], scalar=[0], executes=[[], [], []])

    page = await rs.custom_benchmark_rounds(session, held, OWNER, limit=10, offset=0)

    assert (page.updating, page.stale) == flags


async def test_a_store_build_keeps_each_round_its_trials_and_what_it_covered(
    seams: SimpleNamespace,
) -> None:
    """A rebuild stores every round with the graded trials it aggregated, the failures
    no configuration owns, and the runs, tasks and trials it covered."""
    held, run, failing = benchmark(), uuid4(), uuid4()
    first = stored(round_row(run, config("gpt-5")))
    second = stored(round_row(run, config("gpt-4.1"), number=2))
    ungraded, slot_task, trial_task = uuid4(), uuid4(), uuid4()
    pool = str(run)
    session = RoundSession(
        scalar=[2],
        executes=[
            [first, second],
            [(pool, first["config_digest"], 4), (pool, second["config_digest"], 4)],
            [(str(failing), None, 1, [ungraded])],
            [],
        ],
        scalars=[[run], [failing, run], [slot_task], [trial_task]],
    )

    written = await rs.rounds_for_store(session, held, OWNER)

    graded = [*first["trial_ids"], *second["trial_ids"]]
    assert [
        (source.config_digest, source.round_pool, source.read.round_number)
        for source in written.sources
    ] == [(first["config_digest"], pool, 1), (second["config_digest"], pool, 2)]
    assert [list(source.trial_ids) for source in written.sources] == [
        first["trial_ids"],
        second["trial_ids"],
    ]
    assert written.unattributed == [{"group_id": str(failing), "failed_trials": 1}]
    assert written.trial_ids == sorted(graded, key=str)
    assert written.page_trial_ids == sorted([*graded, ungraded], key=str)
    assert written.run_group_ids == sorted([run, failing], key=str)
    assert written.named_run_group_ids == [run]
    assert written.task_ids == sorted([slot_task, trial_task], key=str)


@pytest.mark.parametrize(
    ("group", "offset", "ranked", "score", "listed"),
    [
        (None, 0, ("shown", "elsewhere"), "queued", ("shown", "idle")),
        (None, 1, ("shown", "elsewhere"), "queued", ("shown",)),
        ("shown", 0, ("shown",), "queued", ("shown",)),
        ("idle", 0, (), "failed", ("idle",)),
    ],
)
async def test_a_stored_page_reads_its_rounds_failures_and_flags(
    seams: SimpleNamespace,
    group: str | None,
    offset: int,
    ranked: tuple[str, ...],
    score: str,
    listed: tuple[str, ...],
) -> None:
    """A stored page lists its rounds, total and the live page's unowned failures, even
    for a run with no rows; a queued score makes it updating, a failed one stale."""
    held, task_id = benchmark(), uuid4()
    runs = {"shown": uuid4(), "elsewhere": uuid4(), "idle": uuid4()}
    rows = [round_read(runs["shown"])] if ranked else []
    failed = {"shown": 2, "elsewhere": 3, "idle": 1}
    # With no rows, Postgres returns NULL for the ranked-id and payload aggregates.
    page_row = SimpleNamespace(
        unattributed_failures=[
            {"group_id": str(runs[name]), "failed_trials": count}
            for name, count in failed.items()
        ],
        total=3 if group is None else len(rows),
        ranked_ids=[runs[name] for name in ranked] or None,
        payloads=[row.model_dump(mode="json") for row in rows] or None,
    )
    getattr(seams, score).add(task_id)
    if group is None:
        flag_reads: dict[str, Any] = {"scalars": [[]], "scalar": [None, None, None]}
    else:
        flag_reads = {"scalars": [[task_id], []], "scalar": [runs[group], None, None]}
    session = RoundSession(
        executes=[[page_row]],
        gets={(CustomBenchmark, held.benchmark_id): held},
        **flag_reads,
    )

    page = await rs.stored_rounds_page(
        session,
        rs.HeldRounds.capture(header(held, task_ids=[task_id])),
        principal=OWNER,
        limit=1,
        offset=offset,
        group_id=None if group is None else runs[group],
    )

    assert page is not None
    assert (page.rows, page.total) == (rows, page_row.total)
    assert (page.updating, page.stale) == (score == "queued", score == "failed")
    assert [(item.group_id, item.failed_trials) for item in page.unattributed] == [
        (runs[name], failed[name]) for name in listed
    ]


@pytest.mark.parametrize("gone", ["generation", "payload", "failures"])
async def test_a_stored_page_is_none_once_its_generation_or_shape_is_gone(
    seams: SimpleNamespace, gone: str
) -> None:
    """A stored page is None when its generation was replaced, or when a stored round
    or failure count no longer validates, so the reader falls back to a live read."""
    held, run = benchmark(), uuid4()
    page_row = SimpleNamespace(
        unattributed_failures=[
            {"group_id": str(run), "failed_trials": 0 if gone == "failures" else 1}
        ],
        total=1,
        ranked_ids=[run],
        payloads=[
            {"group_id": str(run)}
            if gone == "payload"
            else round_read(run).model_dump(mode="json")
        ],
    )
    session = RoundSession(executes=[[] if gone == "generation" else [page_row]])

    page = await rs.stored_rounds_page(
        session,
        rs.HeldRounds.capture(header(held)),
        principal=OWNER,
        limit=10,
        offset=0,
    )

    assert page is None


RUN = uuid4()


# Review finding shown invalid: a save refuses a comparison with an empty run list
# ("select visible contributing run groups", `leaderboard_groups.py`), and the legacy
# group skips that check, so no stored non-legacy comparison has one (Tests 3).
@pytest.mark.parametrize(
    ("columns", "run_tasks", "covers"),
    [
        ({"legacy": True, "run_group_ids": []}, [], True),
        ({"run_group_ids": [RUN]}, [], True),
        ({"run_group_ids": [uuid4()], "task_ids": [RUN]}, [RUN], False),
        ({"task_ids": [RUN]}, [RUN, uuid4()], True),
        ({"task_ids": [uuid4()]}, [RUN], False),
        ({}, [], True),
    ],
)
def test_a_saved_comparison_covers_its_listed_runs_or_runs_sharing_its_tasks(
    columns: dict[str, Any], run_tasks: list[UUID], covers: bool
) -> None:
    """The legacy comparison and an unfiltered one cover every run; a run list covers
    only its runs even when tasks overlap; a task filter covers runs sharing a task."""
    group = LeaderboardComparisonGroup(group_id=uuid4(), name="Group", **columns)

    assert rs._comparison_covers(group, RUN, run_tasks) is covers


@pytest.mark.parametrize(
    ("marked", "updating"), [("group", True), ("judge", True), (None, False)]
)
async def test_a_benchmark_page_is_updating_while_a_group_or_judge_board_is_marked(
    seams: SimpleNamespace, marked: str | None, updating: bool
) -> None:
    """Unfiltered, the page passes every group board and the judge board, and is
    updating while any of them carries a mark."""
    held = benchmark()
    boards = {"group": uuid4(), "judge": uuid4()}
    if marked is not None:
        seams.marked.add(boards[marked])
    session = RoundSession(
        scalars=[[boards["group"]]],
        scalar=[boards["judge"], None, None],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )

    flags = await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(header(held)), OWNER, None
    )

    assert flags == (updating, False)


@pytest.mark.parametrize(
    ("graded", "ungraded", "failed", "flags"),
    [
        (True, None, False, (True, False)),
        (None, True, False, (True, False)),
        (None, None, True, (False, True)),
    ],
)
async def test_a_page_is_updating_once_a_finished_trial_is_missing_from_the_store(
    seams: SimpleNamespace,
    graded: bool | None,
    ungraded: bool | None,
    failed: bool,
    flags: tuple[bool, bool],
) -> None:
    """A finished graded or errored trial the stored page lacks makes it updating; a
    failed projection of a covered task makes it stale."""
    held, task_id = benchmark(), uuid4()
    if failed:
        seams.failed.add(task_id)
    session = RoundSession(
        scalars=[[]],
        scalar=[None, graded, ungraded],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )

    result = await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(header(held, task_ids=[task_id])), OWNER, None
    )

    assert result == flags


# Review finding shown invalid: the read picks the covering groups' boards in SQL,
# which only a database could run (Tests 5, STA-264). Which groups cover the run is
# the code's choice, pinned here: the uncovered case queues a marked board.
@pytest.mark.parametrize("covering", [True, False])
async def test_a_run_page_follows_only_the_comparisons_covering_that_run(
    seams: SimpleNamespace, covering: bool
) -> None:
    """Filtered to a run, the page passes the boards of the saved comparisons whose
    definition covers that run, and none when no comparison does."""
    held, run, board = benchmark(), uuid4(), uuid4()
    listed = run if covering else uuid4()
    seams.definitions = [
        LeaderboardComparisonGroup(
            group_id=uuid4(), name="Group", run_group_ids=[listed]
        ).model_dump(mode="json")
    ]
    seams.marked.add(board)
    session = RoundSession(
        scalars=[[uuid4()], [board]],
        scalar=[run, None, None],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )

    flags = await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(header(held)), OWNER, run
    )

    assert flags == (covering, False)


@pytest.mark.parametrize("covered", [True, False])
async def test_a_run_page_reads_the_runs_own_tasks(
    seams: SimpleNamespace, covered: bool
) -> None:
    """Filtered to a run, only that run's tasks make the page updating, not every task
    the stored page covers, whether or not a saved comparison covers the run."""
    held, run, run_task, other_task = benchmark(), uuid4(), uuid4(), uuid4()
    seams.queued.add(run_task)
    if not covered:
        seams.definitions = [
            LeaderboardComparisonGroup(
                group_id=uuid4(), name="Group", run_group_ids=[uuid4()]
            ).model_dump(mode="json")
        ]
    session = RoundSession(
        scalars=[[run_task], []] if covered else [[run_task]],
        scalar=[run, None, None],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )

    flags = await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(header(held, task_ids=[other_task])), OWNER, run
    )

    assert flags == (True, False)


@pytest.mark.parametrize("missing", ["benchmark", "run"])
async def test_a_run_page_covers_nothing_for_a_hidden_run_or_a_gone_benchmark(
    seams: SimpleNamespace, missing: str
) -> None:
    """A run the viewer may not see, or a deleted benchmark, covers no task or board,
    so the stored page's own tasks do not make it updating."""
    held, run, task_id = benchmark(), uuid4(), uuid4()
    seams.queued.add(task_id)
    gets = (
        {} if missing == "benchmark" else {(CustomBenchmark, held.benchmark_id): held}
    )
    session = RoundSession(scalar=[None, None, None], gets=gets)

    flags = await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(header(held, task_ids=[task_id])), OWNER, run
    )

    assert flags == (False, False)


@pytest.mark.parametrize(
    ("stored_page", "present", "probes", "behind"),
    [
        (False, True, [True], False),
        (True, False, [True], False),
        (True, True, [None, True], True),
        (True, True, [None, None], False),
    ],
)
async def test_a_stored_page_is_behind_only_when_it_lacks_a_finished_trial(
    stored_page: bool, present: bool, probes: list[bool | None], behind: bool
) -> None:
    """A benchmark with no stored page reads live and is never behind; a stored page is
    behind once a finished trial its owner reads is missing from it."""
    held = benchmark()
    gets: dict[tuple[type, Any], Any] = {}
    if stored_page:
        gets[(StoredBenchmarkRounds, held.benchmark_id)] = header(held)
    if present:
        gets[(CustomBenchmark, held.benchmark_id)] = held
    session = RoundSession(scalar=probes, gets=gets)

    assert await rs.stored_rounds_behind(session, held.benchmark_id, OWNER) is behind


class Coverage:
    """A fake session answering each read by the table or CTE its SQL names."""

    def __init__(self, answers: dict[str, list[UUID]]) -> None:
        """Hold the ids each marker answers and the statements asked so far."""
        self.answers = answers
        self.asked: list[str] = []

    async def scalars(self, statement: Any) -> list[UUID]:
        """The ids of the one marker the statement's SQL contains."""
        sql = str(statement)
        self.asked.append(sql)
        (found,) = (ids for marker, ids in self.answers.items() if marker in sql)
        return found


def eligible_stub(scope: object, *, ungraded: bool = False) -> sa.CTE:
    """Stand in for the eligible-trials CTE, named by which kind it selects."""
    name = "eligible_ungraded" if ungraded else "eligible_all"
    return sa.select(sa.column("trial_id")).select_from(sa.table(name)).cte(name)


@pytest.fixture
def coverage(monkeypatch: pytest.MonkeyPatch) -> tuple[Coverage, dict[str, UUID]]:
    """A session over one graded, one ungraded, one slot and one trial-task id."""
    ids = {name: uuid4() for name in ("graded", "ungraded", "group", "slot", "task")}
    monkeypatch.setattr(rs, "eligible_round_trials", eligible_stub)
    monkeypatch.setattr(rs, "visible_benchmark_runs", lambda *_a, **_kw: (sa.true(),))
    session = Coverage(
        {
            "FROM eligible_all": [ids["graded"]],
            "FROM eligible_ungraded": [ids["ungraded"]],
            "FROM run_groups": [ids["group"]],
            "FROM run_group_tasks": [ids["slot"]],
            "FROM trials": [ids["task"]],
        }
    )
    return session, ids


@pytest.mark.asyncio
async def test_omitted_graded_ids_are_read_from_the_eligible_trials(
    coverage: tuple[Coverage, dict[str, UUID]],
) -> None:
    """With no graded list the graded trials come from the eligible read."""
    session: Any
    session, ids = coverage
    scope: Any = SimpleNamespace()

    found = await rs._stored_coverage(session, scope, OWNER, uuid4())

    assert found[0] == [ids["graded"]]
    assert found[3] == sorted([ids["graded"], ids["ungraded"]], key=str)
    assert sum("FROM eligible_all" in sql for sql in session.asked) == 1


@pytest.mark.asyncio
async def test_a_given_graded_list_is_kept_without_reading_the_eligible_trials(
    coverage: tuple[Coverage, dict[str, UUID]],
) -> None:
    """A caller's graded ids stand, and only the ungraded trials are read."""
    session: Any
    session, ids = coverage
    scope: Any = SimpleNamespace()
    given = [UUID(int=2), UUID(int=1)]

    found = await rs._stored_coverage(
        session,
        scope,
        OWNER,
        uuid4(),
        given,
    )

    assert found[0] == sorted(given, key=str)
    assert found[3] == sorted([*given, ids["ungraded"]], key=str)
    assert not any("FROM eligible_all" in sql for sql in session.asked)
    assert sum("FROM eligible_ungraded" in sql for sql in session.asked) == 1


@pytest.mark.asyncio
async def test_given_graded_and_ungraded_lists_skip_both_eligible_reads(
    coverage: tuple[Coverage, dict[str, UUID]],
) -> None:
    """When both graded and ungraded lists are supplied, neither eligible read runs."""
    session: Any
    session, _ids = coverage
    scope: Any = SimpleNamespace()
    given_graded = [UUID(int=2), UUID(int=1)]
    given_ungraded = [UUID(int=3)]

    found = await rs._stored_coverage(
        session, scope, OWNER, uuid4(), given_graded, given_ungraded
    )

    assert found[0] == sorted(given_graded, key=str)
    assert found[3] == sorted([*given_graded, *given_ungraded], key=str)
    assert not any("FROM eligible_all" in sql for sql in session.asked)
    assert not any("FROM eligible_ungraded" in sql for sql in session.asked)


@pytest.mark.asyncio
async def test_shadow_writer_stores_omissions_aligned_revisions_and_notifies_scores(
    seams: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow capture stores A+B in `page_trial_ids`, only hidden root C as omission,
    aligned groups with zero revision, and replaces the header with `scores` notify."""
    held = benchmark()
    visible_group, hidden_group, empty_group = sorted(
        [uuid4(), uuid4(), uuid4()], key=str
    )
    trial_a, trial_b, trial_c = uuid4(), uuid4(), uuid4()
    row = stored(round_row(visible_group, config("gpt-5"), covered_tasks=1)) | {
        "trial_ids": [trial_a]
    }
    pool = str(visible_group)

    read_session = RoundSession(
        scalar=[1],
        executes=[
            [row],
            [(pool, row["config_digest"], 1)],
            [(pool, row["config_digest"], 1, [trial_b])],
            [],
            [
                # Deliberately unsorted rows and an extra in-page trial to verify
                # canonical UUID alignment, revision=0 inclusion, and sparse omissions.
                {
                    "group_id": hidden_group,
                    "revision": 4,
                    "omission_trial_ids": [trial_c, trial_a],
                },
                {
                    "group_id": empty_group,
                    "revision": 0,
                    "omission_trial_ids": [],
                },
                {
                    "group_id": visible_group,
                    "revision": 2,
                    "omission_trial_ids": [trial_b],
                },
            ],
        ],
        scalars=[[visible_group], [visible_group], [], []],
    )

    written = await rs.rounds_for_store(read_session, held, OWNER)

    assert written.page_trial_ids == sorted([trial_a, trial_b], key=str)
    assert written.coverage_group_ids == [visible_group, hidden_group, empty_group]
    assert written.coverage_group_revisions == [2, 4, 0]
    assert written.coverage_omissions == {str(hidden_group): [str(trial_c)]}

    class _WriteRecorder:
        """Session double recording deletes, added ORM rows, flushes, and notifies."""

        def __init__(self) -> None:
            """Initialize recorded operations."""
            self.executed: list[str] = []
            self.added: list[Any] = []
            self.flushes = 0

        async def execute(self, statement: Any) -> Any:
            """Record each executed SQL statement."""
            self.executed.append(
                str(statement.compile(compile_kwargs={"literal_binds": True}))
            )
            return Result([])

        async def flush(self) -> None:
            """Count explicit flush boundaries."""
            self.flushes += 1

        def add(self, obj: Any) -> None:
            """Record a single ORM header write."""
            self.added.append(obj)

        def add_all(self, objs: Iterable[Any]) -> None:
            """Record bulk ORM round-row writes."""
            self.added.extend(objs)

    async def _share(_session: Any, _benchmark_id: UUID) -> bool:
        """Pretend the benchmark row exists and is key-shared."""
        return True

    monkeypatch.setattr(analyze_stats, "_share_benchmark", _share)
    write_session: Any = _WriteRecorder()
    await analyze_stats._write_stored_rounds(write_session, held.benchmark_id, written)

    headers = [
        obj for obj in write_session.added if isinstance(obj, StoredBenchmarkRounds)
    ]
    stored_rows = [
        obj for obj in write_session.added if isinstance(obj, StoredBenchmarkRoundRow)
    ]
    assert len(headers) == 1
    assert len(stored_rows) == 1
    assert headers[0].page_trial_ids == sorted([trial_a, trial_b], key=str)
    assert headers[0].coverage_group_ids == [visible_group, hidden_group, empty_group]
    assert headers[0].coverage_group_revisions == [2, 4, 0]
    assert headers[0].coverage_omissions == {str(hidden_group): [str(trial_c)]}
    assert not sa.inspect(headers[0]).attrs.generation.history.has_changes()
    assert any(
        "DELETE FROM stored_benchmark_rounds" in sql for sql in write_session.executed
    )
    assert any(
        "pg_notify('ge_live_changes', 'scores')" in sql
        for sql in write_session.executed
    )


@pytest.mark.asyncio
async def test_rounds_for_store_excludes_late_ungraded_trial_from_page_trial_ids(
    seams: SimpleNamespace,
) -> None:
    """An ungraded outcome committing after `_target_totals` must not enter
    `page_trial_ids` and must remain in `coverage_omissions`."""
    held = benchmark()
    visible_group = uuid4()
    trial_a, trial_late = uuid4(), uuid4()
    row = stored(round_row(visible_group, config("gpt-5"), covered_tasks=1)) | {
        "trial_ids": [trial_a]
    }
    pool = str(visible_group)

    class _RecordingRoundSession(RoundSession):
        """Track SQL statements and simulate a late ungraded read if re-queried."""

        def __init__(self) -> None:
            """Seed aggregates before `trial_late` and capture seeing `trial_late`."""
            super().__init__(
                scalar=[1],
                executes=[
                    [row],
                    [(pool, row["config_digest"], 1)],
                    [],
                    [],
                    [
                        {
                            "group_id": visible_group,
                            "revision": 2,
                            "omission_trial_ids": [trial_late],
                        }
                    ],
                ],
                scalars=[[visible_group], [visible_group], [], []],
            )
            self.capture_sql: str | None = None

        async def scalars(self, statement: Any) -> list[Any]:
            """Return `trial_late` if `_stored_coverage` re-reads ungraded trials."""
            sql = str(statement)
            if "trial_outcomes.ungraded" in sql:
                return [trial_late]
            return await super().scalars(statement)

        async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            """Record the capture statement's bound `page_trial_ids`."""
            sql = str(statement)
            if "run_group_revisions" in sql:
                self.capture_sql = str(
                    statement.compile(compile_kwargs={"literal_binds": True})
                )
            return await super().execute(statement, *args, **kwargs)

    session = _RecordingRoundSession()
    written = await rs.rounds_for_store(session, held, OWNER)

    assert written.page_trial_ids == [trial_a]
    assert trial_late not in written.page_trial_ids
    assert written.coverage_group_revisions == [2]
    assert written.coverage_omissions == {str(visible_group): [str(trial_late)]}
    assert session.capture_sql is not None
    assert str(trial_late) not in session.capture_sql


def proof(*dirty: UUID, omissions: Any = None, valid: bool = True) -> SimpleNamespace:
    """One comparison result for a matching generation."""
    return SimpleNamespace(
        valid=valid,
        dirty_ids=list(dirty),
        omissions={} if omissions is None else omissions,
    )


@pytest.mark.parametrize("busy", ["queued", "marked"])
async def test_certified_rounds_skip_history_and_keep_independent_flags(
    seams: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, busy: str
) -> None:
    """A mark or queue bypasses the proof. Once clear, neither reader needs history."""
    held, task, board = benchmark(), uuid4(), uuid4()
    page = header(held, task_ids=[task], page_trial_ids=[uuid4()])
    seams.failed.add(task)
    getattr(seams, busy).add(task if busy == "queued" else board)
    session: Any = RoundSession(
        gets={
            (CustomBenchmark, held.benchmark_id): held,
            (StoredBenchmarkRounds, held.benchmark_id): page,
        },
        scalars=[[board], [board]],
        scalar=[None, None],
        executes=[[proof()], [proof()]],
    )
    monkeypatch.setattr(rs, "eligible_round_trials", Mock(side_effect=AssertionError))
    assert await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(page), OWNER, None
    ) == (True, True)
    assert len(session.executes) == 2
    getattr(seams, busy).clear()
    assert await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(page), OWNER, None
    ) == (False, True)
    assert not await rs.stored_rounds_behind(session, held.benchmark_id, OWNER)
    assert not session.executes


def bound_values(statement: Any, values: Any = None) -> list[Any]:
    """The inputs a statement binds, taken from a call's *values* where it sends them,
    without depending on SQL text; a value the statement never uses is left out."""
    own = statement.compile().params
    return [(values or {}).get(name, value) for name, value in own.items()]


@pytest.mark.parametrize("ids", [[], [None], [uuid4()]])
async def test_replaced_rounds_recheck_the_held_ids_in_both_readers(
    seams: SimpleNamespace, ids: list[UUID | None]
) -> None:
    """B includes an ungraded trial absent from A. NULL in A makes != ALL unknown."""
    held, task, late = benchmark(), uuid4(), uuid4()
    page: Any = header(held, task_ids=[task], page_trial_ids=ids.copy())
    seams.failed.add(task)
    session: Any = RoundSession(
        gets={
            (CustomBenchmark, held.benchmark_id): held,
            (StoredBenchmarkRounds, held.benchmark_id): page,
        },
        scalars=[[]],
    )
    checks: list[Any] = []
    arms: list[Any] = []

    async def replace(statement: Any) -> Result:
        """A same-time replacement makes the proof query miss the held generation."""
        checks.append(statement)
        page.generation += 1
        page.page_trial_ids = [late]
        return Result()

    async def hit(statement: Any, values: Any = None) -> bool | None:
        """First the judge board, then graded and ungraded existence in each read."""
        if not checks:
            return None
        arms.append((statement, values))
        return True if len(arms) % 2 == 0 and None not in ids else None

    session.execute = AsyncMock(side_effect=replace)
    session.scalar = AsyncMock(side_effect=hit)
    expected = None not in ids
    assert await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(page), OWNER, None
    ) == (expected, True)
    page.generation, page.page_trial_ids = 17, ids.copy()
    assert await rs.stored_rounds_behind(session, held.benchmark_id, OWNER) is expected
    assert len(checks) == 2 and len(arms) == 4
    for check in checks:
        assert 17 in bound_values(check)
        assert ids not in bound_values(check)
    for arm in arms:
        assert ids in bound_values(*arm)
        assert [late] not in bound_values(*arm)
        assert any(
            node.operator is sa.sql.operators.ne
            and getattr(node.right, "operator", None) is sa.sql.operators.all_op
            for node in sa.sql.visitors.iterate(arm[0])
            if isinstance(node, sa.sql.elements.BinaryExpression)
        )


@pytest.mark.parametrize("matched", [False, True])
async def test_visible_omissions_need_exact_group_and_lineage_checks(
    seams: SimpleNamespace, matched: bool
) -> None:
    """A visible omission is just a candidate. The requested run still has to match."""
    held, run, late, saved = benchmark(), uuid4(), uuid4(), uuid4()
    page = header(held, page_trial_ids=[saved])
    session: Any = RoundSession(
        gets={(CustomBenchmark, held.benchmark_id): held},
        executes=[[proof(omissions={str(run): [str(late)]})]],
        scalars=[[], [], [late]],
        scalar=[run, None, matched],
    )
    session.scalar = AsyncMock(wraps=session.scalar)
    session.execute = AsyncMock(wraps=session.execute)
    result = await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(page), OWNER, run
    )
    assert result == (matched, False)
    assert run in bound_values(session.execute.await_args.args[0])
    assert session.scalar.await_count == 3
    for call in session.scalar.await_args_list[1:]:
        args = bound_values(*call.args)
        assert str(run) in args and [late] in args


@pytest.mark.parametrize(
    "viewer", [Principal(user_id="reader", role=Role.CONTRIBUTOR), ADMIN]
)
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("matched", [False, True])
async def test_public_candidates_share_one_exact_check(
    viewer: Principal, filtered: bool, matched: bool
) -> None:
    """Both kinds of omission share the published scope and held IDs."""
    held, run, late, saved = benchmark(visibility="public"), uuid4(), uuid4(), uuid4()
    page = rs.HeldRounds.capture(header(held, page_trial_ids=[saved]))
    session: Any = RoundSession(
        gets={(CustomBenchmark, held.benchmark_id): held},
        executes=[[proof(omissions={str(run): [str(late)]})]],
        scalars=[[late]],
        scalar=[matched, None],
    )
    session.scalar = AsyncMock(wraps=session.scalar)
    result = await rs._finished_trial_missing(
        session, page, viewer, run if filtered else None, repeatable=True
    )
    assert result is matched
    session.scalar.assert_awaited_once()
    query, values = session.scalar.await_args.args
    args = bound_values(query, values)
    assert [late] in args and [saved] in args
    assert (str(run) in args) is filtered
    assert viewer.user_id not in args
    assert any(
        {getattr(getattr(term, "element", term), "key", None) for term in node.clauses}
        == {TrialOutcome.eligible.key, TrialOutcome.ungraded.key}
        for node in sa.sql.visitors.iterate(query)
        if isinstance(node, sa.sql.elements.BooleanClauseList)
        and node.operator is sa.sql.operators.or_
    )


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
@pytest.mark.parametrize("visibility", ["public", "private"])
@pytest.mark.parametrize("filtered", [False, True])
async def test_two_readers_send_the_same_exact_check_with_their_own_values(
    visibility: str, filtered: bool, role: Role
) -> None:
    """The kept check carries no reader, benchmark, run or trial; each call binds its
    own, and neither a run filter nor an operator shares another shape's check."""
    sent: list[list[Any]] = []
    named: set[Any] = set()
    for name in ("first-reader", "second-reader"):
        held, run, late, saved = (
            benchmark(visibility=visibility),
            *(uuid4() for _ in range(3)),
        )
        session: Any = RoundSession(
            gets={(CustomBenchmark, held.benchmark_id): held},
            executes=[[proof(omissions={str(run): [str(late)]})]],
            scalars=[[late]],
            scalar=[None, None],
        )
        session.scalar = AsyncMock(wraps=session.scalar)
        assert not await rs._finished_trial_missing(
            session,
            rs.HeldRounds.capture(header(held, page_trial_ids=[saved])),
            Principal(user_id=name, role=role),
            run if filtered else None,
            repeatable=True,
        )
        calls = [call.args for call in session.scalar.await_args_list]
        for _, values in calls:
            assert values["benchmark_id"] == held.benchmark_id
            assert (values["candidate_ids"], values["held_ids"]) == ([late], [saved])
            assert values.get("viewer_id") == (None if visibility == "public" else name)
            assert values.get("round_pool") == (str(run) if filtered else None)
        sent.append([statement for statement, _ in calls])
        named |= {name, held.benchmark_id, run, str(run), late, saved}

    assert len(sent[0]) == (1 if visibility == "public" else 2)
    for first, second in zip(*sent, strict=True):
        assert first is second
        carried = first.compile().params
        assert not named & {
            i for v in carried.values() for i in (v if isinstance(v, list) else [v])
        }
        assert ("round_pool" in carried) is filtered
        assert ("custom_benchmark_shares" in str(first)) is (
            visibility == "private" and role is not Role.ADMIN
        )


@pytest.mark.parametrize("share", [True, False])
async def test_exact_checks_bind_each_stand_ins_scope(share: bool) -> None:
    """Cached graded and ungraded checks bind the current share or organization."""
    for _ in range(2):
        org = uuid4()
        held = benchmark(organization_id=org)
        viewer = AudiencePrincipal(
            user_id=f"stand-in:{uuid4()}",
            role=Role.CONTRIBUTOR,
            granted_benchmark_id=held.benchmark_id if share else None,
            member_organization_id=None if share else org,
        )
        session: Any = RoundSession(
            gets={(CustomBenchmark, held.benchmark_id): held},
            executes=[[proof(valid=False)]],
            scalar=[None, True],
        )
        session.scalar = AsyncMock(wraps=session.scalar)
        assert await rs._finished_trial_missing(
            session, rs.HeldRounds.capture(header(held)), viewer, None, repeatable=True
        )
        name = "granted_benchmark_id" if share else "member_organization_id"
        assert len(session.scalar.await_args_list) == 2
        for call in session.scalar.await_args_list:
            statement, bindings = call.args
            assert name in statement.compile().params
            assert bindings[name] == (held.benchmark_id if share else org)


@pytest.mark.parametrize("role", list(Role))
def test_the_kept_exact_check_is_each_roles_own(role: Role) -> None:
    """A role reads the SQL built for it alone, so no rule can tell two roles of one
    kind apart unseen."""
    reader = Principal(user_id="reader", role=role)

    def rendered(statement: Any) -> tuple[str, list[Any]]:
        """The SQL with its parameters by place, and what each place holds."""
        compiled = statement.compile(dialect=postgresql.dialect())
        names = re.findall(r"%\((\w+)\)s", str(compiled))
        values = {**compiled.params, "viewer_id": reader.user_id}
        return re.sub(r"%\(\w+\)s", "?", str(compiled)), [values[n] for n in names]

    kind = BoundViewer(is_admin=reader.is_admin)
    kept = viewer_statement(rs._missing_trial, kind, False, False, True)
    assert rendered(kept) == rendered(rs._missing_trial(reader, False, False, True))


@pytest.mark.parametrize("state", ["archived", "deleting", "malformed", "pause"])
async def test_public_candidate_shortcut_requires_live_repeatable_proof(
    state: str,
) -> None:
    """Closed benchmarks and uncertain reads still check ungraded trials separately."""
    held = benchmark(
        visibility="public",
        archived_at=AT if state == "archived" else None,
        deletion_started_at=AT if state == "deleting" else None,
    )
    late = uuid4()
    missing = "malformed" if state == "malformed" else str(late)
    session: Any = RoundSession(
        gets={(CustomBenchmark, held.benchmark_id): held},
        executes=[[proof(omissions={str(uuid4()): [missing]})]],
        scalars=[[late]],
        scalar=[None, True],
    )
    session.scalar = AsyncMock(wraps=session.scalar)
    assert await rs._finished_trial_missing(
        session,
        rs.HeldRounds.capture(header(held)),
        OWNER,
        None,
        repeatable=state != "pause",
    )
    assert session.scalar.await_count == 2
    outcomes = (TrialOutcome.eligible.key, TrialOutcome.ungraded.key)
    for call, expected in zip(session.scalar.await_args_list, outcomes, strict=True):
        assert {
            node.key
            for node in sa.sql.visitors.iterate(call.args[0])
            if isinstance(node, sa.Column)
            and node.table is TrialOutcome.__table__
            and node.key in outcomes
        } == {expected}
        assert ([late] in bound_values(*call.args)) is (
            state in {"archived", "deleting"}
        )


@pytest.mark.parametrize("change", ["pending", "omission", "legacy", "malformed"])
async def test_uncertain_pause_checks_unrestricted_in_its_writing_session(
    change: str,
) -> None:
    """READ COMMITTED cannot carry a candidate list from an earlier statement."""
    held, run, saved, late = benchmark(), uuid4(), uuid4(), uuid4()
    comparison = {
        "pending": proof(run),
        "omission": proof(omissions={str(run): [str(late)]}),
        "legacy": proof(valid=False),
        "malformed": proof(omissions={str(run): ["bad"]}),
    }[change]
    session: Any = RoundSession(
        gets={
            (CustomBenchmark, held.benchmark_id): held,
            (StoredBenchmarkRounds, held.benchmark_id): header(
                held, page_trial_ids=[saved]
            ),
        },
        executes=[[comparison]],
        scalar=[None, True],
    )
    session.scalar = AsyncMock(wraps=session.scalar)
    assert await rs.stored_rounds_behind(session, held.benchmark_id, OWNER)
    assert not session.executes
    assert session.scalar.await_count == 2
    for call in session.scalar.await_args_list:
        args = bound_values(*call.args)
        assert [saved] in args and [late] not in args and [run] not in args


async def test_changed_groups_and_clean_omissions_are_both_candidates(
    seams: SimpleNamespace,
) -> None:
    """The same snapshot selects only dirty groups and omissions outside the page."""
    held, dirty, clean, saved, omitted = benchmark(), uuid4(), uuid4(), uuid4(), uuid4()
    page = header(held, page_trial_ids=[saved])
    session: Any = RoundSession(
        gets={(CustomBenchmark, held.benchmark_id): held},
        executes=[[proof(dirty, omissions={str(clean): [str(omitted)]})]],
        scalars=[[], []],
        scalar=[None, True],
    )
    session.scalars = AsyncMock(wraps=session.scalars)
    assert await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(page), OWNER, None
    ) == (False, False)
    args = bound_values(session.scalars.await_args.args[0])
    assert [dirty] in args and [saved] in args and [omitted] in args
    assert [clean] not in args
    assert session.scalar_values == [True]


@pytest.mark.parametrize("invalid", [None, "bad", [False], [None], ["bad"]])
async def test_invalid_omissions_force_an_exact_get(
    seams: SimpleNamespace, invalid: Any
) -> None:
    """Unreadable proof data cannot certify a clean page or narrow an exact read."""
    held, saved = benchmark(), uuid4()
    page = header(held, page_trial_ids=[saved])
    session = RoundSession(
        gets={(CustomBenchmark, held.benchmark_id): held},
        executes=[[proof(omissions={str(uuid4()): invalid})]],
        scalars=[[]],
        scalar=[None, True],
    )
    assert await rs._stored_rounds_flags(
        session, rs.HeldRounds.capture(page), OWNER, None
    ) == (True, False)
    assert not session.executes


@pytest.mark.parametrize(
    "shape", ["slot", "regrade", "also_slot", "missing_root", "empty"]
)
async def test_private_rounds_check_each_trial_against_its_own_launch(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """A version launched elsewhere can still need access for a counted regrade."""
    original, hidden, other = uuid4(), uuid4(), uuid4()
    trial, second, root, replacement = uuid4(), uuid4(), uuid4(), uuid4()
    tasks = [original, hidden] if shape != "missing_root" else [original, hidden, other]
    held = benchmark()
    ids = [] if shape == "empty" else [trial, second]
    page = rs.HeldRounds.capture(header(held, task_ids=tasks, page_trial_ids=ids))
    monkeypatch.setitem(ENV, "NULLSAFENEQ", operator.ne)
    group, another = str(uuid4()), str(uuid4())
    second_task = hidden if shape == "also_slot" else original
    tables = {
        "run_groups": [
            {"group_id": gid, "custom_benchmark_id": str(held.benchmark_id)}
            for gid in (group, another)
        ],
        "trials": [
            {
                "trial_id": str(trial),
                "task_id": str(original if shape == "slot" else hidden),
            },
            {"trial_id": str(second), "task_id": str(second_task)},
        ],
        "trial_outcomes": [
            {
                "trial_id": str(trial),
                "root_agent_job_id": str(uuid4() if shape == "missing_root" else root),
            },
            {"trial_id": str(second), "root_agent_job_id": str(replacement)},
        ],
        "run_group_jobs": [
            {"group_id": group, "job_id": str(root), "task_id": str(original)}
        ],
        "run_group_attempt_executions": [
            {
                "group_id": another,
                "job_id": str(replacement),
                "task_id": str(second_task),
            }
        ],
    }

    async def select_ids(statement: sa.Select[Any]) -> list[UUID]:
        """Evaluate the joins after translating array membership for SQLGlot."""
        sql = statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
        tree = parse_one(str(sql), read="postgres")
        for comparison in tree.find_all(exp.EQ):
            if isinstance(comparison.expression, exp.Any):
                array = comparison.expression.find(exp.Array)
                assert array is not None
                comparison.replace(comparison.this.isin(*array.expressions))
        return [UUID(row[0]) for row in execute(tree, tables=tables).rows]

    session = AsyncMock()
    session.scalars.side_effect = select_ids
    checked = await page.tasks_for_access(session, held)
    assert set(checked) == (set() if shape in ("slot", "empty") else {hidden})
    assert page.task_ids == tuple(tasks)
