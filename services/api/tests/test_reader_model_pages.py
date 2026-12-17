"""The ordinary readers' stored Model groups page (PERF-MODEL-GROUPS, STA-879 Model)."""

import json
import sqlite3
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyze_full_round import (
    BENCHMARK_ID,
    GROUP_ID_1,
    POOL_R1,
    SETTINGS_ID,
    STD_DIGEST,
    T1,
    T2,
    T3,
    TASK_KEYS,
    _cfg_doc,
    _model_group,
    _sample,
    _scored,
)

from ge_api.db.tables import AnalyzeReaderModelStats, CustomBenchmark
from ge_api.leaderboard_model_schemas import LeaderboardModelPage, LeaderboardModelRow
from ge_api.services import (
    analyze_stats,
    leaderboard_groups,
    leaderboard_model_groups,
    reader_changes,
    reader_group_pages,
)
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
from ge_api.services.leaderboard_evidence_parts import restore_evidence
from ge_api.services.leaderboard_model_groups import ReaderModelPage, _model_rows
from ge_api.services.leaderboard_totals import reader_folded_evidence
from ge_api.services.stored_leaderboard import page_id_for

PUBLICATION = Path(__file__).parents[2] / "zero" / "publication.json"
BUILT = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)
STAMP = (3, 1, BUILT)
BENCHMARK = CustomBenchmark(benchmark_id=BENCHMARK_ID)


def _sql(clause: Any) -> str:
    """*clause* as PostgreSQL runs it, binds inlined."""
    return str(
        clause.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _model_page() -> LeaderboardModelPage:
    """A one-group model page carrying five samples, as the setup build scores it."""
    samples = [
        _sample(T1, 1, sample_round=1, reward=0.0, included=True),
        _sample(T2, 2, sample_round=1, reward=1.0, included=True),
        _sample(T3, 3, sample_round=1, reward=1.0, included=True),
        _sample(T1, 4, sample_round=2, reward=0.5, included=False),
        _sample(T2, 5, sample_round=2, reward=1.0, included=False),
    ]
    rows = _model_rows(
        [_model_group()],
        TASK_KEYS,
        {str(GROUP_ID_1): _scored(samples, rounds=1, covered_tasks=3)},
        {str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())]},
        round_group=None,
    )
    return LeaderboardModelPage(
        items=cast(list[LeaderboardModelRow], rows),
        total=1,
        limit=1,
        offset=0,
        benchmark_id=BENCHMARK_ID,
        revision="rev-1",
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    )


async def test_rebuild_builds_reader_model_pages_after_the_reader_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Model and Standard follow reader debt. A failed Model build fails the pass."""
    calls: list[str] = []

    def step(name: str, outcome: RebuildPass | None = None) -> AsyncMock:
        """A rebuild step that records its turn."""

        async def run(*_args: Any, **_kwargs: Any) -> RebuildPass:
            """Record this step and report its outcome, a clean pass by default."""
            calls.append(name)
            return outcome or RebuildPass()

        return AsyncMock(side_effect=run)

    monkeypatch.setattr(analyze_stats, "rebuild_model_group_settings", step("setups"))
    monkeypatch.setattr(analyze_stats, "_rebuild_marked", step("marked"))
    monkeypatch.setattr(analyze_stats, "_store_benchmark_rounds", step("rounds"))
    monkeypatch.setattr(reader_changes, "store_reader_debt", step("readers"))
    failed = RebuildPass(failed=True)
    pages = step("reader_pages", failed)
    monkeypatch.setattr(analyze_stats, "store_reader_model_pages", pages)

    monkeypatch.setattr(
        reader_group_pages, "store_reader_group_pages", step("standard")
    )
    assert await analyze_stats.rebuild_benchmark(AsyncMock(), uuid4()) == failed
    assert calls == [
        "setups",
        "marked",
        "rounds",
        "readers",
        "reader_pages",
        "standard",
    ]


def test_an_owner_page_keeps_its_id_and_a_readers_page_gets_another() -> None:
    """The owner's page id is the one main derived; the readers' audience moves it, so
    no allow list for one audience opens the other's page."""
    owner = page_id_for(
        UUID("11111111-1111-1111-1111-111111111111"),
        UUID("22222222-2222-2222-2222-222222222222"),
        "",
        [UUID("33333333-3333-3333-3333-333333333333")],
        [UUID("44444444-4444-4444-4444-444444444444")],
        [],
        [UUID("55555555-5555-5555-5555-555555555555")],
    )
    key = (BENCHMARK_ID, SETTINGS_ID, "")
    coverage: tuple[list[UUID], list[UUID], list[UUID], list[UUID]]
    coverage = ([T1], [POOL_R1], [], [T1])

    # Computed from origin/main's `page_id_for` before the audience argument existed.
    assert owner == UUID("94e86c96-ac6a-5967-8f60-6392d4b4c2c0")
    assert page_id_for(*key, *coverage, ORDINARY_AUDIENCE) != page_id_for(
        *key, *coverage
    )


