"""Unit tests for STA-1511-DRAIN Parts B, C, and E (scoped superseded walk,
single-pass audience counts, zero-outcome totals skip, batched multi-family drain)."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.routers import custom_benchmarks as custom_benchmarks_router
from ge_api.services import (
    agent_receipts,
    analyze_rebuild,
    analyze_stats,
    benchmark_reader_totals,
    campaign_cells,
    canonical_task_counts,
    comparison_verdicts,
    completed_rounds,
    leaderboard_totals,
    lock_order,
    publication_ranking,
    run_ends,
    run_visibility,
    score_projection,
)
from ge_core.ports.identity import Principal, Role


def _compile_pg(stmt: sa.Executable) -> str:
    """Compile *stmt* to PostgreSQL SQL text for structural verification."""
    return str(stmt.compile(dialect=postgresql.dialect()))


def _result(rows: Sequence[object]) -> SimpleNamespace:
    """Build a minimal SQLAlchemy result stub yielding *rows*."""
    items = list(rows)
    return SimpleNamespace(
        all=lambda: items,
        scalars=lambda: SimpleNamespace(all=lambda: items),
        mappings=lambda: items,
    )


def _fake_session() -> AsyncMock:
    """Create a mocked AsyncSession with nested-savepoint support."""
    session = AsyncMock()
    session.info = {}
    session.sync_session = SimpleNamespace(
        info=session.info,
        get_nested_transaction=lambda: None,
        get_transaction=lambda: None,
    )

    @asynccontextmanager
    async def _begin_nested():
        """Yield a dummy savepoint handle."""
        yield SimpleNamespace(rollback=AsyncMock())

    session.begin_nested = _begin_nested
    return session


def test_superseded_among_walks_forward_from_candidate_roots() -> None:
    """`superseded_among` anchors on candidate roots and checks both retry links."""
    cand_a, cand_b = uuid4(), uuid4()
    sql = _compile_pg(agent_receipts.superseded_among([cand_a, cand_b])).lower()
    assert "with recursive" in sql
    assert "retry_of_job_id" in sql
    assert "predecessor_job_id" in sql
    assert "run_group_attempt_current_executions" in sql
    assert "attempt_number >" in sql
    assert "exists" in sql and "trials" in sql
    assert "superseded_agent_jobs" not in sql

    empty_sql = _compile_pg(agent_receipts.superseded_among([])).lower()
    assert "false" in empty_sql


@pytest.mark.asyncio
async def test_all_audience_graded_counts_includes_private_only_candidates() -> None:
    """`all_audience_graded_counts` aggregates all 3 audiences in 1 query, drops
    fully-public families from `override_candidates`, and keeps private-only jobs."""
    pub_job, priv_job, all_pub_job = uuid4(), uuid4(), uuid4()
    session = _fake_session()
    session.execute.side_effect = [
        SimpleNamespace(scalar_one=lambda: "auto"),
        _result(
            [
                ("o", "t", pub_job, True, True, True, 2, 2, 2, 2),
                ("o", "t", priv_job, False, False, False, 0, 0, 0, 1),
                ("o", "pub_only", all_pub_job, True, True, True, 1, 1, 1, 1),
            ]
        ),
        SimpleNamespace(),
    ]

    (
        public,
        signed_in,
        evidence,
        candidates,
    ) = await run_visibility.all_audience_graded_counts(
        session, [("o", "t"), ("o", "pub_only")]
    )

    assert public == {("o", "t"): (1, 2), ("o", "pub_only"): (1, 1)}
    assert signed_in == {("o", "t"): (1, 2), ("o", "pub_only"): (1, 1)}
    assert evidence == {("o", "t"): (1, 2), ("o", "pub_only"): (1, 1)}
    assert candidates == {("o", "t"): [pub_job, priv_job]}
    assert ("o", "pub_only") not in candidates
    assert session.execute.await_count == 3  # plan_as enter + 1 query + plan_as exit
    query_sql = _compile_pg(session.execute.await_args_list[1].args[0]).lower()
    assert "superseded_agent_jobs" not in query_sql
    assert "scoped_candidate_roots" in query_sql

    empty_session = _fake_session()
    assert await run_visibility.all_audience_graded_counts(empty_session, []) == (
        {},
        {},
        {},
        {},
    )
    empty_session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_canonical_counts_empty_skip_vs_private_only_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero candidate jobs skip viewer sweep (still deleting stale rows), whereas
    private-only candidate jobs still run `_reconcile_viewer_overrides`."""
    tid = uuid4()
    member = SimpleNamespace(
        org="o",
        name="t",
        task_id=tid,
        signed_in_run_count=1,
        signed_in_graded_trial_count=1,
        public_run_count=1,
        public_graded_trial_count=1,
        run_readiness={"runnable": True, "admission": "accepted", "reason": None},
    )
    stale_override = SimpleNamespace(
        key="user:alice", task_org="o", task_name="t", run_count=1, graded_trial_count=1
    )

    # Case 1: zero candidate jobs skip _candidate_user_ids & batch_task_graded_counts.
    s_empty = _fake_session()
    s_empty.scalars.side_effect = [
        _result([member]),
        _result([]),
        _result([stale_override]),
    ]
    s_empty.execute.side_effect = [_result([]), SimpleNamespace(rowcount=1)]
    cand_mock = AsyncMock(return_value={"alice"})
    batch_mock = AsyncMock(return_value={})
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("o", "t")]),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "all_audience_graded_counts",
        AsyncMock(return_value=({}, {}, {}, {})),
    )
    monkeypatch.setattr(canonical_task_counts, "_candidate_user_ids", cand_mock)
    monkeypatch.setattr(canonical_task_counts, "batch_task_graded_counts", batch_mock)

    changed = await canonical_task_counts.refresh_canonical_task_counts(
        s_empty, families=[("o", "t")], include_readiness=False
    )
    assert changed == 2  # 1 member row reset + 1 stale override deleted
    assert (member.signed_in_run_count, member.public_run_count) == (0, 0)
    cand_mock.assert_not_awaited()
    batch_mock.assert_not_awaited()

    # Case 2: private-only job (all 3 audiences empty, but candidate_jobs non-empty!)
    priv_job = uuid4()
    s_priv = _fake_session()
    s_priv.scalars.side_effect = [_result([member]), _result([]), _result([])]
    s_priv.execute.side_effect = [
        _result([]),
        _result([("alice", Role.CONTRIBUTOR)]),
        SimpleNamespace(rowcount=1),
    ]
    cand_mock2 = AsyncMock(return_value={"alice"})
    batch_mock2 = AsyncMock(return_value={"alice": {("o", "t"): (1, 1)}})
    monkeypatch.setattr(
        canonical_task_counts,
        "all_audience_graded_counts",
        AsyncMock(return_value=({}, {}, {}, {("o", "t"): [priv_job]})),
    )
    monkeypatch.setattr(canonical_task_counts, "_candidate_user_ids", cand_mock2)
    monkeypatch.setattr(
        canonical_task_counts,
        "_viewer_access_signatures",
        AsyncMock(return_value={"alice": (False, "alice", (), (), (), ())}),
    )
    monkeypatch.setattr(canonical_task_counts, "batch_task_graded_counts", batch_mock2)

    changed_priv = await canonical_task_counts.refresh_canonical_task_counts(
        s_priv, families=[("o", "t")], include_readiness=False
    )
    assert changed_priv == 1
    cand_mock2.assert_awaited_once()
    batch_mock2.assert_awaited_once()
    assert batch_mock2.await_args.kwargs["candidate_jobs"] == {("o", "t"): [priv_job]}


