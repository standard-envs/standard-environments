"""The stored Model page for a benchmark's ordinary readers, served only to a reader who
is one (STA-880, Model; ADR-0056 decision 11)."""

import logging
import warnings
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.compiler import COLLECT_CARTESIAN_PRODUCTS, WARN_LINTING
from test_analyze_full_round import (
    BENCHMARK_ID,
    POOL_R1,
    SETTINGS_ID,
    T1,
    T2,
    T3,
)
from test_reader_model_pages import _model_page

from ge_api.db.tables import AnalyzeReaderModelStats
from ge_api.services import analyze_stats, leaderboard_model_groups, ordinary_reader
from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
from ge_core.ports.identity import Principal, Role

BUILT = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)
#: The owner's build `BUILT`'s page follows, always the earlier of the two.
OWNER_BUILT = datetime(2026, 12, 17, 5, 59, tzinfo=UTC)
READER = Principal(user_id="reader-1", role=Role.CONTRIBUTOR)
#: What the admission read returns: granted, organization member, published and live.
COVERED = (True, False, False)
LIVE = (True, False, True)


@pytest.fixture
async def stored(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The readers' row as `_keep_page` writes it, read back with its parts."""
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    row = AnalyzeReaderModelStats(settings_id=SETTINGS_ID, benchmark_id=BENCHMARK_ID)
    trials = [UUID(int=n) for n in range(1, 6)]
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    await analyze_stats._keep_page(
        Mock(),
        row,
        _model_page(),
        (BENCHMARK_ID, SETTINGS_ID, ""),
        trials,
        [POOL_R1],
        [POOL_R1],
        [T1, T2, T3],
        audience=ORDINARY_AUDIENCE,
    )
    return SimpleNamespace(
        page=row.page,
        page_id=row.page_id,
        board_id=row.board_id,
        computed_at=BUILT,
        evidence_parts=row.evidence_parts,
        owner_computed_at=OWNER_BUILT,
    )


class _Reads:
    """A session answering the readers' page statements in turn: the admission read,
    the extra-evidence check, then the page."""

    def __init__(
        self, admission: Any, *, no_extra: bool = True, row: Any = None
    ) -> None:
        """Answer the admission read with *admission*, the check with *no_extra*."""
        self.answers = [admission, row]
        self.scalar = AsyncMock(return_value=no_extra)
        self.execute = AsyncMock(side_effect=self._execute)

    async def _execute(self, _statement: Any) -> Any:
        """The next read's only row."""
        return Mock(one_or_none=Mock(return_value=self.answers.pop(0)))


async def _read(session: Any, flags: tuple[bool, bool] = (False, False), **cut: Any):
    """`reader_stored_page` for a signed-in reader of the benchmark's one setup."""
    return await ordinary_reader.reader_stored_page(
        session,
        cut.pop("principal", READER),
        BENCHMARK_ID,
        SETTINGS_ID,
        flags,
        sort=(),
        **{"offset": 0, "limit": 50, **cut},
    )


def _context(owner_id: str = "owner", principal: Any = READER, dataset: bool = False):
    """A context for a read by *principal* of a benchmark owned by *owner_id*."""
    benchmark = (
        None
        if dataset
        else SimpleNamespace(benchmark_id=BENCHMARK_ID, owner_id=owner_id)
    )
    return SimpleNamespace(
        row=SimpleNamespace(
            id=SETTINGS_ID, custom_benchmark_id=None if dataset else BENCHMARK_ID
        ),
        owner=SimpleNamespace(
            owner_id=BENCHMARK_ID, principal=principal, benchmark=benchmark
        ),
    )


async def _dispatch(
    monkeypatch: pytest.MonkeyPatch,
    context: Any,
    reader: AsyncMock,
    built: bool = True,
):
    """`_stored_model_page` with the readers' read replaced by *reader*; returns the
    answer and the owner-path gate, which answers no. Without *built*, no owner page."""
    gate = AsyncMock(return_value=False)
    monkeypatch.setattr(leaderboard_model_groups, "reader_stored_page", reader)
    monkeypatch.setattr(leaderboard_model_groups, "reads_stored_setup", gate)
    monkeypatch.setattr(
        leaderboard_model_groups, "scores_state", AsyncMock(return_value=(False, False))
    )
    row = SimpleNamespace(board_id=None, page={}, page_id=None) if built else None
    session = SimpleNamespace(
        execute=AsyncMock(return_value=Mock(first=Mock(return_value=row)))
    )
    answer = await leaderboard_model_groups._stored_model_page(
        cast(AsyncSession, session), context, [str(T1)], limit=50, offset=0, sort=()
    )
    return answer, gate


async def test_a_covered_reader_is_served_the_stored_page_with_no_trial_check(
    stored: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """A reader the ordinary audience covers gets its page from the readers' row, and
    today's trial-set gate never runs, so `answer=readers` is the only line."""
    monkeypatch.setattr(
        leaderboard_model_groups, "scores_state", AsyncMock(return_value=(False, False))
    )
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(leaderboard_model_groups, "reads_stored_setup", gate)
    caplog.set_level(logging.INFO)

    page = await leaderboard_model_groups._stored_model_page(
        cast(AsyncSession, _Reads(COVERED, row=stored)),
        _context(),
        [str(T1)],
        limit=50,
        offset=0,
        sort=(),
    )

    assert page is not None and not page.building
    assert len(page.items[0].evidence) == 5
    gate.assert_not_awaited()
    assert caplog.messages == [
        f"leaderboard_store_read kind=benchmark owner={BENCHMARK_ID} answer=readers"
    ]


@pytest.mark.parametrize(
    ("built", "principal", "answer"),
    [(False, READER, "unstored"), (True, None, "viewer")],
)
async def test_a_setup_the_owners_page_cannot_answer_logs_why(
    monkeypatch: pytest.MonkeyPatch, caplog, built: bool, principal: Any, answer: str
) -> None:
    """No built page, or a read that names no reader, is logged before the caller
    reads elsewhere; the gate is never asked."""
    caplog.set_level(logging.INFO)

    page, gate = await _dispatch(
        monkeypatch,
        _context(principal=principal, dataset=True),
        AsyncMock(),
        built=built,
    )

    assert page is None
    gate.assert_not_awaited()
    assert caplog.messages == [
        f"leaderboard_store_read kind=dataset owner={BENCHMARK_ID} answer={answer}"
    ]


@pytest.mark.parametrize(
    ("principal", "admission", "no_extra", "reason", "statements"),
    [
        (
            SimpleNamespace(user_id="acct-9f3a", is_admin=True),
            COVERED,
            True,
            "operator",
            0,
        ),
        (READER, None, True, "no_grant", 1),
        (READER, (False, False, False), True, "no_grant", 1),
        (READER, (True, True, False), True, "organization", 1),
        (READER, (True, True, True), False, "organization", 1),
        (READER, COVERED, False, "extra", 1),
    ],
)
async def test_a_reader_the_audience_does_not_cover_reads_as_before(
    principal: Any,
    admission: Any,
    no_extra: bool,
    reason: str,
    statements: int,
    caplog,
) -> None:
    """Each way a reader differs from the ordinary audience ends the read at its own
    check, logs only its reason, and leaves the caller its own path."""
    session = _Reads(admission, no_extra=no_extra)
    caplog.set_level(logging.INFO)

    assert await _read(session, principal=principal) is None

    assert session.execute.await_count == statements
    # Only a covered reader reaches the extra-evidence check.
    assert session.scalar.await_count == (1 if reason == "extra" else 0)
    assert [r.getMessage() for r in caplog.records] == [
        f"leaderboard_reader_miss reason={reason}"
    ]
    assert str(BENCHMARK_ID) not in caplog.text and principal.user_id not in caplog.text


async def test_a_reader_on_a_live_published_benchmark_is_not_checked_for_extra(
    stored: SimpleNamespace, caplog
) -> None:
    """A published, live benchmark scores every account on the shared scope, so none of
    a reader's own rows is counted and the extra check never runs."""
    session = _Reads(LIVE, no_extra=False, row=stored)
    caplog.set_level(logging.INFO)

    page = await _read(session)

    assert page is not None and len(page.items[0].evidence) == 5
    session.scalar.assert_not_awaited()
    assert "leaderboard_reader_miss" not in caplog.text


async def test_a_page_replaced_after_the_checks_returns_none_not_building(
    caplog,
) -> None:
    """A rebuild that moves the stamp after the checks leaves no row to serve; this
    table wakes no reader, so the answer is None, never Building."""
    caplog.set_level(logging.INFO)
    assert await _read(_Reads(COVERED, row=None)) is None
    assert [r.getMessage() for r in caplog.records] == [
        "leaderboard_reader_miss reason=stored"
    ]


async def test_a_damaged_or_old_page_returns_none(stored: SimpleNamespace) -> None:
    """Evidence parts that do not restore, or a page the schema no longer reads, leave
    the read to go on as before."""
    no_parts = SimpleNamespace(**{**vars(stored), "evidence_parts": None})
    assert await _read(_Reads(COVERED, row=no_parts)) is None
    old = SimpleNamespace(**{**vars(stored), "page": {**stored.page, "total": "x"}})
    assert await _read(_Reads(COVERED, row=old)) is None


async def test_the_page_is_cut_for_this_read_and_carries_its_flags(
    stored: SimpleNamespace,
) -> None:
    """The stored page is windowed by the read's offset and limit and takes the flags
    read before it, the row's build time and the owner's build it follows."""
    page = await _read(_Reads(COVERED, row=stored), (True, True), limit=7)
    assert page is not None
    assert (page.limit, page.offset, page.total) == (7, 0, 1)
    assert (page.scores_updating, page.scores_stale) == (True, True)
    assert page.computed_at == BUILT
    assert page.board_computed_at == OWNER_BUILT
    later = await _read(_Reads(COVERED, row=stored), offset=1)
    assert later is not None and later.items == [] and later.total == 1
    assert later.workflows is not None and later.workflows.counts["single"] == 1


@pytest.mark.parametrize("ordinary", [True, False], ids=["reader", "owner"])
@pytest.mark.parametrize(
    ("query", "fallback"),
    [
        (None, False),
        ({"step": "verify"}, False),
        ({"min_score": 0}, False),
        ({"competitor_kind": "team"}, True),
        ({"seat_filters": [{"seat": ["dev"]}]}, True),
        ({"step": "verify", "max_score": 0, "include_unscored": True}, True),
    ],
)
async def test_legacy_model_page_omits_unsaved_workflows(
    stored: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    ordinary: bool,
    query: dict[str, Any] | None,
    fallback: bool,
) -> None:
    """Leave reads requiring workflow metadata to the live scorer until rebuilt."""
    from ge_api.db.tables import AnalyzeModelStats
    from ge_api.leaderboard_model_schemas import LeaderboardModelPage
    from ge_api.services import stored_leaderboard
    from ge_api.services.leaderboard_facets import FacetFilter

    filters = FacetFilter.model_validate(query) if query else None
    stored.page.pop("workflow_enriched")
    stored.page.pop("workflows")
    stored.page["items"][0].pop("competitor_kind")
    if ordinary:
        page = await _read(_Reads(COVERED, row=stored), offset=1, filters=filters)
    else:
        monkeypatch.setattr(stored_leaderboard, "marks_of", AsyncMock(return_value={}))
        current = (stored.page, stored.computed_at, stored.evidence_parts)
        page = await stored_leaderboard.answer_from_store(
            AsyncMock(
                execute=AsyncMock(return_value=Mock(one_or_none=lambda: current))
            ),
            stored,
            True,
            LeaderboardModelPage,
            ("benchmark", BENCHMARK_ID),
            (False, False),
            sort=(),
            offset=1,
            limit=1,
            table=AnalyzeModelStats,
            filters=filters,
        )
    if fallback:
        assert page is None
        return
    assert page is not None and page.items == [] and page.total == 1
    assert page.workflows is None
    assert "workflows" not in page.model_dump()


async def test_the_owner_and_other_audiences_never_reach_the_readers_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner, a dataset's setup and a read with no principal keep today's path."""
    for context in (
        _context(owner_id=READER.user_id),
        _context(dataset=True),
        _context(principal=None),
    ):
        reader = AsyncMock()
        answer, _ = await _dispatch(monkeypatch, context, reader)
        assert answer is None
        reader.assert_not_awaited()


async def test_a_miss_leaves_the_reader_on_todays_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the readers' page does not answer, the owner's stored page and its trial-set
    gate are still asked, as before."""
    reader = AsyncMock(return_value=None)
    answer, gate = await _dispatch(monkeypatch, _context(), reader)
    assert answer is None
    reader.assert_awaited_once()
    gate.assert_awaited_once()


def test_the_checks_correlate_every_subquery() -> None:
    """No statement joins an unrelated table (STA-878c lost a correlation once)."""
    statements = [
        ordinary_reader.audience_statement(READER, BENCHMARK_ID),
        ordinary_reader.no_extra_statement(READER, BENCHMARK_ID, SETTINGS_ID),
        ordinary_reader.stored_page_statement(BENCHMARK_ID, SETTINGS_ID),
    ]
    for statement in statements:
        assert isinstance(statement, sa.Select)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            statement.compile(
                dialect=postgresql.dialect(),
                linting=COLLECT_CARTESIAN_PRODUCTS | WARN_LINTING,
            )


def test_the_admission_row_is_granted_member_live() -> None:
    """The caller unpacks the row by position, so the columns keep their order."""
    statement = ordinary_reader.audience_statement(READER, BENCHMARK_ID)
    assert [c.name for c in statement.selected_columns] == ["granted", "member", "live"]


def test_the_live_column_is_the_published_and_live_predicate_alone() -> None:
    """A share, archive or deletion must not satisfy `live`, which skips `extra`."""
    statement = ordinary_reader.audience_statement(READER, BENCHMARK_ID)
    sql = str(
        statement.selected_columns["live"].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "custom_benchmarks.visibility = 'public'" in sql
    assert "custom_benchmarks.archived_at IS NULL" in sql
    assert "custom_benchmarks.deletion_started_at IS NULL" in sql
    assert "custom_benchmark_shares" not in sql


def test_the_admission_read_leaves_the_stamp_to_the_page_read() -> None:
    """A covered read pays `reader_fresh` once, in the page read."""
    statement = ordinary_reader.audience_statement(READER, BENCHMARK_ID)
    text = str(statement.compile(dialect=postgresql.dialect()))
    assert "analyze_reader_model_stats" not in text
    assert "leaderboard_totals_audiences" not in text


def test_the_page_read_selects_the_owners_build_it_names() -> None:
    """The one page statement carries the owner's build, so naming it costs no read."""
    statement = ordinary_reader.stored_page_statement(BENCHMARK_ID, SETTINGS_ID)
    assert "owner_computed_at" in statement.selected_columns


def test_the_miss_line_is_emitted_under_the_api_root_level() -> None:
    """`main.py` runs the root at WARNING; the miss line must still be emitted."""
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.WARNING)
    try:
        assert ordinary_reader.logger.isEnabledFor(logging.INFO)
    finally:
        root.setLevel(before)