def test_zero_publishes_no_part_of_the_readers_pages() -> None:
    """The readers' pages carry their evidence in the row, so Zero must never list the
    table or a column only it has."""
    tables = json.loads(PUBLICATION.read_text())["tables"]
    columns = {column for table in tables for column in table["columns"]}

    assert AnalyzeReaderModelStats.__tablename__ not in {t["table"] for t in tables}
    assert not columns & {
        "evidence_parts",
        "reader_generation",
        "base_generation",
        "owner_computed_at",
    }


async def test_the_readers_fold_waits_for_a_fresh_answer() -> None:
    """With no fresh answer there is no readers' evidence to score."""
    session = Mock(scalar=AsyncMock(return_value=None))

    assert await reader_folded_evidence(session, BENCHMARK_ID) is None
    [(statement,), _] = session.scalar.call_args
    # The replaced families are read in the statement that checks freshness.
    assert "fresh_manifest" in _sql(statement)


async def test_the_readers_fold_swaps_in_their_rows_for_replaced_families() -> None:
    """A fresh answer folds the owner's rows outside the families it replaces with the
    readers' own rows."""
    session = Mock(scalar=AsyncMock(return_value=["org/replaced"]))

    evidence = await reader_folded_evidence(session, BENCHMARK_ID)

    assert evidence is not None
    sql = _sql(sa.select(evidence))
    assert "leaderboard_task_totals.creator = ''" in sql
    assert "leaderboard_task_totals.task_key NOT IN ('org/replaced')" in sql
    assert f"leaderboard_task_totals.creator = '{ORDINARY_AUDIENCE}'" in sql
    assert "UNION ALL" in sql


def test_the_readers_run_scope_opens_groups_through_the_benchmark_grant() -> None:
    """With no principal, a run counts when its group is shared under the benchmark's
    own read context, as the readers' totals count it, with no account's own runs."""
    benchmark: Any = SimpleNamespace(benchmark_id=BENCHMARK_ID)
    sql = _sql(sa.and_(*leaderboard_groups.visible_run_scope(benchmark, None)))

    assert (
        f"custom_benchmarks.benchmark_id = '{BENCHMARK_ID}' AND NOT "
        "(custom_benchmarks.visibility = 'public'"
    ) in sql
    assert "owner_id =" not in sql


async def test_the_readers_tasks_include_the_benchmarks_scoped_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no principal, a member task the benchmark's grant opens stays listed."""
    statements: list[Any] = []

    async def fetch(_session: Any, statement: Any) -> list[Any]:
        """Record the task read and return no rows."""
        statements.append(statement)
        return []

    monkeypatch.setattr(leaderboard_groups, "fetch_rows", fetch)
    benchmark: Any = SimpleNamespace(benchmark_id=BENCHMARK_ID)

    tasks = await leaderboard_groups.visible_benchmark_group_tasks(
        Mock(), benchmark, None
    )

    assert tasks == []
    assert (
        "custom_benchmark_tasks.task_id = tasks.task_id AND "
        f"custom_benchmarks.benchmark_id = '{BENCHMARK_ID}'"
    ) in _sql(statements[0])


async def test_a_readers_page_keeps_its_evidence_in_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readers' page writes no board parts Zero would sync; its row holds them, and
    they restore the page's evidence."""
    store_evidence = AsyncMock()
    monkeypatch.setattr(analyze_stats, "store_evidence", store_evidence)
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    row = AnalyzeReaderModelStats(settings_id=SETTINGS_ID, benchmark_id=BENCHMARK_ID)
    trials = [UUID(int=n) for n in range(1, 6)]
    coverage = (trials, [POOL_R1], [POOL_R1], [T1, T2, T3])

    await analyze_stats._keep_page(
        Mock(),
        row,
        _model_page(),
        (BENCHMARK_ID, SETTINGS_ID, ""),
        *coverage,
        audience=ORDINARY_AUDIENCE,
    )

    store_evidence.assert_not_awaited()
    assert row.page_id != page_id_for(BENCHMARK_ID, SETTINGS_ID, "", *coverage)
    assert row.page is not None and row.evidence_parts is not None
    assert await restore_evidence(
        Mock(), row.board_id, row.page, row.page_id, parts=row.evidence_parts
    )
    assert len(row.page["items"][0]["evidence"]) == 5


