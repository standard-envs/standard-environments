"""A public selection's shared answer (ADR-0061) serves both Analyze reads from one
statement each, with no viewer check; without it the checked reads run as before."""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql
from test_analyze_board_text import SEEN, _cell, _document, _loads, _texts

from ge_api.deps import get_current_user, get_session
from ge_api.routers import custom_benchmarks
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import assemble
from ge_core.ports.identity import Principal, Role

VIEWER = Principal(user_id="user-reader", role=Role.CONTRIBUTOR)
BOARD, JUDGE = uuid4(), uuid4()
BENCHMARK = SimpleNamespace(benchmark_id=uuid4())


def _stored(*, judge: UUID | None = JUDGE, building: bool = False) -> dict[str, Any]:
    """A grant's stored status, as the worker's `_status` call wrote it."""
    return {
        "board_id": str(BOARD),
        "judge_board_id": str(judge) if judge else None,
        "computed_at": "2026-12-21T23:42:10.123456+00:00",
        "scores_updating": False,
        "scores_stale": False,
        "run_in_progress": False,
        "building": building,
        "regrades": {"regraded": 1, "graded": 9},
        "judging": {"judge": 1},
        "invented_claims": {"total": {"assessed": 3}},
    }


class _Result:
    """One executed statement's rows."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Keep the rows."""
        self.rows = rows

    def one(self) -> tuple[Any, ...]:
        """The single row a scalar select returns."""
        [row] = self.rows
        return row

    def __iter__(self) -> Any:
        """Every row, as a cursor yields them."""
        return iter(self.rows)


class _Session:
    """A session answering each statement with the next canned rows, keeping them."""

    def __init__(self, *answers: list[tuple[Any, ...]]) -> None:
        """Queue the answers in statement order."""
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        """Record *statement* and answer it."""
        self.statements.append(statement)
        return _Result(self.answers.pop(0))


def _sql(statement: Any) -> str:
    """*statement* as PostgreSQL text with its values inline."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.fixture
def no_viewer_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any viewer check, calculation or alias read a grant hit must not make."""
    for name in (
        "_checked_benchmark_board",
        "_status",
        "_hidden_tasks",
        "read_texts",
        "_served",
    ):
        monkeypatch.setattr(
            analyze_stats, name, AsyncMock(side_effect=AssertionError(name))
        )


def _parts() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The board's and its judge pairing's stored part texts."""
    return _texts(_document()), _texts({"cells": [_cell("j1", SEEN)]})


async def test_a_grant_serves_the_stored_board_and_judge_from_one_statement(
    no_viewer_check: None,
) -> None:
    """The header row and both boards' parts come from one statement, and the body is
    the stored document with the stored counts, as the checked read splices it."""
    board, judged = _parts()
    rows = [
        (BOARD, *board[0]),
        (None, None, json.dumps(_stored())),
        *((BOARD, n, t) for n, t in board[1:]),
        *((JUDGE, n, t) for n, t in judged),
    ]
    session = _Session(rows)
    body = await analyze_stats.read_group_stats(session, VIEWER, BENCHMARK, uuid4(), "")
    assert len(session.statements) == 1
    served = _loads(body.decode())
    expected = assemble([(n, json.loads(t)) for n, t in board])
    expected["stats"].update(
        {k: _stored()[k] for k in ("regrades", "judging", "invented_claims")}
    )
    assert served["board"] == expected
    assert served["judge"] == assemble([(n, json.loads(t)) for n, t in judged])
    assert served["computed_at"] == "2026-12-21T23:42:10.123456+00:00"
    assert not {"building", "regrades", "judging", "invented_claims"} & set(served)


async def test_a_building_grant_reads_as_being_built(no_viewer_check: None) -> None:
    """A stored building status is today's 404, never another partition's document."""
    session = _Session([(None, None, json.dumps(_stored(building=True)))])
    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable, match="being built"):
        await analyze_stats.read_group_stats(session, VIEWER, BENCHMARK, uuid4(), "")


@pytest.mark.parametrize("missing", ["board", "judge", "grant"])
async def test_a_grant_missing_a_named_document_falls_back_to_the_checked_read(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """No half pair is served: a grant without its board's or named judge's parts, or
    no grant at all, leaves the read to the viewer's checked path."""
    board, judged = _parts()
    rows = [] if missing == "grant" else [(None, None, json.dumps(_stored()))]
    if missing != "board" and missing != "grant":
        rows += [(BOARD, n, t) for n, t in board]
    if missing == "board":
        rows += [(JUDGE, n, t) for n, t in judged]
    checked = AsyncMock(return_value=(None, None, None, False))
    served = AsyncMock(return_value=b"checked")
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "_served", served)
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=[]))
    body = await analyze_stats.read_group_stats(
        _Session(rows), VIEWER, BENCHMARK, uuid4(), ""
    )
    assert body == b"checked"
    checked.assert_awaited_once()


