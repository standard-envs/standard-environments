"""Whole public Run scores answers and the access changes that invalidate them."""

from collections.abc import Collection
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from custom_benchmarks_unit_support import OWNER, Result, benchmark
from fastapi import HTTPException
from test_custom_benchmark_run_scores import header, round_read

from ge_api.services import custom_benchmark_run_scores as scores
from ge_api.services import stored_leaderboard
from ge_core.ports.identity import Principal


async def test_losing_an_ungraded_trial_withdraws_the_whole_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A counted private version is allowed until its ungraded trial becomes private."""
    live = benchmark(visibility="public")
    run, failed, old, current, ungraded = (uuid4() for _ in range(5))
    graded = [uuid4() for _ in range(4)]
    saved = header(
        live,
        page_trial_ids=[*graded, ungraded],
        trial_ids=graded,
        task_ids=[old, current],
        run_group_ids=[run, failed],
        named_run_group_ids=[run],
        unattributed_failures=[{"group_id": str(failed), "failed_trials": 2}],
    )
    private: set[UUID] = set()

    async def authorize(
        session: object, principal: Principal, trials: frozenset[UUID]
    ) -> None:
        """The owner retains access to the private trial."""
        if (
            trials & private
            and principal.user_id != OWNER.user_id
            and not principal.is_admin
        ):
            raise HTTPException(404)

    async def sees_tasks(
        session: object, principal: Principal, tasks: Collection[UUID]
    ) -> bool:
        """The old version is invisible outside its trial."""
        return old not in tasks

    monkeypatch.setattr(stored_leaderboard, "authorize_trial_set", authorize)
    monkeypatch.setattr(stored_leaderboard, "viewer_sees_every_task", sees_tasks)
    monkeypatch.setattr(
        stored_leaderboard, "viewer_sees_no_extra_run", AsyncMock(return_value=True)
    )
    session = AsyncMock()
    session.get.return_value = saved
    session.scalars.side_effect = [[old], [run, failed], [], [old], [run, failed], []]
    session.scalar.return_value = None
    row = SimpleNamespace(
        total=1,
        ranked_ids=[run],
        unattributed_failures=saved.unattributed_failures,
        payloads=[round_read(run).model_dump(mode="json")],
    )
    session.execute.side_effect = [
        Result([row]),
        Result([(old, True, True)]),
        Result([row]),
        Result([(old, True, True)]),
    ]
    allowed = await scores.public_rounds_answer(session, live)
    assert allowed is not None
    held, answer = allowed
    assert held.generation == 17
    assert answer["items"][0]["score"] == 0.5
    assert answer["scores_updating"] and answer["scores_stale"]
    assert answer["unattributed_failures"] == [
        {"group_id": str(failed), "failed_trials": 2}
    ]
    assert set(answer) == {
        "items",
        "total",
        "limit",
        "offset",
        "benchmark_id",
        "scores_updating",
        "scores_stale",
        "unattributed_failures",
    }
    private.add(ungraded)
    assert await scores.public_rounds_answer(session, live) is None


async def test_whole_page_cannot_omit_a_ranked_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing aggregate item is fine in a REST window but invalid for a grant."""
    live, group = benchmark(visibility="public"), uuid4()
    held = scores.HeldRounds.capture(header(live))
    row = SimpleNamespace(
        total=2,
        ranked_ids=[group],
        unattributed_failures=[],
        payloads=[round_read(group).model_dump(mode="json")],
    )
    session = AsyncMock()
    session.execute.return_value = Result([row])
    monkeypatch.setattr(
        scores, "_stored_rounds_flags", AsyncMock(return_value=(False, False))
    )
    window = await scores.stored_rounds_page(
        session, held, principal=OWNER, limit=1, offset=0
    )
    assert window is not None and len(window.rows) == 1 and window.total == 2
    assert (
        await scores.stored_rounds_page(
            session, held, principal=OWNER, limit=None, offset=0
        )
        is None
    )