class _Session:
    """A session answering the reader page step's reads in turn, keeping its rows."""

    def __init__(self, firsts: list[Any], rows: dict[type, Any]) -> None:
        """Answer each `execute` with the next of *firsts* and `get` from *rows*."""
        self.firsts = firsts
        self.rows = rows
        self.added: list[Any] = []
        self.scalar = AsyncMock(return_value=SETTINGS_ID)

    async def execute(self, _statement: Any) -> Any:
        """The next read's first row."""
        return Mock(first=Mock(return_value=self.firsts.pop(0)))

    async def get(self, table: type, _key: Any) -> Any:
        """The stored row of *table*, if any."""
        return self.rows.get(table)

    def add(self, row: Any) -> None:
        """Keep a new row."""
        self.added.append(row)

    def begin(self) -> Any:
        """A transaction that commits on exit."""
        return nullcontext()


class _Factory:
    """A sessionmaker handing out its sessions in turn, with no engine of its own."""

    kw: dict[str, Any] = {}

    def __init__(self, *opened: _Session) -> None:
        """Hand out *opened* in order."""
        self.opened = list(opened)

    def __call__(self) -> Any:
        """Open the next session."""

        @asynccontextmanager
        async def open_one() -> Any:
            """Yield the next session."""
            yield self.opened.pop(0)

        return open_one()


def _factory(*opened: _Session) -> async_sessionmaker[AsyncSession]:
    """A `_Factory` typed as the sessionmaker the store step takes."""
    return cast(async_sessionmaker[AsyncSession], _Factory(*opened))


def _built(monkeypatch: pytest.MonkeyPatch, built: Any) -> tuple[AsyncMock, AsyncMock]:
    """Answer the readers' build with *built*; record the kept page, lock the setup."""
    build = AsyncMock(return_value=built)
    keep = AsyncMock()
    monkeypatch.setattr(leaderboard_model_groups, "build_reader_model_page", build)
    monkeypatch.setattr(analyze_stats, "_keep_page", keep)
    monkeypatch.setattr(analyze_stats, "_trial_tasks", AsyncMock(return_value=set()))
    monkeypatch.setattr(analyze_stats, "lock_setup", AsyncMock())
    return build, keep


async def test_a_page_built_on_the_current_answer_is_not_built_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept page whose stamp is the current one is left as it is."""
    build, keep = _built(monkeypatch, ReaderModelPage(_model_page(), [T1]))
    read = _Session([STAMP, STAMP], {CustomBenchmark: BENCHMARK})

    passed = await analyze_stats.store_reader_model_pages(_factory(read), BENCHMARK_ID)

    assert passed == RebuildPass()
    build.assert_not_awaited()
    keep.assert_not_awaited()


async def test_a_new_answer_keeps_the_readers_page_with_its_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed answer builds the readers' page under their audience and stamps it."""
    page = _model_page()
    _build, keep = _built(monkeypatch, ReaderModelPage(page, [T1]))
    read = _Session([STAMP, (2, 1, BUILT)], {CustomBenchmark: BENCHMARK})
    write = _Session([STAMP], {})

    passed = await analyze_stats.store_reader_model_pages(
        _factory(read, write), BENCHMARK_ID
    )

    assert passed == RebuildPass()
    [row] = write.added
    assert (row.settings_id, row.benchmark_id) == (SETTINGS_ID, BENCHMARK_ID)
    assert (row.reader_generation, row.base_generation, row.owner_computed_at) == STAMP
    [kept] = keep.await_args_list
    assert kept.args[1:4] == (row, page, (BENCHMARK_ID, SETTINGS_ID, ""))
    assert kept.args[-1] == [T1]
    assert kept.kwargs == {"audience": ORDINARY_AUDIENCE}