async def test_a_grant_serves_its_stored_status_with_the_legacy_replica_bit(
    monkeypatch: pytest.MonkeyPatch, no_viewer_check: None
) -> None:
    """A grant's status is the stored one, read in one statement, with whether the
    viewer's own board keys serve it, for a client that reads the legacy parts."""
    replication = AsyncMock(side_effect=lambda _s, _p, s: {**s, "replicated": False})
    monkeypatch.setattr(analyze_stats, "_replication", replication)
    session = _Session([(_stored(), True)])
    found = await analyze_stats.read_group_status(
        session, VIEWER, BENCHMARK, None, None, uuid4(), include_pending=True
    )
    assert found == {**_stored(), "replicated": False}
    assert len(session.statements) == 1


@pytest.mark.parametrize(
    ("owed", "include_pending", "pending"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
async def test_an_owed_answer_is_pending_only_for_a_read_that_asks(
    monkeypatch: pytest.MonkeyPatch, owed: bool, include_pending: bool, pending: bool
) -> None:
    """With no grant, an owed answer reads as pending with no status calculation when
    the read opts in; otherwise the checked status runs as before."""
    checked = AsyncMock(return_value=(None, None, None, False))
    status = AsyncMock(return_value=_stored())
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "_status", status)
    monkeypatch.setattr(
        analyze_stats, "_replication", AsyncMock(side_effect=lambda _s, _p, s, **_kw: s)
    )
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=[]))
    found = await analyze_stats.read_group_status(
        _Session([(None, owed)]),
        VIEWER,
        BENCHMARK,
        uuid4(),
        "p-1",
        include_pending=include_pending,
    )
    assert (found == {"kind": "pending"}) is pending
    assert status.await_count == (0 if pending else 1)


GROUP = uuid4()
#: A legacy partition row: the default rule picks it though its stored flag is unset.
LEGACY = SimpleNamespace(board_id=uuid4(), is_default=False)


