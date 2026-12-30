"""Authorized Analyze board grants (ADR-0125) serve custom benchmark REST status and
board reads in priority order with `bench_owner:` exclusion and gated pending."""

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from test_analyze_board_text import SEEN, _cell, _document, _loads, _texts

from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import assemble
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="user-owner", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="user-admin", role=Role.ADMIN)
SHAREE = Principal(user_id="user-sharee", role=Role.CONTRIBUTOR)
BOARD, JUDGE, GROUP, SETUP = uuid4(), uuid4(), uuid4(), uuid4()


def _benchmark(
    *,
    visibility: str = "private",
    archived_at: Any = None,
    deletion_started_at: Any = None,
    owner_id: str = OWNER.user_id,
) -> Any:
    """Build a minimal custom benchmark row for REST read unit tests."""
    return SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id=owner_id,
        visibility=visibility,
        archived_at=archived_at,
        deletion_started_at=deletion_started_at,
    )


def _stored(*, judge: UUID | None = JUDGE, building: bool = False) -> dict[str, Any]:
    """Build a stored Analyze status payload as written to `analyze_board_grants`."""
    return {
        "board_id": str(BOARD),
        "judge_board_id": str(judge) if judge else None,
        "computed_at": "2026-12-30T01:02:03.123456+00:00",
        "scores_updating": False,
        "scores_stale": False,
        "run_in_progress": False,
        "building": building,
        "regrades": {"regraded": 2, "graded": 8},
        "judging": {"judge": 1},
        "invented_claims": {"total": {"assessed": 4}},
    }


class _Result:
    """One executed statement's canned rows."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Store canned rows."""
        self.rows = rows

    def one(self) -> tuple[Any, ...]:
        """Return the single row from a scalar/tuple select."""
        [row] = self.rows
        return row

    def __iter__(self) -> Any:
        """Yield canned rows."""
        return iter(self.rows)


class _Session:
    """Minimal AsyncSession stub recording executed SQL statements."""

    def __init__(self, *answers: list[tuple[Any, ...]]) -> None:
        """Queue answers in execution order."""
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        """Record *statement* and return the next queued result."""
        self.statements.append(statement)
        return _Result(self.answers.pop(0))


def _session(*answers: list[tuple[Any, ...]]) -> Any:
    """Create a stub session typed as `Any` for `AsyncSession` call sites."""
    return cast(Any, _Session(*answers))


def _sql(statement: Any) -> str:
    """Compile *statement* to PostgreSQL SQL with literal binds."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _parts() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return sample main and judge board part text pairs."""
    return _texts(_document()), _texts({"cells": [_cell("j1", SEEN)]})


def test_authorized_grant_keys_matches_zero_bench_owner_exclusion() -> None:
    """Owner strips `bench:<id>` and `member:*` while non-owners keep both."""
    benchmark_id, other_id = uuid4(), uuid4()
    owner_held = [
        "audience:signed_in",
        "user:owner",
        f"bench_owner:{benchmark_id}",
        f"bench:{benchmark_id}",
        f"bench:{other_id}",
        "org_member:org-1",
    ]
    assert analyze_stats._authorized_grant_keys(benchmark_id, owner_held) == [
        "audience:signed_in",
        "user:owner",
        f"bench_owner:{benchmark_id}",
        f"bench:{other_id}",
    ]
    sharee_held = [
        "audience:signed_in",
        "user:sharee",
        f"bench:{benchmark_id}",
        "org_member:org-1",
    ]
    assert (
        analyze_stats._authorized_grant_keys(benchmark_id, sharee_held) == sharee_held
    )