async def test_an_answer_that_is_not_fresh_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fresh answer, no stamp: nothing is built or written until one is."""
    build, _keep = _built(monkeypatch, None)
    read = _Session([None, None], {CustomBenchmark: BENCHMARK})

    passed = await analyze_stats.store_reader_model_pages(_factory(read), BENCHMARK_ID)

    assert passed == RebuildPass()
    build.assert_not_awaited()


async def test_readers_with_no_page_keep_a_stamped_empty_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readers who see no group keep a stamped row with no page, so a start pass does
    not ask for it again."""
    _build, keep = _built(monkeypatch, ReaderModelPage(None, []))
    # The readers' previous page, with its coverage and flags.
    kept = AnalyzeReaderModelStats(
        settings_id=SETTINGS_ID,
        benchmark_id=BENCHMARK_ID,
        page={"items": []},
        task_ids=[T1],
        page_trial_ids=[T2],
        named_run_group_ids=[POOL_R1],
        page_orders={"rank": [0]},
        scores_updating=True,
        scores_stale=True,
    )
    read = _Session([STAMP, (2, 1, BUILT)], {CustomBenchmark: BENCHMARK})
    write = _Session([STAMP], {AnalyzeReaderModelStats: kept})

    await analyze_stats.store_reader_model_pages(_factory(read, write), BENCHMARK_ID)

    keep.assert_not_awaited()
    assert kept.page is None and kept.page_id is None
    # Nothing of the previous page's coverage, order or flags is left to grant.
    assert (kept.task_ids, kept.page_trial_ids, kept.named_run_group_ids) == (
        [],
        [],
        [],
    )
    assert kept.page_orders is None
    assert (kept.scores_updating, kept.scores_stale) == (False, False)
    assert (kept.reader_generation, kept.base_generation) == STAMP[:2]


async def test_a_stamp_that_moved_under_the_lock_discards_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer fresh stamp committed during the build: discard and retry the pass."""
    _build, keep = _built(monkeypatch, ReaderModelPage(_model_page(), [T1]))
    read = _Session([STAMP, None], {CustomBenchmark: BENCHMARK})
    write = _Session([(4, 1, BUILT)], {})

    passed = await analyze_stats.store_reader_model_pages(
        _factory(read, write), BENCHMARK_ID
    )

    assert passed == RebuildPass(again=True)
    assert write.added == []
    keep.assert_not_awaited()


async def test_an_unfresh_stamp_under_the_lock_discards_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gone benchmark or unfresh answer under the lock discards without retrying."""
    _build, keep = _built(monkeypatch, ReaderModelPage(_model_page(), [T1]))
    read = _Session([STAMP, None], {CustomBenchmark: BENCHMARK})
    write = _Session([None], {})

    passed = await analyze_stats.store_reader_model_pages(
        _factory(read, write), BENCHMARK_ID
    )

    assert passed == RebuildPass()
    assert write.added == []
    keep.assert_not_awaited()


def _unbuilt_sqlite() -> sqlite3.Connection:
    """In-memory SQLite mirror of the three tables' constraints for unit testing."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE analyze_model_stats (
            settings_id TEXT PRIMARY KEY NOT NULL,
            benchmark_id TEXT NOT NULL,
            computed_at TEXT NOT NULL,
            page TEXT
        );
        CREATE TABLE leaderboard_totals_audiences (
            benchmark_id TEXT NOT NULL,
            audience TEXT NOT NULL,
            generation INTEGER NOT NULL,
            base_generation INTEGER NOT NULL,
            PRIMARY KEY (benchmark_id, audience)
        );
        CREATE TABLE analyze_reader_model_stats (
            settings_id TEXT PRIMARY KEY NOT NULL,
            benchmark_id TEXT NOT NULL,
            page TEXT,
            reader_generation INTEGER,
            base_generation INTEGER,
            owner_computed_at TEXT
        );
        """
    )
    return conn


def _run_unbuilt_sqlite(conn: sqlite3.Connection) -> list[str]:
    """Run `unbuilt_reader_pages` compiled for SQLite against *conn*."""
    compiled = analyze_stats.unbuilt_reader_pages().compile(dialect=sqlite.dialect())
    params = tuple(compiled.params[name] for name in compiled.positiontup or ())
    return [row[0] for row in conn.execute(str(compiled), params).fetchall()]