def _checked_path(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stub the checked status read, returning its status call."""
    status = AsyncMock(return_value=_stored())
    monkeypatch.setattr(
        analyze_stats,
        "_checked_benchmark_board",
        AsyncMock(return_value=(None, None, None, False)),
    )
    monkeypatch.setattr(analyze_stats, "_status", status)
    monkeypatch.setattr(
        analyze_stats, "_replication", AsyncMock(side_effect=lambda _s, _p, s, **_kw: s)
    )
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=[]))
    return status


@pytest.mark.parametrize(("asked", "pending"), [(True, True), (False, False)])
async def test_a_default_selection_is_owed_by_the_ask_on_the_partition_its_grant_names(
    monkeypatch: pytest.MonkeyPatch, asked: bool, pending: bool
) -> None:
    """With no grant or waiting outcome, a pending read of a group's default asks after
    the board `benchmark_partition` picks, as the grant's default does, not its flag."""
    picked = AsyncMock(return_value=(LEGACY, False))
    monkeypatch.setattr(analyze_stats, "benchmark_partition", picked)
    status = _checked_path(monkeypatch)
    session = _Session([(None, False)], [(asked,)])
    found = await analyze_stats.read_group_status(
        session, VIEWER, BENCHMARK, GROUP, "", include_pending=True
    )
    assert (found == {"kind": "pending"}) is pending
    assert status.await_count == (0 if pending else 1)
    assert picked.await_args.args == (session, BENCHMARK, GROUP, None)
    [_, ask] = session.statements
    sql = _sql(ask)
    for text in (
        f"public_analyze_asks.board_id IN ('{LEGACY.board_id}')",
        f"custom_benchmarks.benchmark_id = '{BENCHMARK.benchmark_id}'",
        "custom_benchmarks.visibility = 'public'",
    ):
        assert text in sql, text


@pytest.mark.parametrize(
    ("answer", "partition", "include_pending"),
    [
        ((None, True), "", True),
        ((_stored(), False), "", True),
        ((None, False), "", False),
        ((None, False), "p-1", True),
    ],
)
async def test_only_a_pending_read_of_an_unanswered_default_looks_up_its_partition(
    monkeypatch: pytest.MonkeyPatch,
    answer: tuple[Any, bool],
    partition: str,
    include_pending: bool,
) -> None:
    """A grant, a waiting outcome, a read that does not ask, or a named partition (its
    ask is in the first statement) needs one statement and no partition lookup."""
    monkeypatch.setattr(
        analyze_stats,
        "benchmark_partition",
        AsyncMock(side_effect=AssertionError("benchmark_partition")),
    )
    _checked_path(monkeypatch)
    session = _Session([answer])
    await analyze_stats.read_group_status(
        session, VIEWER, BENCHMARK, GROUP, partition, include_pending=include_pending
    )
    assert len(session.statements) == 1


async def test_a_default_with_no_partition_keeps_the_checked_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group with no built or marked partition owes nothing, so the checked read's
    refusal answers, as before."""
    gone = analyze_stats.AnalyzeStatsUnavailable(
        "no statistics stored for this group yet"
    )
    monkeypatch.setattr(
        analyze_stats, "benchmark_partition", AsyncMock(side_effect=gone)
    )
    checked = AsyncMock(side_effect=gone)
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=[]))
    session = _Session([(None, False)])
    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable, match="no statistics"):
        await analyze_stats.read_group_status(
            session, VIEWER, BENCHMARK, GROUP, None, include_pending=True
        )
    checked.assert_awaited_once()
    assert len(session.statements) == 1


@pytest.mark.parametrize(
    ("args", "selects", "refuses", "asks"),
    [
        (
            (None, None, UUID(int=7)),
            ["settings_id = '00000000-0000-0000-0000-000000000007'"],
            ["is_default"],
            "analyze_model_stats.settings_id = '00000000-0000-0000-0000-000000000007'",
        ),
        (
            (UUID(int=8), "", None),
            ["group_id = '00000000-0000-0000-0000-000000000008'", "is_default"],
            ["partition_id ="],
            None,
        ),
        (
            (UUID(int=8), "p-1", None),
            ["partition_id = 'p-1'"],
            ["is_default"],
            "analyze_group_stats.partition_id = 'p-1'",
        ),
    ],
)
async def test_the_status_statement_selects_the_live_public_selection_and_its_owed_work(
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[Any, ...],
    selects: list[str],
    refuses: list[str],
    asks: str | None,
) -> None:
    """One statement reads the grant under the signed-in key on a live public benchmark
    and, beside it, a waiting outcome and a named board's ask on that live benchmark."""
    monkeypatch.setattr(
        analyze_stats, "_replication", AsyncMock(side_effect=lambda _s, _p, s: s)
    )
    session = _Session([(_stored(), False)])
    await analyze_stats.read_group_status(session, VIEWER, BENCHMARK, *args)
    [statement] = session.statements
    sql = _sql(statement)
    live = (
        f"custom_benchmarks.benchmark_id = '{BENCHMARK.benchmark_id}'",
        "custom_benchmarks.visibility = 'public'",
        "custom_benchmarks.archived_at IS NULL",
        "custom_benchmarks.deletion_started_at IS NULL",
    )
    owed = (
        sql.index("public_analyze_asks") if asks else sql.index("public_analyze_states")
    )
    grant = sql[:owed]
    for text in (
        "public_analyze_boards.key = 'audience:signed_in'",
        f"public_analyze_boards.benchmark_id = '{BENCHMARK.benchmark_id}'",
        *live,
        *selects,
    ):
        assert text in grant, text
    for text in refuses:
        assert text not in grant, text
    assert "public_analyze_states.waiting" in sql
    # A default selection's ask names the board the default rule picks, never the
    # stored column, so the first statement reads no ask and no group row.
    assert ("analyze_group_stats" in sql or "analyze_model_stats" in sql) is bool(asks)
    if asks:
        asked = sql[owed : sql.index("public_analyze_states")]
        for text in (*live, asks):
            assert text in asked, text
        assert "is_default" not in asked


def _app(session: Any) -> FastAPI:
    """The custom benchmark router with this viewer and *session*."""
    app = FastAPI()
    app.include_router(custom_benchmarks.router)

    async def user() -> Principal:
        """The viewer."""
        return VIEWER

    async def db() -> Any:
        """The session."""
        yield session

    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_session] = db
    return app


@pytest.mark.parametrize(
    ("query", "answer", "expected"),
    [
        ("include_pending=true", (None, True), {"kind": "pending"}),
        ("include_pending=true", (_stored(judge=None), True), None),
    ],
)
async def test_the_status_route_answers_pending_or_the_grant_after_the_access_check(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    answer: tuple[Any, bool],
    expected: dict[str, Any] | None,
) -> None:
    """The route checks the benchmark first, then a grant wins over an owed answer and
    an owed answer with no grant is the typed pending read."""
    owned = AsyncMock(return_value=BENCHMARK)
    monkeypatch.setattr(custom_benchmarks, "load_owned", owned)
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _s, _p, s: {**s, "replicated": True}),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(_Session([answer]))),
        base_url="http://test",
    ) as client:
        response = await client.get(
            f"/custom-benchmarks/{BENCHMARK.benchmark_id}/analyze/status"
            f"?settings_id={uuid4()}&{query}"
        )
    assert response.status_code == 200
    assert owned.await_args.kwargs == {"edit": False}
    body = response.json()
    if expected is not None:
        assert body == expected
    else:
        assert body["board_id"] == str(BOARD) and body["replicated"] is True
        assert body["computed_at"] == "2026-12-21T23:42:10.123456Z"