async def test_private_benchmark_status_serves_authorized_grant_without_live_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private benchmarks skip public lookup and read `analyze_board_grants`."""
    bench = _benchmark(visibility="private")
    keys = [
        f"user:{OWNER.user_id}",
        f"bench_owner:{bench.benchmark_id}",
        f"bench:{bench.benchmark_id}",
        f"org_member:{uuid4()}",
        "audience:signed_in",
    ]
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=keys))
    monkeypatch.setattr(
        analyze_stats,
        "_checked_benchmark_board",
        AsyncMock(side_effect=AssertionError("checked")),
    )
    replication = AsyncMock(
        side_effect=lambda _s, _p, s, **_kw: {**s, "replicated": True}
    )
    monkeypatch.setattr(analyze_stats, "_replication", replication)
    session = _session([(_stored(), None, False)])
    found = await analyze_stats.read_group_status(
        session, OWNER, bench, GROUP, "p-1", include_pending=True
    )
    assert found == {**_stored(), "replicated": True}
    assert replication.await_args is not None
    assert replication.await_args.kwargs["held"] == keys
    assert len(session.statements) == 1
    sql = _sql(session.statements[0])
    assert "analyze_board_grants" in sql
    assert "public_analyze_boards" not in sql
    assert f"user:{OWNER.user_id}" in sql
    assert f"bench:{bench.benchmark_id}" not in sql
    assert "org_member:" not in sql
    assert (
        "ORDER BY analyze_board_grants.priority ASC, analyze_board_grants.key ASC"
        in sql
    )


async def test_proof_failed_public_benchmark_falls_through_to_authorized_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live public benchmark missing a public grant serves its authorized grant."""
    bench = _benchmark(visibility="public")
    keys = [
        "audience:signed_in",
        f"user:{OWNER.user_id}",
        f"bench_owner:{bench.benchmark_id}",
    ]
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=keys))
    monkeypatch.setattr(
        analyze_stats,
        "_checked_benchmark_board",
        AsyncMock(side_effect=AssertionError("checked")),
    )
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _s, _p, s, **_kw: {**s, "replicated": True}),
    )
    # Statement 1: public status miss; Statement 2: authorized grant hit.
    session = _session([(None, False)], [(_stored(), None, False)])
    found = await analyze_stats.read_group_status(
        session, OWNER, bench, None, None, SETUP, include_pending=True
    )
    assert found == {**_stored(), "replicated": True}
    assert len(session.statements) == 2
    assert "public_analyze_boards" in _sql(session.statements[0])
    assert "analyze_board_grants" in _sql(session.statements[1])


async def test_private_benchmark_document_serves_authorized_grant_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private board downloads splice authorized grants and parts in one query."""
    bench = _benchmark(visibility="private")
    board, judged = _parts()
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=["audience:evidence", f"user:{ADMIN.user_id}"]),
    )
    monkeypatch.setattr(
        analyze_stats,
        "_checked_benchmark_board",
        AsyncMock(side_effect=AssertionError("checked")),
    )
    rows = [
        (None, None, json.dumps(_stored())),
        *((BOARD, n, t) for n, t in board),
        *((JUDGE, n, t) for n, t in judged),
    ]
    session = _session(rows)
    body = await analyze_stats.read_group_stats(session, ADMIN, bench, GROUP, "")
    assert len(session.statements) == 1
    served = _loads(body.decode())
    expected = assemble([(n, json.loads(t)) for n, t in board])
    expected["stats"].update(
        {k: _stored()[k] for k in ("regrades", "judging", "invented_claims")}
    )
    assert served["board"] == expected
    assert served["judge"] == assemble([(n, json.loads(t)) for n, t in judged])


async def test_building_authorized_grant_raises_unavailable_and_missing_parts_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Building grants raise 404; missing parts fall back to the checked read."""
    bench = _benchmark(visibility="private")
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=[f"user:{OWNER.user_id}"]),
    )
    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable, match="being built"):
        await analyze_stats.read_group_stats(
            _session([(None, None, json.dumps(_stored(building=True)))]),
            OWNER,
            bench,
            GROUP,
            "",
        )
    checked = AsyncMock(return_value=(None, None, None, False))
    served = AsyncMock(return_value=b"checked")
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "_served", served)
    body = await analyze_stats.read_group_stats(
        _session([(None, None, json.dumps(_stored()))]), OWNER, bench, GROUP, ""
    )
    assert body == b"checked"
    checked.assert_awaited_once()


@pytest.mark.parametrize(
    ("row", "include_pending", "expected_pending"),
    [
        ((None, True, False), True, True),
        ((None, True, False), False, False),
        ((None, None, True), True, True),
        ((None, False, True), True, False),
    ],
)
async def test_authorized_status_pending_rules_for_owner_and_admin(
    monkeypatch: pytest.MonkeyPatch,
    row: tuple[Any, ...],
    include_pending: bool,
    expected_pending: bool,
) -> None:
    """Waiting or asked status returns pending when opted in; denials fall through."""
    bench = _benchmark(visibility="private")
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=["audience:evidence", f"user:{ADMIN.user_id}"]),
    )
    checked = AsyncMock(return_value=(None, None, None, False))
    status = AsyncMock(return_value=_stored())
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "_status", status)
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _s, _p, s, **_kw: s),
    )
    found = await analyze_stats.read_group_status(
        _session([row]), ADMIN, bench, GROUP, "p-1", include_pending=include_pending
    )
    assert (found == {"kind": "pending"}) is expected_pending
    assert status.await_count == (0 if expected_pending else 1)


