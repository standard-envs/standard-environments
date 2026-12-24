"""A pass gives each unmarked saved group the exclusion counts of the runs outside it,
with the runs they count, and scores nothing."""

import copy
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    CustomBenchmark,
    LeaderboardGroup,
    Task,
)
from ge_api.schemas import LeaderboardComparisonGroup, LeaderboardGroupTaskChoice
from ge_api.services import analyze_stats, leaderboard_totals, reader_changes
from ge_api.services import reader_group_pages as reader_pages
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.group_owners import GroupOwner
from ge_api.services.leaderboard_evidence_parts import split_evidence
from ge_api.services.leaderboard_groups import outside_exclusions, stored_definition
from ge_api.services.stored_leaderboard import page_id_for

OWNER_ID, GROUP_ID, BOARD_ID = UUID(int=1), UUID(int=2), UUID(int=3)
TASK, TRIAL = UUID(int=11), UUID(int=12)
RUN_A, RUN_B, RUN_C = UUID(int=21), UUID(int=22), UUID(int=23)
INSIDE, OUTSIDE = ("acme", "one"), ("acme", "other")
FAMILY, VERSION = "Task family not selected", "Task version outside range"
RUN, EMPTY = "Run group not selected", "Runs without eligible graded attempts"


def _definition(runs: list[UUID] | None = None) -> dict[str, Any]:
    """A saved group comparing the one inside task, over every run or *runs*."""
    group = LeaderboardComparisonGroup(
        group_id=GROUP_ID,
        name="Standard",
        task_ids=[TASK],
        run_group_ids=runs,
        harness_versions={"codex": ["1.0.0"]},
    )
    task = LeaderboardGroupTaskChoice(
        task_id=TASK, org="acme", task_name="one", versions=[1]
    )
    return stored_definition(group, [task])


def _stored(table: Any, owner_column: str, exclusions: dict[str, int], named: list):
    """A stored page row as a build leaves it, and its evidence parts by name."""
    page_id = page_id_for(OWNER_ID, GROUP_ID, "p1", [TRIAL], [RUN_A], named, [TASK])
    page = {
        "items": [
            {
                "configuration_id": "c1",
                "completed_rounds": 1,
                "next_round_covered_tasks": 0,
                "evidence": [{"trial_id": str(TRIAL), "score": 0.6}],
            }
        ],
        "incomplete": [],
        "exclusions": exclusions,
        "task_keys": [str(TASK)],
    }
    parts = {part.part: part for part in split_evidence(page, page_id)}
    row = table(
        **{owner_column: OWNER_ID},
        group_id=GROUP_ID,
        board_id=BOARD_ID,
        partition_id="p1",
        page=page,
        page_id=page_id,
        page_trial_ids=[TRIAL],
        trial_ids=[TRIAL],
        run_group_ids=[RUN_A],
        named_run_group_ids=named,
        task_ids=[TASK],
    )
    return row, parts


class Database:
    """One stored page, its parts and marks, and what each statement read; *counts* are
    the (run, org, family, attempts) rows the owner's totals hold now."""

    def __init__(self, row: Any, parts: dict[str, Any], counts: list[tuple]) -> None:
        """Hold the stored row and the counts; nothing is marked."""
        self.rows, self.parts, self.counts = [row], parts, counts
        self.marks: dict[UUID, tuple[str, str]] = {}
        self.statements: list[str] = []
        self.keyed: list[tuple[UUID, list[UUID]]] = []
        self.on_write = lambda: None
        self.flush = AsyncMock()

    @asynccontextmanager
    async def __call__(self):
        """Open a session on this database."""
        yield self

    @asynccontextmanager
    async def begin(self):
        """Open a write, before which *on_write* may change what the pass read."""
        self.on_write()
        yield

    async def execute(self, statement: Any) -> Any:
        """The counts, the evidence parts, the stored pages or the boards."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.statements.append(sql)
        rows: list[Any] = []
        if "leaderboard_task_totals" in sql:
            rows = self.counts
        elif "analyze_board_parts.digest" in sql:
            rows = [(p.part, p.digest, p.content) for p in self.parts.values()]
        elif "exclusions" in sql:
            rows = [
                SimpleNamespace(
                    group_id=row.group_id,
                    board_id=row.board_id,
                    page_id=row.page_id,
                    exclusions=copy.deepcopy(row.page["exclusions"]),
                    named_run_group_ids=row.named_run_group_ids,
                    run_group_ids=row.run_group_ids,
                )
                for row in self.rows
            ]
        elif "analyze_group_stats" in sql or "analyze_dataset_stats" in sql:
            rows = [
                SimpleNamespace(group_id=r.group_id, board_id=r.board_id)
                for r in self.rows
            ]
        elif "FROM tasks" in sql:
            rows = [(Task(task_id=TASK, org="acme", name="one", version=1),)]
        return SimpleNamespace(
            all=lambda: rows, tuples=lambda: rows, __iter__=lambda: iter(rows)
        )

    async def scalars(self, _statement: Any) -> list[Any]:
        """The stored rows a write reads again."""
        return list(self.rows)

    async def get(self, _table: Any, _key: UUID) -> Any:
        """The benchmark, or the dataset's publication."""
        return CustomBenchmark(benchmark_id=OWNER_ID, owner_id="owner")