def test_unbuilt_reader_pages_selects_missing_and_stale_stamps() -> None:
    """Start-pass recovery selects missing, stale and NULL reader stamps, never current
    pages or blanks, placeholders or benchmarks without an ordinary manifest."""
    conn = _unbuilt_sqlite()
    assert _run_unbuilt_sqlite(conn) == []

    t1, t2 = "2026-12-17T06:00:00+00:00", "2026-12-17T07:00:00+00:00"
    cases: list[tuple[str, str, str, str | None, str, tuple[Any, ...] | None]] = [
        ("no_reader_row", "s1", "b1", '{"items":[]}', t1, None),
        ("stale_gen", "s2", "b2", '{"items":[]}', t1, (3, 2, t1, '{"items":[]}')),
        ("stale_base", "s3", "b3", '{"items":[]}', t1, (4, 1, t1, '{"items":[]}')),
        ("stale_owner", "s4", "b4", '{"items":[]}', t2, (4, 2, t1, '{"items":[]}')),
        ("swapped_gens", "s5", "b5", '{"items":[]}', t1, (2, 4, t1, '{"items":[]}')),
        ("null_reader_gen", "s6", "b6", '{"items":[]}', t1, (None, 2, t1, "{}")),
        ("null_base_gen", "s7", "b7", '{"items":[]}', t1, (4, None, t1, "{}")),
        ("null_owner_ts", "s8", "b8", '{"items":[]}', t1, (4, 2, None, "{}")),
        ("current_page", "s9", "b9", '{"items":[]}', t1, (4, 2, t1, '{"items":[]}')),
        ("current_blank", "s10", "b10", '{"items":[]}', t1, (4, 2, t1, None)),
        ("placeholder_owner", "s11", "b11", None, t1, None),
        ("no_manifest", "s12", "b12", '{"items":[]}', t1, None),
        ("owner_aud_match", "s13", "b13", '{"items":[]}', t1, (3, 2, t1, "{}")),
    ]
    by_bid = {bid: name for name, _, bid, *_ in cases}
    for name, sid, bid, owner_page, owner_ts, reader in cases:
        conn.execute(
            "INSERT INTO analyze_model_stats VALUES (?, ?, ?, ?)",
            (sid, bid, owner_ts, owner_page),
        )
        if name == "no_manifest":
            conn.execute(
                "INSERT INTO leaderboard_totals_audiences VALUES (?, ?, ?, ?)",
                (bid, "", 4, 2),
            )
        else:
            conn.execute(
                "INSERT INTO leaderboard_totals_audiences VALUES (?, ?, ?, ?)",
                (bid, ORDINARY_AUDIENCE, 4, 2),
            )
        if name == "owner_aud_match":
            conn.execute(
                "INSERT INTO leaderboard_totals_audiences VALUES (?, ?, ?, ?)",
                (bid, "", 3, 2),
            )
        if reader is not None:
            rg, bg, oc, rpage = reader
            conn.execute(
                "INSERT INTO analyze_reader_model_stats VALUES (?, ?, ?, ?, ?, ?)",
                (sid, bid, rpage, rg, bg, oc),
            )
    # Second unbuilt setup row for b1 checks DISTINCT.
    conn.execute(
        "INSERT INTO analyze_model_stats VALUES (?, ?, ?, ?)",
        ("s1b", "b1", t1, '{"items":[]}'),
    )

    selected = _run_unbuilt_sqlite(conn)
    assert len(selected) == len(set(selected))
    assert sorted(by_bid[bid] for bid in selected) == [
        "no_reader_row",
        "null_base_gen",
        "null_owner_ts",
        "null_reader_gen",
        "owner_aud_match",
        "stale_base",
        "stale_gen",
        "stale_owner",
        "swapped_gens",
    ]


def test_unbuilt_reader_pages_pg_sql_correlates_inner_exists() -> None:
    """PostgreSQL SQL correlates the inner NOT EXISTS to both outer tables and checks
    all three stamp columns."""
    sql = _sql(analyze_stats.unbuilt_reader_pages())
    assert "NOT (EXISTS (" in sql
    inner = sql.split("NOT (EXISTS (", 1)[1]
    from_clause = inner.split("WHERE", 1)[0]
    assert "FROM analyze_reader_model_stats" in from_clause
    assert "analyze_model_stats" not in from_clause
    assert "leaderboard_totals_audiences" not in from_clause
    assert (
        "analyze_reader_model_stats.settings_id = analyze_model_stats.settings_id"
        in inner
    )
    assert (
        "analyze_reader_model_stats.reader_generation = "
        "leaderboard_totals_audiences.generation"
    ) in inner
    assert (
        "analyze_reader_model_stats.base_generation = "
        "leaderboard_totals_audiences.base_generation"
    ) in inner
    assert (
        "analyze_reader_model_stats.owner_computed_at = analyze_model_stats.computed_at"
    ) in inner


async def test_a_failed_readers_build_fails_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that raises fails the pass, so its process retries it."""
    build, _keep = _built(monkeypatch, None)
    build.side_effect = RuntimeError("boom")
    read = _Session([STAMP, None], {CustomBenchmark: BENCHMARK})

    passed = await analyze_stats.store_reader_model_pages(_factory(read), BENCHMARK_ID)

    assert passed == RebuildPass(failed=True)
