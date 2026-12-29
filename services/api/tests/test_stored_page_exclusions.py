"""A pass gives each unmarked saved group the exclusion counts of the runs outside it,
with the runs they count, and scores nothing."""

import copy
import json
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
    RunGroup,
    Task,
)
from ge_api.schemas import LeaderboardComparisonGroup, LeaderboardGroupTaskChoice
from ge_api.services import (
    analyze_stats,
    leaderboard_totals,
    reader_changes,
    stored_leaderboard,
)
from ge_api.services import reader_group_pages as reader_pages
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.group_owners import GroupOwner
from ge_api.services.leaderboard_evidence_parts import split_evidence
from ge_api.services.leaderboard_groups import outside_exclusions, stored_definition
from ge_api.services.stored_leaderboard import page_id_for
from ge_core.ports.identity import Principal, Role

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


def _page(exclusions: dict[str, int]) -> dict[str, Any]:
    """A scored page of one row, its evidence inline."""
    return {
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


def _stored(table: Any, owner_column: str, exclusions: dict[str, int], named: list):
    """A stored page row as a build leaves it, and its evidence parts by name."""
    page_id = page_id_for(OWNER_ID, GROUP_ID, "p1", [TRIAL], [RUN_A], named, [TASK])
    page = _page(exclusions)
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


def _seen_by(_benchmark: Any, account: Any) -> tuple[Any, ...]:
    """A run scope that names the account it is for."""
    return (RunGroup.submitted_by == account.user_id,)


class Database:
    """One stored page, its parts and marks, and what each statement read; *counts* are
    the (run, org, family, attempts) rows the owner sees now, *unseen* the others."""

    def __init__(self, row: Any, parts: dict[str, Any], counts: list[tuple]) -> None:
        """Hold the stored row and the counts; nothing is marked."""
        self.rows, self.parts, self.counts = [row], parts, counts
        self.marks: dict[UUID, tuple[str, str]] = {}
        self.statements: list[str] = []
        self.keyed: list[tuple[UUID, list[UUID]]] = []
        self.unseen: list[tuple] = []
        self.locked = False
        self.on_write = lambda: None
        self.flush = AsyncMock()

    @asynccontextmanager
    async def __call__(self):
        """Open a session on this database."""
        yield self

    @asynccontextmanager
    async def begin(self):
        """Open a write, before which *on_write* may change what the pass read."""
        self.locked = False
        self.on_write()
        yield

    async def execute(self, statement: Any) -> Any:
        """The counts, the evidence parts, the stored pages or the boards."""
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.statements.append(sql)
        rows: list[Any] = []
        if "leaderboard_task_totals" in sql or "group_evidence" in sql:
            scoped = "owner" in compiled.params.values()
            source = self.counts if scoped else [*self.counts, *self.unseen]
            rows = [
                (*item, None) if "regraded_task_ids" in sql and len(item) == 4 else item
                for item in source
            ]
        elif "analyze_board_parts.digest" in sql:
            rows = [(p.part, p.digest, p.content) for p in self.parts.values()]
        elif "exclusions" in sql:
            rows = [
                SimpleNamespace(
                    group_id=row.group_id,
                    board_id=row.board_id,
                    page_id=row.page_id,
                    exclusions=copy.deepcopy(row.page["exclusions"]),
                    task_keys=list(row.page.get("task_keys") or ()),
                    named_run_group_ids=row.named_run_group_ids,
                    run_group_ids=row.run_group_ids,
                    task_ids=row.task_ids,
                    trial_ids=row.trial_ids,
                    page_trial_ids=row.page_trial_ids,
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
        """The stored rows a write reads again, under the group's lock."""
        assert self.locked, "read the rows to write before locking their group"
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

        async def lock(_session: Any, *locked: UUID) -> None:
            """Hold the lock until the write ends: a benchmark's group, or a dataset."""
            group = [GROUP_ID] if table is AnalyzeGroupStats else []
            database.locked = [*locked] == [OWNER_ID, *group]

        async def evidence(_session: Any, _board: UUID, found: Any) -> None:
            """Replace the stored parts."""
            database.parts = {part.part: part for part in found}

        step = AsyncMock(return_value=RebuildPass())
        for name, value in {
            "reading": lambda sessions: sessions,
            "marks_of": marks,
            "_store_keys": keys,
            "store_evidence": evidence,
            "_lock_group": lock,
            "_lock_dataset_group": lock,
            "_sync_dataset_groups": AsyncMock(return_value=True),
            "_rebuild_step": step,
            "benchmark_leaderboard": AsyncMock(side_effect=AssertionError("scored")),
            "score_saved_group": AsyncMock(side_effect=AssertionError("scored")),
            "benchmark_member_families": AsyncMock(return_value=frozenset({INSIDE})),
            "visible_run_scope": _seen_by,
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
            AsyncMock(return_value=Principal(user_id="owner", role=Role.CONTRIBUTOR)),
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


async def _may_read(monkeypatch, row: Any, sees: list[UUID]) -> bool:
    """The access check's answer on *row* for a reader who sees the runs *sees*, and
    each of its attempts and tasks."""
    monkeypatch.setattr(stored_leaderboard, "authorize_trial_set", AsyncMock())
    for name in ("viewer_sees_no_extra_run", "viewer_sees_every_task"):
        monkeypatch.setattr(stored_leaderboard, name, AsyncMock(return_value=True))
    monkeypatch.setattr(
        stored_leaderboard, "visible_run_scope", lambda *_: (sa.true(),)
    )
    return await stored_leaderboard.viewer_may_read_stored_page(
        SimpleNamespace(scalars=AsyncMock(return_value=sees)),
        Principal(user_id="reader", role=Role.CONTRIBUTOR),
        CustomBenchmark(benchmark_id=OWNER_ID, owner_id="owner"),
        stored_leaderboard.coverage_of(row),
        include_history=True,
    )


def _scored(row: Any, parts: dict[str, Any]) -> tuple[str, list[str]]:
    """The page's scores and the samples in its *parts*, as bytes: all but its outside
    counts and its evidence names, which carry the page id."""
    page = copy.deepcopy(row.page)
    page["exclusions"] = {
        k: n for k, n in page["exclusions"].items() if k not in (RUN, FAMILY, EMPTY)
    }
    for item in [*page["items"], *page["incomplete"]]:
        del item["evidence_part"]
    return json.dumps(page), [json.dumps(part.content) for part in parts.values()]


async def test_a_selected_runs_page_names_the_private_run_it_counts(owner, monkeypatch):
    """A private run beside a group over selected runs moves the owner's count to 4, so
    a reader who may not see that run is refused the page and counts their own 2."""
    database, _ = owner(
        exclusions={RUN: 2, EMPTY: 0},
        named=[RUN_A, RUN_B],
        counts=[
            (RUN_A, *INSIDE, 1),
            (RUN_B, *OUTSIDE, 2),
            (RUN_C, *OUTSIDE, 2),
        ],
        runs=[RUN_A],
    )
    [row] = database.rows
    before = _scored(row, database.parts)

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    assert row.page["exclusions"] == {RUN: 4, EMPTY: 0}
    assert not await _may_read(monkeypatch, row, [RUN_A, RUN_B])
    assert await _may_read(monkeypatch, row, [RUN_A, RUN_B, RUN_C])
    assert row.page_id == page_id_for(
        OWNER_ID, GROUP_ID, "p1", [TRIAL], [RUN_A], [RUN_A, RUN_B, RUN_C], [TASK]
    )
    assert database.keyed == [(row.page_id, [RUN_A, RUN_B, RUN_C])]
    assert _scored(row, database.parts) == before


async def test_a_page_stored_with_the_narrow_list_is_named_again(owner, monkeypatch):
    """A page stored before every run was named keeps its counts and gets the full list
    at its owner's next pass."""
    database, _ = owner(
        exclusions={RUN: 2, EMPTY: 0},
        counts=[(RUN_A, *INSIDE, 1), (RUN_B, *OUTSIDE, 2)],
        runs=[RUN_A],
    )
    [row] = database.rows
    assert await _may_read(monkeypatch, row, [RUN_A])

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    assert row.page["exclusions"] == {RUN: 2, EMPTY: 0}
    assert not await _may_read(monkeypatch, row, [RUN_A])


async def _full_build(monkeypatch, visible: list[UUID], count: int) -> tuple[Any, dict]:
    """The row and evidence a full rebuild stores for a group over run A, scored with
    *count* attempts outside it, for an owner who sees the runs *visible*."""
    group = LeaderboardComparisonGroup(
        group_id=GROUP_ID,
        name="Standard",
        task_ids=[TASK],
        run_group_ids=[RUN_A],
        harness_versions={"codex": ["1.0.0"]},
    )
    page = SimpleNamespace(
        partition_id="p1",
        partitions=[SimpleNamespace(run_group_ids=[RUN_A])],
        unresolved_group_ids=[],
        revision=None,
        items=[],
        incomplete=[],
        task_keys=[str(TASK)],
        admitted_runs=None,
        scores_updating=False,
        scores_stale=False,
        model_dump_json=lambda **_: json.dumps(_page({RUN: count, EMPTY: 0})),
    )
    kept, _ = _stored(AnalyzeGroupStats, "benchmark_id", {}, [RUN_A])
    stored: dict[str, Any] = {}

    async def scalars(statement: Any) -> list[UUID]:
        """The runs *visible*, of those the statement asks for, or the trials' tasks; a
        statement without the owner's scope reads a run they may not see too."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if "FROM trials" in str(compiled):
            return [TASK]
        asked = [set(v) for v in compiled.params.values() if isinstance(v, list)]
        scoped = "owner" in compiled.params.values()
        runs = visible if scoped else [*visible, UUID(int=29)]
        return [run for run in runs if all(run in ids for ids in asked)]

    async def evidence(_session: Any, _board: UUID, found: Any) -> None:
        """Keep the parts the build stores."""
        stored["parts"] = {part.part: part for part in found}

    async def board(_session: Any, row: Any, trials: Any, runs: Any, *_: Any) -> None:
        """Keep the row the build stores, with the trials and runs it counts."""
        row.trial_ids, row.run_group_ids = trials, runs
        stored["row"] = row

    benchmark = CustomBenchmark(benchmark_id=OWNER_ID, owner_id="owner")
    defined = SimpleNamespace(
        one=lambda: [getattr(benchmark, c) for c in analyze_stats._DEFINITION]
    )
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[[], defined]), scalars=scalars, flush=AsyncMock()
    )
    for name, value in {
        "benchmark_owner": lambda _: SimpleNamespace(
            definitions=AsyncMock(return_value=[])
        ),
        "saved_groups": lambda _: [group],
        "is_live_public": lambda _: False,
        "visible_run_scope": _seen_by,
        "group_entry": lambda *_: {},
        "_group_pages": AsyncMock(return_value=[page]),
        "_compared_task_ids": AsyncMock(return_value=[TASK]),
        "read_saved_groups": AsyncMock(),
        "_document": AsyncMock(return_value=([TRIAL], [RUN_A], {"group": {}}, None)),
        "_share_benchmark": AsyncMock(return_value=True),
        "_stored_partitions": AsyncMock(return_value={"p1": kept}),
        "built_boards": AsyncMock(return_value=set()),
        "scores_state": AsyncMock(return_value=(False, False)),
        "marks_of": AsyncMock(return_value={}),
        "store_evidence": evidence,
        "_store_board": board,
    }.items():
        monkeypatch.setattr(analyze_stats, name, value)
    monkeypatch.setattr(leaderboard_totals, "folded_evidence", AsyncMock())
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    computed = await analyze_stats._refresh_group(session, benchmark, owner, group)
    await computed.store(session)
    return stored["row"], stored["parts"]


async def test_a_full_build_over_selected_runs_names_the_runs_it_counts(monkeypatch):
    """A full rebuild names the private run beside the group too, which closes the page
    to who may not see it and moves none of its scores."""
    alone, first = await _full_build(monkeypatch, [RUN_A, RUN_B], 2)
    beside, second = await _full_build(monkeypatch, [RUN_A, RUN_B, RUN_C], 4)

    assert beside.page["exclusions"][RUN] == 4
    assert beside.named_run_group_ids == [RUN_A, RUN_B, RUN_C]
    assert not await _may_read(monkeypatch, beside, [RUN_A, RUN_B])
    assert await _may_read(monkeypatch, beside, [RUN_A, RUN_B, RUN_C])
    assert (beside.run_group_ids, beside.trial_ids) == (
        alone.run_group_ids,
        alone.trial_ids,
    )
    assert _scored(beside, second) == _scored(alone, first)


async def test_a_run_its_owner_may_not_see_is_neither_counted_nor_named(owner):
    """A reader's private run stays out of the owner's page, which would name it and so
    refuse the owner their own page."""
    database, _ = owner(
        exclusions={FAMILY: 1, EMPTY: 0},
        counts=[(RUN_A, *INSIDE, 1), (RUN_B, *OUTSIDE, 2)],
    )
    database.unseen = [(RUN_C, *OUTSIDE, 5)]

    await analyze_stats.rebuild_benchmark(database, OWNER_ID)

    [row] = database.rows
    assert row.page["exclusions"] == {FAMILY: 2, EMPTY: 0}
    assert row.named_run_group_ids == [RUN_A, RUN_B]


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


@pytest.mark.parametrize("table", [AnalyzeGroupStats, AnalyzeDatasetStats])
async def test_an_owner_with_no_stored_totals_is_counted_live(
    owner, monkeypatch, table
):
    """An owner whose last eligible attempt is deleted has no totals row, as one not
    stored yet has none, so its pages take their counts and runs from live evidence."""
    benchmark = table is AnalyzeGroupStats
    database, step = owner(
        table,
        exclusions={FAMILY: 1, VERSION: 1} | ({EMPTY: 0} if benchmark else {}),
        counts=[(RUN_A, None, None, None), (RUN_C, None, None, None)]
        if benchmark
        else [],
    )
    monkeypatch.setattr(
        leaderboard_totals, "stored_owners", AsyncMock(return_value=set())
    )
    rebuild = analyze_stats.rebuild_benchmark
    if not benchmark:
        rebuild = analyze_stats.rebuild_dataset

    assert await rebuild(database, OWNER_ID) == RebuildPass()

    [row] = database.rows
    assert row.page["exclusions"] == {VERSION: 1} | ({EMPTY: 2} if benchmark else {})
    assert row.named_run_group_ids == ([RUN_A, RUN_C] if benchmark else [RUN_A])
    assert _built(step) == []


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
    counts = leaderboard_totals.attempt_counts(totals)
    sql = str(counts)
    keys = ["folded.round_pool", "attempt.org", "attempt.name"]
    assert [str(column) for column in counts.selected_columns] == [*keys, "count(*)"]
    assert sql.rsplit("GROUP BY ", 1)[1].split(", ") == keys
    assert "unnest(folded.task_orgs, folded.family_names)" in sql


async def test_live_attempts_are_counted_by_the_family_that_ran(monkeypatch):
    """The live count reads the same pools and executed families as the stored one."""
    monkeypatch.setattr(
        leaderboard_totals, "stored_owners", AsyncMock(return_value=set())
    )
    counts = await leaderboard_totals.owner_attempts(
        AsyncMock(), ("dataset", OWNER_ID, "")
    )
    keys = ["round_pool", "task_org", "family_name"]
    expected = [f"group_evidence.{key}" for key in keys]
    assert counts.selected_columns.keys() == ["round_pool", "org", "name", "attempts"]
    assert str(counts).rsplit("GROUP BY ", 1)[1].split(", ") == expected