@pytest.fixture
def owner(monkeypatch):
    """Make a database whose passes run only the group step, recording any rebuild."""

    def make(
        table: Any = AnalyzeGroupStats,
        exclusions: dict[str, int] | None = None,
        named: list[UUID] | None = None,
        counts: list[tuple] | None = None,
        runs: list[UUID] | None = None,
    ) -> tuple[Database, AsyncMock]:
        """Store one page with *exclusions* over *named* runs, and hold *counts*."""
        column = "benchmark_id" if table is AnalyzeGroupStats else "dataset_id"
        row, parts = _stored(
            table, column, exclusions or {}, [RUN_A] if named is None else named
        )
        database = Database(row, parts, counts or [])

        async def marks(_session: Any, boards: Any, owed: bool = False) -> dict:
            """The marks these boards hold now."""
            return {b: m for b, m in database.marks.items() if b in set(boards)}

        async def keys(_session: Any, stored: Any) -> None:
            """Record the page and run list a key write covers."""
            database.keyed.append((stored.page_id, list(stored.named_run_group_ids)))

        async def evidence(_session: Any, _board: UUID, found: Any) -> None:
            """Replace the stored parts."""
            database.parts = {part.part: part for part in found}

        step = AsyncMock(return_value=RebuildPass())
        for name, value in {
            "reading": lambda sessions: sessions,
            "marks_of": marks,
            "_store_keys": keys,
            "store_evidence": evidence,
            "_lock_group": AsyncMock(),
            "_lock_dataset_group": AsyncMock(),
            "_rebuild_step": step,
            "benchmark_leaderboard": AsyncMock(side_effect=AssertionError("scored")),
            "score_saved_group": AsyncMock(side_effect=AssertionError("scored")),
            "benchmark_member_families": AsyncMock(return_value=frozenset({INSIDE})),
            "visible_run_scope": lambda *_: (sa.true(),),
        }.items():
            monkeypatch.setattr(analyze_stats, name, value)
        for name in (
            "rebuild_model_group_settings",
            "_store_benchmark_rounds",
            "store_reader_model_pages",
            "_rebuild_creator_totals",
            "_rebuild_rounds_header",
        ):
            monkeypatch.setattr(
                analyze_stats, name, AsyncMock(return_value=RebuildPass())
            )
        for module, name in (
            (reader_changes, "store_reader_debt"),
            (reader_pages, "store_reader_group_pages"),
        ):
            monkeypatch.setattr(module, name, AsyncMock(return_value=RebuildPass()))
        monkeypatch.setattr(
            analyze_stats.DatabasePrincipalRepository,
            "read_principal",
            AsyncMock(return_value=SimpleNamespace(user_id="owner")),
        )
        monkeypatch.setattr(
            GroupOwner, "definitions", AsyncMock(return_value=[_definition(runs)])
        )
        saved = LeaderboardGroup(group_id=GROUP_ID, dataset_id=OWNER_ID, kind="public")
        saved.definition = _definition()
        monkeypatch.setattr(
            analyze_stats, "_dataset_groups", AsyncMock(return_value=[saved])
        )

        async def stored(_session: Any, owners: Any) -> set:
            """Every owner's totals are stored."""
            return set(owners)

        monkeypatch.setattr(leaderboard_totals, "stored_owners", stored)
        return database, step

    return make


def _built(step: AsyncMock) -> list[Any]:
    """The steps a pass rebuilt, the judge's own left out."""
    return [c.args[2] for c in step.await_args_list if c.args[2] != "judge"]


async def test_an_unmarked_group_gets_its_new_count_without_being_scored(owner):
    """A deleted run outside the group leaves both its counts and its run list, in one
    write that keys the page again; the rows stay and no group is built."""
    database, step = owner(
        exclusions={FAMILY: 20, VERSION: 1, EMPTY: 0},
        named=[RUN_A, RUN_B],
        counts=[(RUN_A, *INSIDE, 1), (RUN_A, *OUTSIDE, 19)],
    )
    [row] = database.rows
    before, old_id = copy.deepcopy(row.page["items"]), row.page_id
    evidence = [part.content for part in database.parts.values()]

    assert await analyze_stats.rebuild_benchmark(database, OWNER_ID) == RebuildPass()

    assert row.page["exclusions"] == {FAMILY: 19, VERSION: 1, EMPTY: 0}
    assert row.named_run_group_ids == [RUN_A]
    assert row.page_id != old_id and database.keyed == [(row.page_id, [RUN_A])]
    names = {item["evidence_part"] for item in row.page["items"]}
    assert names == set(database.parts)
    assert [part.content for part in database.parts.values()] == evidence
    dropped = ("evidence_part",)
    assert [
        {k: v for k, v in item.items() if k not in dropped}
        for item in row.page["items"]
    ] == [{k: v for k, v in item.items() if k not in dropped} for item in before]
    assert _built(step) == []


