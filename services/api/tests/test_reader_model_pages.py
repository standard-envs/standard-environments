"""The ordinary readers' stored Model groups page (PERF-MODEL-GROUPS, STA-879 Model)."""

import json
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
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

from ge_api.db.tables import (
    AnalyzeModelStats,
    AnalyzeReaderModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelPage, LeaderboardModelRow
from ge_api.services import (
    analyze_rebuild,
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
from ge_api.services.leaderboard_model_refresh import SetupBuildSnapshot
from ge_api.services.leaderboard_totals import reader_folded_evidence
from ge_api.services.stored_leaderboard import page_id_for
from ge_core.ports.identity import Principal, Role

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
    from ge_api.services.leaderboard_workflows import live_workflows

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
        workflows=live_workflows([], rows),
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


def test_reader_models_publish_the_owner_stamp_but_keep_evidence_private() -> None:
    """The reader's Model page adds the benchmark and owner stamp to the display."""
    tables = json.loads(PUBLICATION.read_text())["tables"]
    published = {t["table"]: set(t["columns"]) for t in tables}
    name = AnalyzeReaderModelStats.__tablename__
    assert published[name] == published[AnalyzeModelStats.__tablename__] | {
        "benchmark_id",
        "owner_computed_at",
    }
    assert set(AnalyzeReaderModelStats.__table__.columns.keys()) - published[name] == {
        "base_generation",
        "evidence_parts",
        "named_run_group_ids",
        "page_trial_ids",
        "reader_generation",
        "run_group_ids",
        "task_ids",
        "trial_ids",
    }
    for table, columns in published.items():
        assert not columns & {"evidence_parts", "reader_generation", "base_generation"}
        assert ("owner_computed_at" in columns) == (table == name)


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


async def test_a_readers_page_mirrors_its_versioned_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror the versioned board parts with the same evidence REST restores."""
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

    mirrored = store_evidence.await_args
    assert mirrored is not None and mirrored.args[1] == row.board_id
    assert row.evidence_parts == {
        part.part: {"digest": part.digest, "content": part.content}
        for part in mirrored.args[2]
    }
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

    def __init__(self, *opened: Any) -> None:
        """Hand out *opened* in order."""
        self.opened = list(opened)

    def __call__(self) -> Any:
        """Open the next session."""

        @asynccontextmanager
        async def open_one() -> Any:
            """Yield the next session."""
            yield self.opened.pop(0)

        return open_one()


def _factory(*opened: Any) -> async_sessionmaker[AsyncSession]:
    """A `_Factory` typed as the sessionmaker the store step takes."""
    return cast(async_sessionmaker[AsyncSession], _Factory(*opened))


def _built(monkeypatch: pytest.MonkeyPatch, built: Any) -> tuple[AsyncMock, AsyncMock]:
    """Answer the readers' build with *built*; stub locks and page storage."""
    build = AsyncMock(return_value=built)
    keep = AsyncMock()
    monkeypatch.setattr(leaderboard_model_groups, "build_reader_model_page", build)
    monkeypatch.setattr(analyze_stats, "_keep_page", keep)
    monkeypatch.setattr(analyze_stats, "_trial_tasks", AsyncMock(return_value=set()))
    monkeypatch.setattr(analyze_stats, "_share_benchmark", AsyncMock(return_value=True))
    monkeypatch.setattr(analyze_stats, "lock_owners", AsyncMock())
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
    assert page.workflows and page.workflows.counts["single"] == 1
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


async def test_store_reader_model_pages_locks_benchmark_owner_then_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write phase takes key-share benchmark, owner lock, then setup lock in order."""
    page = _model_page()
    _build, _keep = _built(monkeypatch, ReaderModelPage(page, [T1]))
    order: list[tuple[str, Any]] = []

    async def share(session: Any, benchmark_id: UUID) -> bool:
        """Record benchmark key-share before owner and setup locks."""
        order.append(("share", benchmark_id))
        return True

    async def owners(session: Any, ids: Any) -> None:
        """Record owner advisory lock before setup lock."""
        order.append(("owners", list(ids)))

    async def setup(session: Any, settings_id: UUID) -> None:
        """Record setup advisory lock last."""
        order.append(("setup", settings_id))

    monkeypatch.setattr(analyze_stats, "_share_benchmark", share)
    monkeypatch.setattr(analyze_stats, "lock_owners", owners)
    monkeypatch.setattr(analyze_stats, "lock_setup", setup)
    read = _Session([STAMP, (2, 1, BUILT)], {CustomBenchmark: BENCHMARK})
    write = _Session([STAMP], {})

    passed = await analyze_stats.store_reader_model_pages(
        _factory(read, write), BENCHMARK_ID
    )

    assert passed == RebuildPass()
    assert order == [
        ("share", BENCHMARK_ID),
        ("owners", [BENCHMARK_ID]),
        ("setup", SETTINGS_ID),
    ]


async def test_store_reader_model_pages_exits_without_locking_when_benchmark_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deleted benchmark returns cleanly before taking owner or setup locks."""
    _build, keep = _built(monkeypatch, ReaderModelPage(_model_page(), [T1]))
    owners = AsyncMock()
    setup = AsyncMock()
    monkeypatch.setattr(
        analyze_stats, "_share_benchmark", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(analyze_stats, "lock_owners", owners)
    monkeypatch.setattr(analyze_stats, "lock_setup", setup)
    read = _Session([STAMP, None], {CustomBenchmark: BENCHMARK})
    write = _Session([], {})

    passed = await analyze_stats.store_reader_model_pages(
        _factory(read, write), BENCHMARK_ID
    )

    assert passed == RebuildPass()
    owners.assert_not_awaited()
    setup.assert_not_awaited()
    assert write.added == []
    keep.assert_not_awaited()


@pytest.mark.parametrize(
    (
        "ask_opt_in",
        "kind",
        "verified",
        "page_present",
        "kept_present",
        "moves_stamp",
        "scalar_hit",
        "expect_ask",
    ),
    [
        (True, "benchmark", True, True, True, True, True, True),
        (True, "benchmark", True, True, True, False, True, False),
        (True, "benchmark", True, True, True, True, False, False),
        (True, "benchmark", False, True, True, True, True, False),
        (True, "benchmark", True, False, True, True, True, True),
        (True, "benchmark", True, False, False, True, True, False),
        (False, "benchmark", True, True, True, True, True, False),
        (True, "dataset", True, True, True, True, True, False),
    ],
    ids=[
        "external-moved-asks",
        "external-unchanged-skips",
        "external-no-reader-or-manifest-skips",
        "external-stale-snapshot-skips",
        "external-delete-existing-asks",
        "external-delete-missing-skips",
        "rebuild-default-never-self-asks",
        "dataset-never-asks",
    ],
)
async def test_build_model_setup_external_reader_rebuild_ask(
    monkeypatch: pytest.MonkeyPatch,
    ask_opt_in: bool,
    kind: str,
    verified: bool,
    page_present: bool,
    kept_present: bool,
    moves_stamp: bool,
    scalar_hit: bool,
    expect_ask: bool,
) -> None:
    """External setup stores ask under lock_setup only when a benchmark stamp moved."""
    owner_id = BENCHMARK_ID
    settings = LeaderboardModelSettings(
        id=SETTINGS_ID,
        custom_benchmark_id=owner_id if kind == "benchmark" else None,
        dataset_id=None if kind == "benchmark" else owner_id,
        kind="benchmark" if kind == "benchmark" else "public",
        definition={"follows_members": True},
    )
    kept = (
        AnalyzeModelStats(
            settings_id=SETTINGS_ID,
            benchmark_id=owner_id,
            computed_at=BUILT,
            page={"items": []},
        )
        if kept_present
        else None
    )
    later = datetime(2026, 12, 17, 7, 0, tzinfo=UTC)
    events: list[str] = []
    seen_sql: list[str] = []

    async def lock_verify(_w: Any, _sid: UUID, _snap: Any) -> bool:
        """Record lock_setup verification before any ask check."""
        events.append("lock_setup")
        return verified

    async def store_board(_w: Any, row: Any, *_args: Any) -> None:
        """Advance row.computed_at when the test exercises a moved stamp."""
        if moves_stamp:
            row.computed_at = later

    asks = Mock(side_effect=lambda *_a, **_kw: events.append("ask"))
    monkeypatch.setattr(analyze_stats, "lock_and_verify_setup", lock_verify)
    monkeypatch.setattr(analyze_stats, "_keep_page", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_store_board", store_board)
    monkeypatch.setattr(analyze_stats, "request_rebuilds", asks)
    monkeypatch.setattr(
        analyze_stats,
        "_document",
        AsyncMock(return_value=([], [], {}, None)),
    )
    monkeypatch.setattr(analyze_stats, "_trial_tasks", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        analyze_stats, "normalize_public_task_ids", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(analyze_stats, "is_live_public", Mock(return_value=False))
    monkeypatch.setattr(analyze_stats, "private_group_scope", Mock())
    monkeypatch.setattr(analyze_stats, "community_scope", Mock())
    monkeypatch.setattr(analyze_stats, "counted_trials", Mock())

    class _ReadWriteSession:
        """Mock session tracking deletes and scalar predicate SQL."""

        def __init__(self) -> None:
            """Store optional owner benchmark and setup row."""
            self.deleted: list[Any] = []

        async def get(self, model: Any, _key: Any, **_kw: Any) -> Any:
            """Return the seeded benchmark or AnalyzeModelStats row."""
            if model is CustomBenchmark:
                return BENCHMARK
            return kept

        async def delete(self, row: Any) -> None:
            """Record a deleted setup row."""
            self.deleted.append(row)

        async def scalar(self, statement: Any) -> bool:
            """Capture predicate SQL and return *scalar_hit*."""
            seen_sql.append(_sql(statement))
            return scalar_hit

    session = cast(AsyncSession, _ReadWriteSession())
    snapshot = SetupBuildSnapshot(kind, "digest", BUILT, BUILT, "md5")
    viewer = (
        Principal(user_id="owner", role=Role.CONTRIBUTOR)
        if kind == "benchmark"
        else None
    )
    store = await analyze_stats.build_model_setup(
        session,
        settings,
        cast(Any, viewer),
        _model_page() if page_present else None,
        [],
        windows={},
        snapshot=snapshot,
        ask_reader_rebuild=ask_opt_in,
    )

    result = await store(session)

    assert result is verified
    if expect_ask:
        assert events == ["lock_setup", "ask"]
        asks.assert_called_once_with(
            session, [("benchmark", owner_id)], cause="model_setup"
        )
        assert len(seen_sql) == 1
        assert "analyze_reader_model_stats" in seen_sql[0]
        if page_present:
            assert "leaderboard_totals_audiences" in seen_sql[0]
        else:
            assert "leaderboard_totals_audiences" not in seen_sql[0]
    else:
        asks.assert_not_called()


def test_unbuilt_reader_pages_pg_sql_correlates_inner_exists() -> None:
    """PostgreSQL SQL correlates the inner NOT EXISTS to both outer tables and checks
    every manifest and stamp predicate."""
    sql = _sql(analyze_stats.unbuilt_reader_pages())
    assert "SELECT DISTINCT analyze_model_stats.benchmark_id" in sql
    assert "analyze_model_stats.page IS NOT NULL" in sql
    assert (
        "leaderboard_totals_audiences.benchmark_id = analyze_model_stats.benchmark_id"
        in sql
    )
    assert f"leaderboard_totals_audiences.audience = '{ORDINARY_AUDIENCE}'" in sql
    assert "NOT (EXISTS (" in sql
    inner = sql.split("NOT (EXISTS (", 1)[1]
    from_clause = inner.split("WHERE", 1)[0]
    assert "analyze_reader_model_stats.page IS NULL" in inner
    assert "workflow_enriched" in inner
    assert "IS NOT DISTINCT FROM 'true'::jsonb" in inner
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


async def test_ask_owed_rebuilds_starts_benchmarks_from_unbuilt_reader_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start-pass recovery starts each benchmark returned by unbuilt_reader_pages
    once, deduplicated against marked owners and owed reader debt."""
    other_benchmark = uuid4()
    seen_sql: list[str] = []

    class RecoverySession:
        """Mock session returning owed debt and unbuilt reader benchmark IDs."""

        def __init__(self, unbuilt: list[UUID], owed: list[UUID]) -> None:
            """Store the lists returned for each `scalars` query."""
            self._unbuilt = unbuilt
            self._owed = owed

        async def scalars(self, statement: Any) -> list[UUID]:
            """Record the SQL and answer debt vs unbuilt reader queries."""
            sql = _sql(statement)
            seen_sql.append(sql)
            if "analyze_reader_model_stats" in sql:
                return list(self._unbuilt)
            if "analyze_reader_group_stats" in sql:
                return []
            return list(self._owed)

    started: list[tuple[str, UUID, bool]] = []

    async def fake_start(
        _starter: Any, kind: str, owner_id: UUID, run_finished: bool
    ) -> bool:
        """Capture every recovery workflow start."""
        started.append((kind, owner_id, run_finished))
        return True

    monkeypatch.setattr(
        analyze_stats,
        "marked_owners",
        AsyncMock(return_value={("benchmark", BENCHMARK_ID)}),
    )
    monkeypatch.setattr(
        "ge_api.services.public_benchmarks.behind_listings",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(analyze_rebuild, "_starter", object())
    monkeypatch.setattr(analyze_rebuild, "_start", fake_start)

    session = RecoverySession(
        unbuilt=[BENCHMARK_ID, other_benchmark], owed=[BENCHMARK_ID]
    )
    count = await analyze_rebuild.ask_owed_rebuilds(_factory(session))

    assert count == 2
    assert set(started) == {
        ("benchmark", BENCHMARK_ID, False),
        ("benchmark", other_benchmark, False),
    }
    assert any(
        "analyze_reader_model_stats.owner_computed_at = analyze_model_stats.computed_at"
        in sql
        for sql in seen_sql
    )

    started.clear()
    monkeypatch.setattr(analyze_stats, "marked_owners", AsyncMock(return_value=set()))
    empty = RecoverySession(unbuilt=[], owed=[])
    assert await analyze_rebuild.ask_owed_rebuilds(_factory(empty)) == 0
    assert started == []


async def test_a_failed_readers_build_fails_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that raises fails the pass, so its process retries it."""
    build, _keep = _built(monkeypatch, None)
    build.side_effect = RuntimeError("boom")
    read = _Session([STAMP, None], {CustomBenchmark: BENCHMARK})

    passed = await analyze_stats.store_reader_model_pages(_factory(read), BENCHMARK_ID)

    assert passed == RebuildPass(failed=True)