@pytest.mark.asyncio
async def test_batch_task_graded_counts_candidate_jobs_rechecks_purged() -> None:
    """Candidate-scoped `batch_task_graded_counts` rechecks `purged_at IS NULL` and
    avoids rebuilding `superseded_agent_jobs`."""
    jid = uuid4()
    session = _fake_session()
    session.execute.side_effect = [
        SimpleNamespace(scalar_one=lambda: "auto"),
        _result([("alice", "o", "t", 1, 2)]),
        SimpleNamespace(),
    ]
    alice = Principal(user_id="alice", role=Role.CONTRIBUTOR)
    bob = Principal(user_id="bob", role=Role.CONTRIBUTOR)
    fam = SimpleNamespace(org="o", name="t")

    out = await run_visibility.batch_task_graded_counts(
        session, [alice, bob], [fam], candidate_jobs={("o", "t"): [jid]}
    )

    assert out == {"alice": {("o", "t"): (1, 2)}, "bob": {}}
    sql = _compile_pg(session.execute.await_args_list[1].args[0]).lower()
    assert "superseded_agent_jobs" not in sql
    assert "purged_at is null" in sql


@pytest.mark.asyncio
async def test_benchmarks_with_eligible_outcomes_and_zero_outcome_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-outcome benchmarks skip `scope_totals` for both owner and reader while
    still deleting stale totals and updating the reader manifest."""
    active_bm, empty_bm = uuid4(), uuid4()
    fam = ("o", "t")

    # Verify _benchmarks_with_eligible_outcomes SQL covers both membership tables.
    probe_session = _fake_session()
    probe_session.scalars.return_value = _result([active_bm])
    active = await leaderboard_totals._benchmarks_with_eligible_outcomes(
        probe_session, {active_bm: None, empty_bm: {fam}}
    )
    assert active == {active_bm}
    probe_sql = _compile_pg(probe_session.scalars.await_args.args[0]).lower()
    assert "run_group_jobs" in probe_sql
    assert "run_group_attempt_executions" in probe_sql
    assert "trial_outcomes" in probe_sql
    assert "root_agent_job_id" in probe_sql
    assert "eligible" in probe_sql

    # store_owner_totals with skip_insert=True deletes stale rows, skips owner_scope.
    owner_session = _fake_session()
    owner_scope_mock = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "owner_scope", owner_scope_mock)
    wrote = await leaderboard_totals.store_owner_totals(
        owner_session, ("benchmark", empty_bm, ""), {fam}, skip_insert=True
    )
    assert wrote is False
    owner_scope_mock.assert_not_awaited()
    assert owner_session.execute.await_count == 1
    assert (
        "delete from leaderboard_task_totals"
        in _compile_pg(owner_session.execute.await_args.args[0]).lower()
    )

    # Verify reader_replacement with skip_query=True skips reader_totals.
    reader_session = _fake_session()
    reader_session.execute.return_value = _result([])
    reader_totals_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(benchmark_reader_totals, "reader_totals", reader_totals_mock)
    rep = await benchmark_reader_totals.reader_replacement(
        reader_session, empty_bm, {fam}, skip_query=True
    )
    assert rep.families == {}
    assert rep.compared == frozenset({"o/t"})
    reader_totals_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_drain_batches_multi_family_and_falls_back_on_batch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-family `_drain` batches post-projection work once and falls back
    per-family on a non-LockOrderError failure."""
    fams = [("o", "t1"), ("o", "t2"), ("o", "t3")]

    def _rows() -> list[SimpleNamespace]:
        """Build three queued family-wide rows for the test drain."""
        return [
            SimpleNamespace(
                queue_id=i + 1,
                task_org=org,
                task_name=name,
                job_id=None,
                queued_by_insert=False,
                drain_only=False,
                queued_at=None,
            )
            for i, (org, name) in enumerate(fams)
        ]

    def _patch_common(
        pub_mock: AsyncMock, canon_mock: AsyncMock, totals_mock: AsyncMock
    ) -> None:
        """Stub drain stages around the post-projection batch hooks."""
        monkeypatch.setattr(
            canonical_task_counts, "lock_canonical_members", AsyncMock()
        )
        monkeypatch.setattr(
            score_projection,
            "skip_unscored",
            AsyncMock(side_effect=lambda s, q, d: list(q)),
        )
        monkeypatch.setattr(score_projection, "lock_families", AsyncMock())
        monkeypatch.setattr(
            score_projection,
            "_still_queued",
            AsyncMock(side_effect=lambda s, q: list(q)),
        )
        monkeypatch.setattr(run_ends, "settled_runs", AsyncMock(return_value=set()))
        monkeypatch.setattr(score_projection, "lock_runs", AsyncMock())
        monkeypatch.setattr(
            run_ends, "runs_ended", AsyncMock(return_value=(set(), False))
        )
        monkeypatch.setattr(run_ends, "run_jobs", AsyncMock(return_value=set()))
        monkeypatch.setattr(run_ends, "run_families", AsyncMock(return_value=set()))
        monkeypatch.setattr(analyze_stats, "lock_family_owners", AsyncMock())
        monkeypatch.setattr(publication_ranking, "lock_publications", AsyncMock())
        monkeypatch.setattr(
            score_projection,
            "project_changes",
            AsyncMock(
                side_effect=lambda s, ch: {
                    (org, name): score_projection.FamilyProjection({}, {}, {}, {})
                    for org, name, _ in ch
                }
            ),
        )
        monkeypatch.setattr(completed_rounds, "mark_round_registry", AsyncMock())
        monkeypatch.setattr(
            publication_ranking, "refresh_publication_run_counts", pub_mock
        )
        monkeypatch.setattr(
            canonical_task_counts, "refresh_canonical_task_counts", canon_mock
        )
        monkeypatch.setattr(
            analyze_stats, "mark_family_boards", AsyncMock(return_value={})
        )
        monkeypatch.setattr(analyze_rebuild, "request_rebuilds", lambda *a, **k: None)
        monkeypatch.setattr(leaderboard_totals, "store_task_totals", totals_mock)
        monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
        monkeypatch.setattr(run_ends, "ask_settled_now", AsyncMock())
        monkeypatch.setattr(campaign_cells, "follow_queued_jobs", AsyncMock())
        monkeypatch.setattr(comparison_verdicts, "follow_comparisons", AsyncMock())

    # 1. Batched happy path: 3 families -> 1 call each for pub/canon/totals.
    pub_ok, canon_ok, totals_ok = AsyncMock(), AsyncMock(), AsyncMock()
    _patch_common(pub_ok, canon_ok, totals_ok)
    session = _fake_session()
    tally = score_projection._Tally(
        board=score_projection.DrainBoardTiming(lambda: 0.0),
        line=score_projection._DrainLine(lambda: 0.0),
    )
    failed = await score_projection._drain(session, _rows(), tally)
    assert failed == 0
    assert pub_ok.await_count == 1
    assert canon_ok.await_count == 1
    assert totals_ok.await_count == 1

    # 2. Fallback path: batched canonical refresh fails, then t2 fails individually;
    # t1 and t3 still succeed and t2 is failed via _fail.
    async def _flaky_canon(_s, *, families=()):
        """Fail batched calls and family `t2` while allowing `t1` and `t3`."""
        fset = set(families)
        if len(fset) > 1 or ("o", "t2") in fset:
            raise RuntimeError("boom on t2")
        return 0

    pub_fb = AsyncMock()
    canon_fb = AsyncMock(side_effect=_flaky_canon)
    totals_fb = AsyncMock()
    fail_mock = AsyncMock()
    _patch_common(pub_fb, canon_fb, totals_fb)
    monkeypatch.setattr(score_projection, "_fail", fail_mock)
    session2 = _fake_session()
    tally2 = score_projection._Tally(
        board=score_projection.DrainBoardTiming(lambda: 0.0),
        line=score_projection._DrainLine(lambda: 0.0),
    )
    failed2 = await score_projection._drain(session2, _rows(), tally2)
    assert failed2 == 1
    fail_mock.assert_awaited_once()
    assert fail_mock.await_args.args[2] == "o/t2"

    # 3. LockOrderError propagates without fallback.
    canon_lo = AsyncMock(side_effect=lock_order.LockOrderError("out of order"))
    _patch_common(AsyncMock(), canon_lo, AsyncMock())
    with pytest.raises(lock_order.LockOrderError):
        await score_projection._drain(_fake_session(), _rows(), tally2)


