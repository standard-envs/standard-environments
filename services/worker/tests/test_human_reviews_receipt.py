"""Mocked <1s tests for STA-859A receipt validation, refusal scope, and re-read."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators, visitors

from ge_api.human_review_schemas import HumanReviewRead
from ge_api.services.human_review_access import (
    HumanReviewConflict,
    HumanReviewNotFound,
    HumanReviewReadOnly,
    ReviewRoute,
)
from ge_api.services.human_review_preparation import HumanReviewPreparationReceipt
from ge_worker import human_reviews
from ge_worker.human_reviews import _Candidate

TOKEN = uuid4()
STAMPED_AT = datetime(2026, 12, 16, 11, 0, tzinfo=UTC)
FAMILY = ("acme", "review-task")
BENCHMARK_ID = uuid4()
KP = f"benchmark:{BENCHMARK_ID}:owner:alice:deployment:prod"
KS = f"benchmark:{BENCHMARK_ID}:deployment:prod"


def _read(group_id: UUID, task_id: UUID, *, state: str = "ready") -> HumanReviewRead:
    """Build a minimal schema-valid public review read."""
    return HumanReviewRead(
        group_id=group_id,
        task_id=task_id,
        state=state,
        intended_count=2,
        eligible_count=2 if state == "ready" else 0,
        unavailable_count=0,
        can_review=True,
    )


def _receipt(
    group_id: UUID,
    task_id: UUID,
    *,
    scope_key: str = KP,
    family: tuple[str, str] = FAMILY,
    covered_owners: frozenset[tuple[UUID, UUID]] | None = None,
    inventory_digest: str = "sha256:" + "a" * 64,
    deployments: frozenset[str] = frozenset({"prod"}),
    state: str = "ready",
    routes: frozenset[ReviewRoute] = frozenset(),
) -> HumanReviewPreparationReceipt:
    """Build an internal preparation receipt with explicit scope and owner proof."""
    owners = (
        frozenset({(group_id, task_id)}) if covered_owners is None else covered_owners
    )
    return HumanReviewPreparationReceipt(
        read=_read(group_id, task_id, state=state),
        scope_key=scope_key,
        family=family,
        covered_owners=owners,
        inventory_digest=inventory_digest,
        owner_deployments={owner: deployments for owner in owners},
        routes=routes,
    )


def _session_factory(session: Any | None = None):
    """Wrap one mocked AsyncSession in an async context manager factory."""
    current = session if session is not None else AsyncMock()
    if session is None:
        current.execute.return_value = []

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield current

    return sessions, current


def _compile(statement: Any) -> str:
    """Compile SQLAlchemy statement text for PostgreSQL dialect checks."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_scope_mismatch_receipt_credits_neither_h_nor_prior_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G and H selected at Kp with a Ks receipt (with or without a prior refusal)
    skip marking completely; same-key control marks covered owners."""
    g_id, h_id, r_id = uuid4(), uuid4(), uuid4()
    t_g, t_h, t_r = uuid4(), uuid4(), uuid4()
    sessions, _ = _session_factory()
    mark_prepared = AsyncMock()
    mark_due = AsyncMock()
    monkeypatch.setattr(human_reviews, "_mark_prepared", mark_prepared)
    monkeypatch.setattr(human_reviews, "_mark_due", mark_due)

    # 1. Direct C1 mismatch: G and H selected at Kp, G returns a successful Ks receipt.
    async def prepare_ks(_session, group_id, task_id, _owner):
        """Simulate G moving to Ks before preparation and preparing Ks alone."""
        assert (group_id, task_id) == (g_id, t_g)
        return _receipt(
            g_id, t_g, scope_key=KS, covered_owners=frozenset({(g_id, t_g)})
        )

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        prepare_ks,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice"), _Candidate(h_id, t_h, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    mark_prepared.assert_not_awaited()
    mark_due.assert_not_awaited()

    # 2. Prior refusal followed by a Ks receipt invalidates the whole mark.
    calls: list[tuple[UUID, UUID, str]] = []

    async def refuse_then_ks(_session, group_id, task_id, owner):
        """Refuse first candidate, then return a mismatched Ks receipt on the second."""
        calls.append((group_id, task_id, owner))
        if group_id == r_id:
            raise HumanReviewReadOnly("benchmark Edit access is required")
        return _receipt(
            g_id, t_g, scope_key=KS, covered_owners=frozenset({(g_id, t_g)})
        )

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        refuse_then_ks,
        KP,
        FAMILY,
        [
            _Candidate(r_id, t_r, "bob"),
            _Candidate(g_id, t_g, "alice"),
            _Candidate(h_id, t_h, "alice"),
        ],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    assert calls == [(r_id, t_r, "bob"), (g_id, t_g, "alice")]
    mark_prepared.assert_not_awaited()
    mark_due.assert_not_awaited()

    # 3. Same-key control: Kp receipt covering G and H marks both and reports ready.
    covered = frozenset({(g_id, t_g), (h_id, t_h)})

    async def prepare_kp(_session, group_id, task_id, _owner):
        """Return a matching Kp receipt covering both G and H."""
        return _receipt(group_id, task_id, scope_key=KP, covered_owners=covered)

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        prepare_kp,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice"), _Candidate(h_id, t_h, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is True
    mark_due.assert_not_awaited()
    mark_prepared.assert_awaited_once()
    args = mark_prepared.await_args.args
    assert args[1:4] == (KP, FAMILY, STAMPED_AT)
    assert mark_prepared.await_args.kwargs == {
        "owners": covered,
        "seen": [(g_id, t_g), (h_id, t_h)],
    }


async def test_widened_alternative_mismatch_invalidates_prior_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mismatched receipt from a widened submitter skips marking earlier refusals."""
    g_id, w_id, t_g, t_w = uuid4(), uuid4(), uuid4(), uuid4()
    sessions, _ = _session_factory()
    mark_prepared = AsyncMock()
    mark_due = AsyncMock()
    monkeypatch.setattr(human_reviews, "_mark_prepared", mark_prepared)
    monkeypatch.setattr(human_reviews, "_mark_due", mark_due)
    monkeypatch.setattr(
        human_reviews,
        "_other_submitters",
        AsyncMock(return_value=[_Candidate(w_id, t_w, "carol")]),
    )

    async def refuse_then_widened_ks(_session, group_id, task_id, _owner):
        """Refuse initial candidate; widened alternative returns a Ks receipt."""
        if group_id == g_id:
            raise HumanReviewNotFound("no human review group")
        return _receipt(
            w_id, t_w, scope_key=KS, covered_owners=frozenset({(w_id, t_w)})
        )

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        refuse_then_widened_ks,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    mark_prepared.assert_not_awaited()
    mark_due.assert_not_awaited()