async def test_a_run_with_no_graded_attempt_is_counted_and_named(owner):
    """A run added outside the group with nothing graded moves the empty-run count, and
    the page names it, so a reader who may not see that run is refused the page."""
    database, _ = owner(
        exclusions={FAMILY: 2, EMPTY: 0},
        counts=[(RUN_A, *OUTSIDE, 2), (RUN_C, None, None, None)],
    )

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    [row] = database.rows
    assert row.page["exclusions"] == {FAMILY: 2, EMPTY: 1}
    assert row.named_run_group_ids == [RUN_A, RUN_C]
    assert database.keyed == [(row.page_id, [RUN_A, RUN_C])]


async def test_a_group_over_selected_runs_keeps_its_run_list(owner):
    """Another run's attempts count as not selected and are not named, so the page
    keeps its id, its evidence and its keys."""
    database, _ = owner(
        exclusions={RUN: 5, EMPTY: 0},
        counts=[(RUN_A, *INSIDE, 1), (RUN_B, *INSIDE, 2), (RUN_B, *OUTSIDE, 2)],
        runs=[RUN_A],
    )
    [row] = database.rows
    old_id = row.page_id

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    assert row.page["exclusions"] == {RUN: 4, EMPTY: 0}
    assert (row.page_id, row.named_run_group_ids) == (old_id, [RUN_A])
    assert database.keyed == []


async def test_equal_counts_write_nothing(owner):
    """A pass that finds the stored counts and runs opens no write."""
    database, _ = owner(exclusions={FAMILY: 2, EMPTY: 0}, counts=[(RUN_A, *OUTSIDE, 2)])
    database.on_write = lambda: pytest.fail("opened a write")

    assert await analyze_stats.rebuild_benchmark(database, OWNER_ID) == RebuildPass()


async def test_an_owner_whose_groups_are_all_marked_reads_no_counts(owner):
    """A marked group is rebuilt as before, and the pass sends no count and no read of
    a stored page."""
    database, step = owner(exclusions={FAMILY: 9, EMPTY: 0})
    database.marks = {BOARD_ID: ("digest", "data")}

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    assert _built(step) == [GROUP_ID]
    assert not [
        sql
        for sql in database.statements
        if "leaderboard_task_totals" in sql or "exclusions" in sql
    ]


def _marked(database: Database) -> None:
    """A score marks the page between the count and its write."""
    database.marks = {BOARD_ID: ("digest", "data")}


def _deleted(database: Database) -> None:
    """The group is deleted between the count and its write."""
    database.rows = []


def _rebuilt(database: Database) -> None:
    """Another process stores a newer page between the count and its write."""
    database.rows[0].page = {**database.rows[0].page, "exclusions": {FAMILY: 3}}


@pytest.mark.parametrize("change", [_marked, _deleted, _rebuilt])
async def test_a_page_changed_since_the_count_is_left_alone(owner, change):
    """A mark, a delete or a newer page that lands before the write wins."""
    database, _ = owner(
        exclusions={FAMILY: 20, EMPTY: 0},
        named=[RUN_A, RUN_B],
        counts=[(RUN_A, *OUTSIDE, 19)],
    )
    [row] = database.rows
    kept = (row.page_id, list(row.named_run_group_ids))

    def meanwhile() -> None:
        """Make the change, then keep what it left."""
        change(database)
        database.left = copy.deepcopy(row.page)

    database.on_write = meanwhile

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    assert row.page == database.left
    assert (row.page_id, row.named_run_group_ids) == kept
    assert database.keyed == []


async def test_a_run_hidden_after_the_count_is_still_named(owner):
    """A run hidden between the count and the write stays in the list with its count,
    so the keys written with them refuse whoever lost it."""
    database, _ = owner(
        exclusions={FAMILY: 1, EMPTY: 0},
        counts=[(RUN_A, *OUTSIDE, 1), (RUN_B, *OUTSIDE, 4)],
    )
    database.on_write = lambda: setattr(database, "counts", database.counts[:1])

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    [row] = database.rows
    assert row.page["exclusions"][FAMILY] == 5
    assert database.keyed == [(row.page_id, [RUN_A, RUN_B])]