async def test_empty_grant_expires_on_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ranked rows still give a page while the benchmark remains live."""
    live = benchmark(visibility="public")
    saved = header(live)
    session = AsyncMock()
    session.get.return_value = saved
    monkeypatch.setattr(
        scores, "viewer_may_read_stored_page", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        scores, "_stored_rounds_flags", AsyncMock(return_value=(False, False))
    )
    session.execute.return_value = Result(
        [
            SimpleNamespace(
                total=0, ranked_ids=None, payloads=None, unattributed_failures=[]
            )
        ]
    )
    result = await scores.public_rounds_answer(session, live)
    assert result is not None
    _, page = result
    assert (page["items"], page["total"], page["limit"], page["offset"]) == (
        [],
        0,
        1,
        0,
    )
    live.archived_at = saved.computed_at
    assert await scores.public_rounds_answer(session, live) is None


def test_withdrawal_rows_survive_source_deletion_and_reissued_asks_get_new_tokens() -> (
    None
):
    """Settlement must not lock parents or reuse the token of a removed ask."""
    from ge_api.db.base import Base

    tables = Base.metadata.tables
    keys = {
        "public_benchmark_rounds": ["benchmark_id"],
        "public_benchmark_round_asks": ["benchmark_id"],
        "public_benchmark_round_watches": ["benchmark_id", "kind", "source_id"],
        "public_benchmark_round_pending": ["txid", "kind", "source_id"],
    }
    for name, columns in keys.items():
        assert name in tables
        assert list(tables[name].primary_key.columns.keys()) == columns
        assert not tables[name].foreign_keys
    sequence = tables["public_benchmark_round_asks"].c.request_seq.identity
    assert sequence is not None and sequence.cycle is False


def test_private_trial_change_targets_its_watching_benchmark() -> None:
    """Run the migration's old/new comparison and direct/watch lookup on plain rows."""
    from pathlib import Path
    from runpy import run_path

    import sqlglot
    from sqlglot import exp
    from sqlglot.executor import execute

    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261230_public_benchmark_rounds.py"
    )
    migration = run_path(str(path))
    capture = migration["_capture"]("trials")
    update = capture.split("TG_OP = 'UPDATE' THEN")[1].split(";")[0]
    insert = sqlglot.parse_one(update, read="postgres")
    delta = insert.find(exp.Union)
    edges = insert.find(exp.Values)
    assert delta is not None and edges is not None
    trial, job = str(uuid4()), str(uuid4())
    old = {
        "trial_id": trial,
        "job_id": job,
        "task_id": str(uuid4()),
        "task_digest": "sha256:" + "a" * 64,
        "owner_only": False,
        "grade_status": "incomplete",
    }
    changed = execute(
        delta, tables={"removed": [old], "inserted": [old | {"owner_only": True}]}
    )
    assert len(changed.rows) == 2
    pending = [
        {"kind": key.this, "source_id": row[column.name]}
        for values in edges.expressions
        for key, column in [values.expressions]
        for row in (
            dict(zip(changed.columns, data, strict=True)) for data in changed.rows
        )
    ]
    settlement = sqlglot.parse_one(
        migration["_WITHDRAW"].split(";")[-2], read="postgres"
    )
    targets = settlement.find(exp.Union)
    assert targets is not None
    # Execute the arms separately. SQLGlot can lose matches when both read changed.
    pending.append({"kind": "direct", "source_id": "direct-benchmark"})
    watches = [
        {"kind": "trial", "source_id": trial, "benchmark_id": "watched"},
        {"kind": "task", "source_id": trial, "benchmark_id": "other"},
    ]
    direct, watched = targets.this.this, targets.this.expression
    direct_rows = execute(direct, tables={"changed": pending})
    matched = execute(
        watched,
        tables={
            "changed": pending,
            "public_benchmark_round_watches": watches,
        },
    )
    assert direct_rows.rows == [("direct-benchmark",)]
    assert set(matched.rows) == {("watched",)}


async def test_an_object_cannot_replace_the_public_failure_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed failure container cannot stand for an empty list."""
    live = benchmark(visibility="public")
    held = scores.HeldRounds.capture(header(live))
    session = AsyncMock()
    row = SimpleNamespace(
        total=0, ranked_ids=None, payloads=None, unattributed_failures={}
    )
    session.execute.return_value = Result([row])
    monkeypatch.setattr(
        scores, "_stored_rounds_flags", AsyncMock(return_value=(False, False))
    )
    assert (
        await scores.stored_rounds_page(
            session, held, principal=OWNER, limit=None, offset=0
        )
        is None
    )