async def test_authorized_default_partition_checks_picked_board_ask_for_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unanswered default checks `public_analyze_asks` on `benchmark_partition`."""
    bench = _benchmark(visibility="private")
    picked = SimpleNamespace(board_id=BOARD)
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(
            return_value=[f"user:{OWNER.user_id}", f"bench_owner:{bench.benchmark_id}"]
        ),
    )
    monkeypatch.setattr(
        analyze_stats, "benchmark_partition", AsyncMock(return_value=(picked, False))
    )
    session = _session([(None, None, False)], [(True,)])
    found = await analyze_stats.read_group_status(
        session, OWNER, bench, GROUP, "", include_pending=True
    )
    assert found == {"kind": "pending"}
    assert f"public_analyze_asks.board_id IN ('{BOARD}')" in _sql(session.statements[1])


def test_pending_audience_requires_an_exact_share_or_live_membership() -> None:
    """A key for another benchmark or an archived organization cannot promise a row."""
    bench = _benchmark()
    bench.organization_id = uuid4()
    share = f"bench:{bench.benchmark_id}"
    member = f"org_member:{bench.organization_id}"
    eligible = analyze_stats._authorized_grant_audience
    assert not eligible(SHAREE, bench, [f"bench:{uuid4()}", f"org_member:{uuid4()}"])
    assert eligible(SHAREE, bench, [share])
    assert eligible(SHAREE, bench, [member])
    bench.archived_at = SEEN
    assert not eligible(SHAREE, bench, [member])
    assert eligible(SHAREE, bench, [share])
    bench.deletion_started_at = SEEN
    assert not eligible(SHAREE, bench, [share])


async def test_unrelated_share_does_not_wait_for_another_benchmark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrelated share cannot defer the checked read."""
    bench = _benchmark(visibility="private")
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=[f"user:{SHAREE.user_id}", f"bench:{uuid4()}"]),
    )
    checked = AsyncMock(return_value=(None, None, None, False))
    status = AsyncMock(return_value=_stored())
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "_status", status)
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _s, _p, s, **_kw: s),
    )
    session = _session([(None, None, False)])
    found = await analyze_stats.read_group_status(
        session, SHAREE, bench, GROUP, "p-1", include_pending=True
    )
    assert found == _stored()
    checked.assert_awaited_once()
    assert "public_analyze_asks" not in _sql(session.statements[0])


async def test_empty_keys_short_circuit_authorized_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An account with empty `users.permissions` runs zero grant SQL statements."""
    bench = _benchmark(visibility="private")
    monkeypatch.setattr(analyze_stats, "viewer_run_keys", AsyncMock(return_value=[]))
    checked = AsyncMock(return_value=(None, None, None, False))
    monkeypatch.setattr(analyze_stats, "_checked_benchmark_board", checked)
    monkeypatch.setattr(analyze_stats, "_status", AsyncMock(return_value=_stored()))
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _s, _p, s, **_kw: s),
    )
    session = _session()
    found = await analyze_stats.read_group_status(
        session, OWNER, bench, GROUP, "p-1", include_pending=True
    )
    assert found == _stored()
    assert session.statements == []


async def test_dataset_status_reads_authorized_grant_in_priority_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dataset status reads query `owner_kind='dataset'` in `(priority, key)` order."""
    dataset_id = uuid4()
    stored = _stored()
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=["audience:signed_in", "audience:evidence"]),
    )
    checked = AsyncMock()
    monkeypatch.setattr(analyze_stats, "_checked_dataset_board", checked)
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _s, _p, s, **_kw: {**s, "replicated": True}),
    )
    session = _session([(stored, None, False)])
    found = await analyze_stats.read_dataset_status(
        session, ADMIN, dataset_id, GROUP, "", include_pending=True
    )
    assert found["board_id"] == str(BOARD)
    assert found["replicated"] is True
    checked.assert_not_awaited()
    sql = _sql(session.statements[0])
    assert "analyze_board_grants.owner_kind = 'dataset'" in sql
    assert f"analyze_board_grants.owner_id = '{dataset_id}'" in sql
    assert (
        "ORDER BY analyze_board_grants.priority ASC, analyze_board_grants.key ASC"
        in sql
    )