@pytest.mark.parametrize(
    "case",
    [
        "empty-owners",
        "missing-attempted-owner",
        "wrong-family",
        "empty-digest",
        "wrong-deployment",
        "bare-read",
        "none",
    ],
)
async def test_invalid_or_empty_receipt_never_credits_owners(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Empty reads, missing receipts, wrong family, or wrong deployment never mark."""
    g_id, h_id, t_g, t_h = uuid4(), uuid4(), uuid4(), uuid4()
    sessions, _ = _session_factory()
    mark_prepared = AsyncMock()
    mark_due = AsyncMock()
    monkeypatch.setattr(human_reviews, "_mark_prepared", mark_prepared)
    monkeypatch.setattr(human_reviews, "_mark_due", mark_due)

    payloads: dict[str, Any] = {
        "empty-owners": _receipt(g_id, t_g, covered_owners=frozenset()),
        "missing-attempted-owner": _receipt(
            g_id, t_g, covered_owners=frozenset({(h_id, t_h)})
        ),
        "wrong-family": _receipt(
            g_id, t_g, family=("acme", "other"), covered_owners=frozenset({(g_id, t_g)})
        ),
        "empty-digest": _receipt(
            g_id, t_g, inventory_digest="", covered_owners=frozenset({(g_id, t_g)})
        ),
        "wrong-deployment": _receipt(
            g_id,
            t_g,
            deployments=frozenset({"staging"}),
            covered_owners=frozenset({(g_id, t_g)}),
        ),
        "bare-read": _read(g_id, t_g),
        "none": None,
    }

    async def prepare(_session, _group_id, _task_id, _owner):
        """Return the invalid or incomplete preparation result under test."""
        return payloads[case]

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        prepare,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice"), _Candidate(h_id, t_h, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    mark_prepared.assert_not_awaited()
    mark_due.assert_not_awaited()


async def test_all_refused_and_success_marks_keep_scope_and_owner_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All-refused intersects refused owners with fresh scope_key() == key; success
    marks only covered owners in that fresh scope."""
    g_id, h_id, t_g, t_h = uuid4(), uuid4(), uuid4(), uuid4()
    executed: list[Any] = []
    session = AsyncMock()

    owners = frozenset({(g_id, t_g), (h_id, t_h)})
    states = {pair: (TOKEN, None, STAMPED_AT) for pair in owners}
    routes = frozenset(
        ReviewRoute(pair, uuid4(), "prod", None, uuid4(), 0, True) for pair in owners
    )
    credit = human_reviews._Credit(TOKEN, owners, "prod", states, routes, {})
    monkeypatch.setattr(human_reviews, "_observe", AsyncMock(return_value=credit))
    monkeypatch.setattr(human_reviews, "_owner_states", AsyncMock(return_value=states))
    monkeypatch.setattr(human_reviews, "review_routes", AsyncMock(return_value=routes))
    monkeypatch.setattr(human_reviews, "lock_review_routes", AsyncMock())
    monkeypatch.setattr(human_reviews, "fence_preparation", AsyncMock())

    async def execute(statement: Any) -> Any:
        """Record UPDATE statements and simulate the matching returned pairs."""
        executed.append(statement)
        return [pair for pair in owners if str(pair[1]) in _compile(statement)]

    session.execute = execute
    sessions, _ = _session_factory(session)
    monkeypatch.setattr(human_reviews, "_other_submitters", AsyncMock(return_value=[]))

    async def always_refuse(_session, _group_id, _task_id, _owner):
        """Refuse every submitter so the scope ends in the all-refused path."""
        raise HumanReviewReadOnly("this benchmark is read-only")

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        always_refuse,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice"), _Candidate(h_id, t_h, "bob")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    assert len(executed) == 1
    sql = _compile(executed[0])
    assert "UPDATE run_group_tasks" in sql
    # Fresh scope filter must NEVER be replaced by the refused list.
    assert "FROM run_groups" in sql
    assert KP in sql
    assert str(g_id) in sql and str(h_id) in sql
    assert str(t_g) in sql and str(t_h) in sql
    assert "review_snapshot IS NOT NULL" in sql
    assert "review_prepared_at IS NOT NULL" in sql
    session.commit.assert_awaited_once()

    # Success path where only G is in covered_owners must constrain UPDATE to G only.
    executed.clear()
    session.commit.reset_mock()

    monkeypatch.setattr(
        human_reviews,
        "_owner_states",
        AsyncMock(return_value={(g_id, t_g): states[g_id, t_g]}),
    )

    async def prepare_only_g(_session, _group_id, _task_id, _owner):
        """Return a valid Kp receipt whose inventory covered only G."""
        return _receipt(
            g_id,
            t_g,
            scope_key=KP,
            covered_owners=frozenset({(g_id, t_g)}),
            state="collecting_runs",
            routes=frozenset(r for r in routes if r.owner == (g_id, t_g)),
        )

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        prepare_only_g,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice"), _Candidate(h_id, t_h, "bob")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    assert len(executed) == 1
    sql = _compile(executed[0])
    assert "FROM run_groups" in sql and KP in sql
    assert str(g_id) in sql and str(t_g) in sql
    assert str(t_h) not in sql


async def test_conflict_or_error_marks_selected_candidates_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected error or HumanReviewConflict leaves selected candidates due."""
    g_id, h_id, t_g, t_h = uuid4(), uuid4(), uuid4(), uuid4()
    sessions, _ = _session_factory()
    mark_prepared = AsyncMock()
    mark_due = AsyncMock()
    monkeypatch.setattr(human_reviews, "_mark_prepared", mark_prepared)
    monkeypatch.setattr(human_reviews, "_mark_due", mark_due)

    async def raise_conflict(_session, _group_id, _task_id, _owner):
        """Simulate recorder rejecting a mid-render scope or inventory move."""
        raise HumanReviewConflict("execution membership changed during preparation")

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        raise_conflict,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice"), _Candidate(h_id, t_h, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is False
    mark_prepared.assert_not_awaited()
    mark_due.assert_awaited_once()
    assert mark_due.await_args.args[1:] == ([(g_id, t_g), (h_id, t_h)], TOKEN)


async def test_prepare_reviews_post_lock_reread_drops_changed_rows_keeping_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After FOR UPDATE locks rows, a fresh SELECT re-checks scope, family, submitter,
    and deployment; changed rows stay pending and kept rows keep pick order."""
    g_keep_1, g_moved, g_retagged, g_keep_2 = uuid4(), uuid4(), uuid4(), uuid4()
    t1, t2, t3, t4 = uuid4(), uuid4(), uuid4(), uuid4()
    picked = [
        (g_keep_1, t1, "alice", KP, "acme", "t-first", STAMPED_AT),
        (g_moved, t2, "alice", KP, "acme", "t-moved", STAMPED_AT),
        (g_retagged, t3, "alice", KP, "acme", "t-retag", STAMPED_AT),
        (g_keep_2, t4, "bob", KP, "acme", "t-second", STAMPED_AT),
    ]
    # Fresh re-read returns rows out of order; g_moved changed to Ks; g_retagged gone.
    fresh = [
        (g_keep_2, t4, "bob", KP, "acme", "t-second"),
        (g_moved, t2, "alice", KS, "acme", "t-moved"),
        (g_keep_1, t1, "alice", KP, "acme", "t-first"),
    ]
    executed: list[Any] = []
    session = AsyncMock()

    async def execute(statement: Any) -> Any:
        """Serve locked pick, fresh re-read, and attempt-timestamp update in order."""
        executed.append(statement)
        if len(executed) == 1:
            return SimpleNamespace(all=lambda: picked)
        if len(executed) == 2:
            return SimpleNamespace(all=lambda: fresh)
        return SimpleNamespace()

    session.execute = execute
    sessions, _ = _session_factory(session)

    seen_scopes: list[tuple[str, tuple[str, str], list[_Candidate], str | None]] = []

    async def fake_prepare_scope(
        _sessions,
        _prepare,
        key,
        family,
        candidates,
        passed_stamped_at,
        *,
        deployment=None,
        token,
    ) -> bool:
        """Record kept scope order and deployment forwarded from prepare_reviews."""
        assert passed_stamped_at == STAMPED_AT
        seen_scopes.append((key, family, list(candidates), deployment))
        return True

    monkeypatch.setattr(human_reviews, "_prepare_scope", fake_prepare_scope)

    prepared = await human_reviews.prepare_reviews(
        sessions,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        deployment="prod",
    )

    assert prepared == 2
    assert len(executed) == 3
    reread_sql = _compile(executed[1])
    assert "review_snapshot IS NOT NULL" in reread_sql
    assert "job_submissions.deployment = 'prod'" in reread_sql
    update_sql = _compile(executed[2])
    assert str(g_keep_1) in update_sql and str(g_keep_2) in update_sql
    assert str(g_moved) not in update_sql and str(g_retagged) not in update_sql
    session.commit.assert_awaited_once_with()
    assert seen_scopes == [
        (KP, ("acme", "t-first"), [_Candidate(g_keep_1, t1, "alice")], "prod"),
        (KP, ("acme", "t-second"), [_Candidate(g_keep_2, t4, "bob")], "prod"),
    ]


async def test_prepare_reviews_returns_zero_without_commit_when_all_locked_rows_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If every locked row changed before re-read, leave all pending without commit."""
    g_id, t_id = uuid4(), uuid4()
    picked = [(g_id, t_id, "alice", KP, "acme", "task", STAMPED_AT)]
    fresh = [(g_id, t_id, "alice", KS, "acme", "task")]
    executed: list[Any] = []
    session = AsyncMock()

    async def execute(statement: Any) -> Any:
        """Return one picked row whose scope changed on fresh re-read."""
        executed.append(statement)
        return SimpleNamespace(all=lambda: picked if len(executed) == 1 else fresh)

    session.execute = execute
    sessions, _ = _session_factory(session)
    prepare_scope = AsyncMock()
    monkeypatch.setattr(human_reviews, "_prepare_scope", prepare_scope)

    prepared = await human_reviews.prepare_reviews(
        sessions,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        deployment="prod",
    )

    assert prepared == 0
    assert len(executed) == 2
    session.commit.assert_not_awaited()
    prepare_scope.assert_not_awaited()
    # Ensure operators import stays clean / verify tuple filter shape on reread.
    tuple_filters = [
        node
        for node in visitors.iterate(executed[1])
        if getattr(node, "operator", None) is operators.in_op
    ]
    assert tuple_filters


async def test_widened_alternative_valid_receipt_marks_covered_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an initial refusal, a valid Kp receipt from a widened submitter marks."""
    g_id, w_id, t_g, t_w = uuid4(), uuid4(), uuid4(), uuid4()
    sessions, _ = _session_factory()
    mark_prepared = AsyncMock()
    mark_due = AsyncMock()
    monkeypatch.setattr(human_reviews, "_mark_prepared", mark_prepared)
    monkeypatch.setattr(human_reviews, "_mark_due", mark_due)
    monkeypatch.setattr(
        human_reviews,
        "_other_submitters",
        AsyncMock(return_value=[_Candidate(w_id, t_w, "carol")]),
    )
    covered = frozenset({(g_id, t_g), (w_id, t_w)})

    async def refuse_then_widened_kp(_session, group_id, task_id, _owner):
        """Refuse initial candidate; widened submitter returns a valid Kp receipt."""
        if group_id == g_id:
            raise HumanReviewReadOnly("revoked edit")
        return _receipt(w_id, t_w, scope_key=KP, covered_owners=covered)

    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        refuse_then_widened_kp,
        KP,
        FAMILY,
        [_Candidate(g_id, t_g, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert ready is True
    mark_due.assert_not_awaited()
    mark_prepared.assert_awaited_once()
    assert mark_prepared.await_args.kwargs == {
        "owners": covered,
        "seen": [(g_id, t_g), (w_id, t_w)],
    }


async def test_prepare_reviews_reread_rejects_family_or_submitter_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-lock re-read drops rows whose family org, name, or submitter changed."""
    g_org, g_name, g_owner = uuid4(), uuid4(), uuid4()
    t1, t2, t3 = uuid4(), uuid4(), uuid4()
    picked = [
        (g_org, t1, "alice", KP, "acme", "task", STAMPED_AT),
        (g_name, t2, "alice", KP, "acme", "task", STAMPED_AT),
        (g_owner, t3, "alice", KP, "acme", "task", STAMPED_AT),
    ]
    fresh = [
        (g_org, t1, "alice", KP, "other-org", "task"),
        (g_name, t2, "alice", KP, "acme", "other-task"),
        (g_owner, t3, "bob", KP, "acme", "task"),
    ]
    executed: list[Any] = []
    session = AsyncMock()

    async def execute(statement: Any) -> Any:
        """Serve picked rows and mutated fresh rows."""
        executed.append(statement)
        return SimpleNamespace(all=lambda: picked if len(executed) == 1 else fresh)

    session.execute = execute
    sessions, _ = _session_factory(session)
    prepare_scope = AsyncMock()
    monkeypatch.setattr(human_reviews, "_prepare_scope", prepare_scope)

    prepared = await human_reviews.prepare_reviews(
        sessions,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        deployment="prod",
    )
    assert prepared == 0
    session.commit.assert_not_awaited()
    prepare_scope.assert_not_awaited()


async def test_mark_prepared_with_empty_owners_writes_nothing() -> None:
    """An empty owner set never issues an UPDATE or commits."""
    session = AsyncMock()
    await human_reviews._mark_prepared(
        session,
        KP,
        FAMILY,
        STAMPED_AT,
        human_reviews._Credit(TOKEN, frozenset(), "prod", {}, frozenset(), {}),
        None,
        owners=frozenset(),
        seen=[],
    )
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_mixed_deployment_scope_checks_and_marks_per_owner_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A staging worker rejects an owner whose own jobs are local even when another
    scope owner ran on staging, and only credits staging-owned pairs on success."""
    g_local, g_staging = uuid4(), uuid4()
    t_local, t_staging = uuid4(), uuid4()
    sessions, _ = _session_factory()
    mark_prepared = AsyncMock()
    mark_due = AsyncMock()
    monkeypatch.setattr(human_reviews, "_mark_prepared", mark_prepared)
    monkeypatch.setattr(human_reviews, "_mark_due", mark_due)
    covered = frozenset({(g_local, t_local), (g_staging, t_staging)})
    per_owner = {
        (g_local, t_local): frozenset({"local"}),
        (g_staging, t_staging): frozenset({"staging"}),
    }

    async def prepare_mixed(_session, group_id, task_id, _owner):
        """Return a mixed-deployment receipt for the requested owner."""
        return HumanReviewPreparationReceipt(
            read=_read(group_id, task_id),
            scope_key=KP,
            family=FAMILY,
            covered_owners=covered,
            inventory_digest="sha256:" + "a" * 64,
            owner_deployments=per_owner,
        )

    # Attempting local-only owner from staging worker must fail route validation.
    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        prepare_mixed,
        KP,
        FAMILY,
        [
            _Candidate(g_local, t_local, "alice"),
            _Candidate(g_staging, t_staging, "bob"),
        ],
        STAMPED_AT,
        token=TOKEN,
        deployment="staging",
    )
    assert ready is False
    mark_prepared.assert_not_awaited()
    mark_due.assert_not_awaited()

    # Attempting staging owner from staging worker marks ONLY the staging owner.
    ready = await human_reviews._prepare_scope(
        sessions,  # type: ignore[arg-type]
        prepare_mixed,
        KP,
        FAMILY,
        [
            _Candidate(g_staging, t_staging, "bob"),
            _Candidate(g_local, t_local, "alice"),
        ],
        STAMPED_AT,
        token=TOKEN,
        deployment="staging",
    )
    assert ready is True
    mark_due.assert_not_awaited()
    mark_prepared.assert_awaited_once()
    assert mark_prepared.await_args.kwargs == {
        "owners": frozenset({(g_staging, t_staging)}),
        "seen": [(g_staging, t_staging), (g_local, t_local)],
    }


async def test_failure_reset_requires_the_attempt_token() -> None:
    """An old failure cannot clear a newer success at equal time."""
    session = AsyncMock()
    token = uuid4()
    await human_reviews._mark_due(session, [(uuid4(), uuid4())], token)
    statement = session.execute.await_args.args[0]
    comparisons = [
        node
        for node in visitors.iterate(statement.whereclause)
        if getattr(getattr(node, "left", None), "name", None) == "review_claim_token"
        and getattr(node, "operator", None) is operators.eq
    ]
    assert len(comparisons) == 1 and comparisons[0].right.value == token
    assert "review_claim_token=NULL" in _compile(statement)


async def test_credit_uses_only_frozen_ids_on_matching_routes() -> None:
    """A late lower ID, stale generation and pending file retry stay outstanding."""

    owner = (uuid4(), uuid4())
    job, token = uuid4(), uuid4()
    route = ReviewRoute(owner, job, "prod", token, uuid4(), 0, True)
    pending = [
        (4, *owner, job, token, "job_finished"),
        (5, *owner, job, uuid4(), "job_finished"),
        (6, *owner, job, token, "artifacts_pending"),
    ]
    session = AsyncMock()
    session.execute.return_value = list(pending)
    ids = await human_reviews._observed_ids(
        session, KP, FAMILY, "prod", frozenset({route})
    )
    pending.append((3, *owner, job, token, "job_finished"))
    assert ids == {4: owner}


@pytest.mark.parametrize("changed", ["claim", "pin", "none"])
async def test_mark_requires_original_claim_and_terminal_proof(monkeypatch, changed):
    """A newer claim skips credit and a pin change rolls back both mark and deletion."""
    from sqlalchemy import Delete, Update

    group, task = owner = (uuid4(), uuid4())
    owners = frozenset({owner})
    routes = frozenset({ReviewRoute(owner, uuid4(), "prod", None, uuid4(), 0, True)})
    original = {owner: (TOKEN, None, STAMPED_AT)}
    credit = human_reviews._Credit(TOKEN, owners, "prod", original, routes, {4: owner})
    sessions, session = _session_factory()
    monkeypatch.setattr(human_reviews, "_observe", AsyncMock(return_value=credit))
    fresh = {owner: (uuid4(), None, STAMPED_AT)} if changed == "claim" else original
    monkeypatch.setattr(human_reviews, "_owner_states", AsyncMock(return_value=fresh))
    session.execute.side_effect = [[owner], []]
    fence = AsyncMock(
        side_effect=HumanReviewConflict("pin moved") if changed == "pin" else None
    )
    monkeypatch.setattr(human_reviews, "fence_preparation", fence)
    result = await human_reviews._prepare_scope(
        sessions,
        AsyncMock(return_value=_receipt(group, task, routes=routes)),
        KP,
        FAMILY,
        [_Candidate(group, task, "alice")],
        STAMPED_AT,
        token=TOKEN,
        deployment="prod",
    )
    assert result == (changed == "none")
    if changed == "claim":
        session.execute.assert_not_awaited()
        fence.assert_not_awaited()
    else:
        update, delete = [call.args[0] for call in session.execute.await_args_list]
        assert isinstance(update, Update) and isinstance(delete, Delete)
        assert [4] in delete.compile().params.values()
        fence.assert_awaited_once()
    if changed == "pin":
        session.rollback.assert_awaited_once()
    assert session.commit.await_count == (2 if changed == "none" else 1)