@pytest.mark.asyncio
async def test_mark_and_dequeue_batch_scopes_run_finished_to_closed_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a mixed multi-family batch, `run_finished=True` applies only to owners of
    families whose run closed, never to unrelated marked owners."""
    closed_owner = ("benchmark", uuid4())
    other_owner = ("benchmark", uuid4())
    run_id = uuid4()
    job_a, job_b = uuid4(), uuid4()
    plan_closed = score_projection._Plan(
        rows=[SimpleNamespace(queue_id=1, drain_only=False, queued_at=None)],
        jobs={job_a},
        holds=True,
        closed={run_id},
        marks={("o", "closed")},
    )
    plan_other = score_projection._Plan(
        rows=[SimpleNamespace(queue_id=2, drain_only=False, queued_at=None)],
        jobs={job_b},
        holds=True,
        marks_family=True,
        marks={("o", "other")},
    )
    asks: list[tuple[set[object], bool]] = []

    def _capture_rebuilds(
        _s, owners, *, run_finished=False, cause=None, causes=None
    ) -> None:
        """Record each `request_rebuilds` owner set and its `run_finished` flag."""
        asks.append((set(owners), bool(run_finished)))

    async def _fake_marks(_s, families, **_kw):
        """Return distinct owners for the closed and unrelated families."""
        fset = set(families)
        if ("o", "closed") in fset:
            return {closed_owner: {("o", "closed")}}
        return {other_owner: {("o", "other")}}

    monkeypatch.setattr(
        publication_ranking, "refresh_publication_run_counts", AsyncMock()
    )
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", AsyncMock()
    )
    monkeypatch.setattr(analyze_stats, "mark_family_boards", _fake_marks)
    monkeypatch.setattr(leaderboard_totals, "store_task_totals", AsyncMock())
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", _capture_rebuilds)
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())

    tally = score_projection._Tally(
        board=score_projection.DrainBoardTiming(lambda: 0.0),
        line=score_projection._DrainLine(lambda: 0.0),
    )
    await score_projection._mark_and_dequeue_batch(
        _fake_session(),
        [
            (("o", "closed"), plan_closed, None),
            (("o", "other"), plan_other, None),
        ],
        tally,
    )

    finished_seen = {o for owners, fin in asks if fin for o in owners}
    non_finished_seen = {o for owners, fin in asks if not fin for o in owners}
    assert finished_seen == {closed_owner}
    assert non_finished_seen == {other_owner}


@pytest.mark.asyncio
async def test_mark_and_dequeue_batch_preserves_returned_fork_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-family batches mark per family so returned forks keep exact totals,
    causes, and `run_finished` attribution."""
    fork_fam = ("o", "fork")
    parent_fam = ("o", "parent")
    sibling_fam = ("o", "sibling")
    closed_fam = ("o", "closed")
    both_owner = ("dataset", uuid4())
    parent_only_owner = ("dataset", uuid4())
    closed_owner = ("dataset", uuid4())
    run_id = uuid4()

    plan_fork = score_projection._Plan(
        rows=[SimpleNamespace(queue_id=1, drain_only=False, queued_at=None)],
        holds=True,
        removes=True,
        marks_family=True,
        marks={fork_fam},
    )
    plan_sibling = score_projection._Plan(
        rows=[SimpleNamespace(queue_id=2, drain_only=False, queued_at=None)],
        holds=True,
        marks_family=True,
        marks={sibling_fam},
    )
    plan_closed = score_projection._Plan(
        rows=[SimpleNamespace(queue_id=3, drain_only=False, queued_at=None)],
        holds=True,
        closed={run_id},
        marks_family=True,
        marks={closed_fam},
    )

    holdings_by_owner = {
        both_owner: {parent_fam, sibling_fam},
        parent_only_owner: {parent_fam},
        closed_owner: {closed_fam},
    }

    async def _fake_marks(_s, families, **_kw):
        """Expand returned fork to its parent family and return matching owners."""
        expanded = set(families)
        if fork_fam in expanded:
            expanded.add(parent_fam)
        return {
            owner: held & expanded
            for owner, held in holdings_by_owner.items()
            if held & expanded
        }

    captured_totals: dict[object, set[tuple[str, str]]] = {}

    async def _capture_totals(_s, held, _scored):
        """Record the exact owner-to-families mapping passed to `store_task_totals`."""
        captured_totals.update({o: set(fams) for o, fams in held.items()})

    asks: list[tuple[set[object], bool, dict[object, set[str]]]] = []

    def _capture_rebuilds(
        _s, owners, *, run_finished=False, cause=None, causes=None
    ) -> None:
        """Record each `request_rebuilds` owner set, flag, and cause map."""
        asks.append(
            (
                set(owners),
                bool(run_finished),
                {o: set(c) for o, c in (causes or {}).items()},
            )
        )

    monkeypatch.setattr(
        publication_ranking, "refresh_publication_run_counts", AsyncMock()
    )
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", AsyncMock()
    )
    monkeypatch.setattr(analyze_stats, "mark_family_boards", _fake_marks)
    monkeypatch.setattr(leaderboard_totals, "store_task_totals", _capture_totals)
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", _capture_rebuilds)
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())

    tally = score_projection._Tally(
        board=score_projection.DrainBoardTiming(lambda: 0.0),
        line=score_projection._DrainLine(lambda: 0.0),
    )
    await score_projection._mark_and_dequeue_batch(
        _fake_session(),
        [
            (fork_fam, plan_fork, None),
            (sibling_fam, plan_sibling, None),
            (closed_fam, plan_closed, None),
        ],
        tally,
    )

    assert captured_totals[both_owner] == {fork_fam, sibling_fam}
    assert captured_totals[parent_only_owner] == {fork_fam}
    assert captured_totals[closed_owner] == {closed_fam}

    finished_seen = {o for owners, fin, _ in asks if fin for o in owners}
    non_finished_seen = {o for owners, fin, _ in asks if not fin for o in owners}
    assert finished_seen == {closed_owner}
    assert non_finished_seen == {both_owner, parent_only_owner}
    all_causes: dict[object, set[str]] = {}
    for _, _, c_map in asks:
        for owner, labels in c_map.items():
            all_causes.setdefault(owner, set()).update(labels)
    assert all_causes[parent_only_owner] == {"removal"}
    assert all_causes[both_owner] == {"removal", "score_data"}
    assert all_causes[closed_owner] == {"score_data"}