async def test_dataset_document_splices_stored_grant_without_checked_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dataset board reads splice `owner_kind='dataset'` grant status and part texts."""
    dataset_id = uuid4()
    stored = _stored()
    texts = _texts(_document())
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=["audience:signed_in"]),
    )
    checked = AsyncMock()
    monkeypatch.setattr(analyze_stats, "_checked_dataset_board", checked)
    rows = [
        (None, None, json.dumps(stored)),
        *[(BOARD, part, body) for part, body in texts],
        *[(JUDGE, part, body) for part, body in texts],
    ]
    session = _session(rows)
    body = await analyze_stats.read_dataset_stats(session, OWNER, dataset_id, GROUP, "")
    parsed = _loads(body.decode())
    assert parsed["board_id"] == str(BOARD)
    expected = assemble([(part, json.loads(text)) for part, text in texts])
    expected["stats"].update(
        {k: stored[k] for k in ("regrades", "judging", "invented_claims")}
    )
    assert parsed["board"] == expected
    assert parsed["judge"] == assemble(
        [(part, json.loads(text)) for part, text in texts]
    )
    checked.assert_not_awaited()
    sql = _sql(session.statements[0])
    assert "analyze_board_grants.owner_kind = 'dataset'" in sql


async def test_dataset_status_pending_isolates_other_users_custom_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unanswered dataset default checks `readable_group` before reading asks, so a
    non-creator never receives `pending` for another user's custom group."""
    dataset_id = uuid4()
    picked = SimpleNamespace(board_id=BOARD)
    monkeypatch.setattr(
        analyze_stats,
        "viewer_run_keys",
        AsyncMock(return_value=["audience:signed_in", f"user:{SHAREE.user_id}"]),
    )
    monkeypatch.setattr(analyze_stats, "readable_group", AsyncMock(return_value=None))
    checked = AsyncMock(
        side_effect=analyze_stats.AnalyzeStatsUnavailable("no such leaderboard group")
    )
    monkeypatch.setattr(analyze_stats, "_checked_dataset_board", checked)
    session = _session([(None, None, False)])
    with pytest.raises(
        analyze_stats.AnalyzeStatsUnavailable, match="no such leaderboard group"
    ):
        await analyze_stats.read_dataset_status(
            session, SHAREE, dataset_id, GROUP, "", include_pending=True
        )
    assert len(session.statements) == 1

    # Public group with an active ask returns pending when opted in.
    public_group = SimpleNamespace(kind="public")
    monkeypatch.setattr(
        analyze_stats, "readable_group", AsyncMock(return_value=public_group)
    )
    monkeypatch.setattr(
        analyze_stats, "dataset_partition", AsyncMock(return_value=(picked, False))
    )
    session_pub = _session([(None, None, False)], [(True,)])
    found = await analyze_stats.read_dataset_status(
        session_pub, SHAREE, dataset_id, GROUP, "", include_pending=True
    )
    assert found == {"kind": "pending"}
    assert f"public_analyze_asks.board_id IN ('{BOARD}')" in _sql(
        session_pub.statements[1]
    )


async def test_dataset_status_http_route_forwards_include_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GET /datasets/{id}/analyze/status?include_pending=true` returns pending JSON."""
    import httpx
    from fastapi import FastAPI

    from ge_api.deps import get_current_user, get_session
    from ge_api.routers import datasets

    dataset_id = uuid4()
    session = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace()))
    read = AsyncMock(return_value={"kind": "pending"})
    monkeypatch.setattr(datasets, "read_dataset_status", read)
    app = FastAPI()
    app.include_router(datasets.router)
    app.dependency_overrides[get_current_user] = lambda: OWNER

    async def _db():
        """Yield mocked session."""
        yield session

    app.dependency_overrides[get_session] = _db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            f"/datasets/{dataset_id}/analyze/status",
            params={"group_id": str(GROUP), "include_pending": "true"},
        )
    assert resp.status_code == 200
    assert resp.json() == {"kind": "pending"}
    assert read.await_args is not None
    assert read.await_args.kwargs["include_pending"] is True