async def test_the_page_id_covers_the_runs_a_rebuild_would_name(owner):
    """A run the page counts that its owner no longer sees stays named but out of the
    id, as a build leaves it, so the next rebuild keeps the id."""
    database, _ = owner(exclusions={FAMILY: 1, EMPTY: 0}, counts=[(RUN_C, *OUTSIDE, 2)])

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    [row] = database.rows
    assert row.named_run_group_ids == [RUN_A, RUN_C]
    assert row.page_id == page_id_for(
        OWNER_ID, GROUP_ID, "p1", [TRIAL], [RUN_A], [RUN_C], [TASK]
    )


async def test_a_group_that_cannot_be_written_leaves_the_others_their_counts(
    owner, monkeypatch
):
    """One group's failed write fails the pass, and the group after it is written."""
    database, _ = owner(exclusions={FAMILY: 20})
    [first] = database.rows
    second, _ = _stored(AnalyzeGroupStats, "benchmark_id", {FAMILY: 20}, [RUN_A])
    second.group_id, second.board_id = UUID(int=4), UUID(int=5)
    database.rows.append(second)
    written = []

    async def store(_session: Any, _table: Any, _owner: Any, seen: Any, _now: Any):
        """Refuse the first group's page and keep the other's."""
        if first.board_id in seen:
            raise RuntimeError("refused")
        written.extend(seen)
        return RebuildPass()

    monkeypatch.setattr(analyze_stats, "_store_outside", store)
    groups = {row.group_id: row for row in database.rows}
    now = analyze_stats.Outside({FAMILY: 19}, [RUN_A])
    recount = analyze_stats.Recount(
        AnalyzeGroupStats,
        AsyncMock(return_value=dict.fromkeys(groups, now)),
        AsyncMock(),
    )

    done = await analyze_stats._recount_groups(
        database,
        ("benchmark", OWNER_ID),
        recount,
        groups,
        [row.board_id for row in database.rows],
    )

    assert done.failed and written == [second.board_id]


async def test_a_page_with_a_lost_evidence_part_is_marked_for_a_rebuild(
    owner, monkeypatch
):
    """New counts are not written over a page whose evidence cannot follow its new id;
    its group is marked and the pass runs again."""
    database, _ = owner(
        exclusions={FAMILY: 20, EMPTY: 0},
        named=[RUN_A, RUN_B],
        counts=[(RUN_A, *OUTSIDE, 19)],
    )
    database.parts = {}
    marked = AsyncMock()
    monkeypatch.setattr(analyze_stats, "mark_boards", marked)

    done = await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    assert done.again and marked.await_args.args[1] == [BOARD_ID]
    assert database.rows[0].page["exclusions"][FAMILY] == 20
    assert database.keyed == []


async def test_a_dataset_group_gets_its_count_and_no_run_count(owner):
    """A dataset's pool has no runs, so only the family count moves, with the page's id
    and run list as they were."""
    database, step = owner(
        AnalyzeDatasetStats,
        exclusions={FAMILY: 20, VERSION: 1},
        counts=[("", *INSIDE, 4), ("", *OUTSIDE, 19)],
    )
    [row] = database.rows
    old_id = row.page_id

    assert await analyze_stats.rebuild_dataset(database, OWNER_ID) == RebuildPass()

    assert row.page["exclusions"] == {FAMILY: 19, VERSION: 1}
    assert (row.page_id, row.named_run_group_ids) == (old_id, [RUN_A])
    assert _built(step) == [] and database.keyed == []


def test_a_run_boundary_is_counted_before_the_family_boundary():
    """An unselected run's attempts count once, as not selected, whatever they ran; its
    lack of any attempt counts nowhere, as `group_page` counts both."""
    attempts = [
        ("a", INSIDE, 1),
        ("a", OUTSIDE, 2),
        ("b", INSIDE, 3),
        ("b", OUTSIDE, 4),
        ("c", None, 0),
        ("d", None, 0),
    ]
    assert outside_exclusions(attempts, {INSIDE}, {"a", "d"}) == {
        FAMILY: 2,
        RUN: 7,
        EMPTY: 1,
    }
    assert outside_exclusions(attempts, {INSIDE}, None) == {FAMILY: 6, EMPTY: 2}


def test_attempts_are_counted_by_the_family_that_ran():
    """A returned fork's attempt fills its parent's slot, and a group's boundary reads
    the task it ran, so the count reads each attempt's own family, not `task_key`."""
    totals = sa.select(leaderboard_totals.LeaderboardTaskTotals).subquery("folded")
    sql = str(leaderboard_totals.attempt_counts(totals))
    outer = sql.split("FROM", 1)[0] + sql.rsplit("GROUP BY", 1)[1]
    assert "attempt.org" in outer and "attempt.name" in outer
    assert "unnest(folded.task_orgs, folded.family_names)" in sql
    assert "task_key" not in outer