@pytest.mark.asyncio
async def test_drain_batch_rolls_back_projections_atomically_on_fallback_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a multi-family batch fails and a family also fails in per-family
    fallback, that family's projection writes roll back with its failed savepoint."""
    fams = [("o", "t1"), ("o", "t2"), ("o", "t3")]
    rows = [
        SimpleNamespace(
            queue_id=i + 1,
            task_org=org,
            task_name=name,
            job_id=None,
            queued_by_insert=False,
            drain_only=False,
            queued_at=None,
        )
        for i, (org, name) in enumerate(fams)
    ]
    committed_projections: list[tuple[str, str]] = []
    committed_marks: list[tuple[str, str]] = []

    session = AsyncMock()
    session.info = {}
    session.sync_session = SimpleNamespace(
        info=session.info,
        get_nested_transaction=lambda: None,
        get_transaction=lambda: None,
    )

    @asynccontextmanager
    async def _transactional_nested():
        """Simulate a real Postgres savepoint that restores writes on exception."""
        proj_len = len(committed_projections)
        mark_len = len(committed_marks)
        try:
            yield SimpleNamespace(rollback=AsyncMock())
        except BaseException:
            del committed_projections[proj_len:]
            del committed_marks[mark_len:]
            raise

    session.begin_nested = _transactional_nested

    async def _fake_project_changes(_s, changes):
        """Record projected families into the savepoint-tracked list."""
        out = {}
        for org, name, _ in changes:
            committed_projections.append((org, name))
            out[(org, name)] = score_projection.FamilyProjection({}, {}, {}, {})
        return out

    async def _flaky_canon(_s, *, families=()):
        """Fail batched calls and family `t2`, recording committed marks otherwise."""
        fset = set(families)
        if len(fset) > 1 or ("o", "t2") in fset:
            raise RuntimeError("boom on t2")
        committed_marks.extend(sorted(fset))
        return 0

    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", AsyncMock())
    monkeypatch.setattr(
        score_projection,
        "skip_unscored",
        AsyncMock(side_effect=lambda s, q, d: list(q)),
    )
    monkeypatch.setattr(score_projection, "lock_families", AsyncMock())
    monkeypatch.setattr(
        score_projection,
        "_still_queued",
        AsyncMock(side_effect=lambda s, q: list(q)),
    )
    monkeypatch.setattr(run_ends, "settled_runs", AsyncMock(return_value=set()))
    monkeypatch.setattr(score_projection, "lock_runs", AsyncMock())
    monkeypatch.setattr(run_ends, "runs_ended", AsyncMock(return_value=(set(), False)))
    monkeypatch.setattr(run_ends, "run_jobs", AsyncMock(return_value=set()))
    monkeypatch.setattr(run_ends, "run_families", AsyncMock(return_value=set()))
    monkeypatch.setattr(analyze_stats, "lock_family_owners", AsyncMock())
    monkeypatch.setattr(publication_ranking, "lock_publications", AsyncMock())
    monkeypatch.setattr(score_projection, "project_changes", _fake_project_changes)
    monkeypatch.setattr(completed_rounds, "mark_round_registry", AsyncMock())
    monkeypatch.setattr(
        publication_ranking, "refresh_publication_run_counts", AsyncMock()
    )
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", _flaky_canon
    )
    monkeypatch.setattr(analyze_stats, "mark_family_boards", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", lambda *a, **k: None)
    monkeypatch.setattr(leaderboard_totals, "store_task_totals", AsyncMock())
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(score_projection, "_fail", AsyncMock())
    monkeypatch.setattr(run_ends, "ask_settled_now", AsyncMock())
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", AsyncMock())
    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", AsyncMock())

    tally = score_projection._Tally(
        board=score_projection.DrainBoardTiming(lambda: 0.0),
        line=score_projection._DrainLine(lambda: 0.0),
    )
    failed = await score_projection._drain(session, rows, tally)
    assert failed == 1
    assert committed_projections == [("o", "t1"), ("o", "t3")]
    assert committed_marks == [("o", "t1"), ("o", "t3")]


@pytest.mark.asyncio
async def test_remove_benchmark_share_reuses_resolved_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`remove_benchmark_share` resolves benchmark families once and passes them to
    `invalidate_viewer_overrides` and `queue_benchmark_families`."""
    bid = uuid4()
    session = _fake_session()
    session.scalar.return_value = "guest"
    fams = [("o", "t1"), ("o", "t2")]
    resolve = AsyncMock(return_value=fams)
    invalidate = AsyncMock(return_value=1)
    queue = AsyncMock(return_value=2)
    monkeypatch.setattr(custom_benchmarks_router, "require_grant_change", AsyncMock())
    monkeypatch.setattr(custom_benchmarks_router, "lock_board_keys", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "benchmark_families", resolve)
    monkeypatch.setattr(
        canonical_task_counts, "invalidate_viewer_overrides", invalidate
    )
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    monkeypatch.setattr(
        "ge_api.services.live_changes.notify_comparison_definition", AsyncMock()
    )

    await custom_benchmarks_router.remove_benchmark_share(
        bid, "guest", Principal(user_id="owner", role=Role.CONTRIBUTOR), session
    )

    resolve.assert_awaited_once_with(session, bid)
    invalidate.assert_awaited_once_with(session, "guest", families=fams)
    queue.assert_awaited_once_with(session, bid, families=fams)
