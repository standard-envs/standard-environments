"""Run scores registration, publication and retirement with isolated sessions."""

from contextlib import nullcontext
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Session, benchmark
from test_custom_benchmark_run_scores import AT, header

from ge_api.db.tables import CustomBenchmark, PublicBenchmarkRounds
from ge_api.services import custom_benchmark_run_scores as scores
from ge_api.services import public_benchmark_rounds as worker
from ge_api.services.task_keys import SIGNED_IN_KEY

_REQUEST = (41, True, 17, AT)


class _Writer(Session):
    """Keep the affected tables and the typed endpoints of a watch change."""

    def __init__(self, current: tuple[Any, ...] | None) -> None:
        """Supply the current request after the transaction and lock statements."""
        super().__init__()
        self.current = current
        self.deleted: set[str] = set()
        self.renewed = False
        self.registered: set[worker.Watch] = set()

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Read the lock result or request, or apply a publication change."""
        if isinstance(statement, sa.Delete):
            assert isinstance(statement.table, sa.Table)
            self.deleted.add(statement.table.name)
        elif isinstance(statement, sa.Update):
            assert isinstance(statement.table, sa.Table)
            self.renewed = statement.table.name == "public_benchmark_round_asks"
        elif isinstance(statement, sa.Insert):
            assert statement.select is not None
            _, kinds, sources = statement.select.selected_columns
            self.registered.update(
                zip(
                    kinds.clauses.clauses[0].value,
                    sources.clauses.clauses[0].value,
                    strict=True,
                )
            )
        elif isinstance(statement, sa.Select) and len(statement.selected_columns) > 1:
            return Result([self.current] if self.current else [])
        return Result()


async def _serve(
    monkeypatch: pytest.MonkeyPatch,
    writer: _Writer,
    *,
    seen: set[worker.Watch],
    inputs: set[worker.Watch],
    allowed: bool = True,
    request: tuple[Any, ...] = _REQUEST,
) -> None:
    """Read one snapshot with a checked empty page or a refused trial set."""
    live = benchmark(visibility="public")
    held = scores.HeldRounds.capture(header(live))
    reader = Session(
        executes=[[], [request], seen, inputs],
        gets={(CustomBenchmark, live.benchmark_id): live},
    )
    checked = AsyncMock(
        return_value=(
            held,
            scores.CustomBenchmarkRounds([], 0, []).page(live.benchmark_id, None, 0),
        )
        if allowed
        else "rounds_viewer"
    )
    monkeypatch.setattr(scores, "checked_stored_rounds", checked)
    factory = MagicMock()
    factory.begin.side_effect = [nullcontext(reader), nullcontext(writer)]
    await worker._serve_rounds(factory, live.benchmark_id)
    if inputs - seen or not request[1] or request[2] is None:
        checked.assert_not_awaited()


async def test_new_sources_renew_the_request_before_answering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding a trial and a family keeps old watches until the next snapshot."""
    old, retained = ("task", uuid4()), ("group", uuid4())
    new = {("trial", uuid4()), ("family", uuid4())}
    writer = _Writer(_REQUEST)
    await _serve(monkeypatch, writer, seen={old, retained}, inputs=new | {retained})
    assert writer.registered == new
    assert writer.renewed and not writer.deleted and not writer.added


async def test_denied_trial_stays_watched_then_empty_page_is_granted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal withdraws the answer, and a later successful check grants zero rows."""
    watches = {("trial", uuid4())}
    denied = _Writer(_REQUEST)
    await _serve(monkeypatch, denied, seen=watches, inputs=watches, allowed=False)
    assert denied.deleted == {"public_benchmark_rounds", "public_benchmark_round_asks"}
    assert not denied.added and not denied.renewed
    retry = (42, True, 17, AT)
    allowed = _Writer(retry)
    await _serve(monkeypatch, allowed, seen=watches, inputs=watches, request=retry)
    (grant,) = allowed.added
    assert isinstance(grant, PublicBenchmarkRounds)
    assert grant.key == SIGNED_IN_KEY
    assert (grant.generation, grant.computed_at, grant.request_seq) == (17, AT, 42)
    assert grant.answer["benchmark_id"] == str(grant.benchmark_id)
    assert grant.answer["items"] == [] and grant.answer["total"] == 0
    assert allowed.deleted == denied.deleted


@pytest.mark.parametrize("current", [None, (42, True, 17, AT)])
@pytest.mark.parametrize("expanding", [False, True])
async def test_a_competing_worker_or_new_request_wins(
    monkeypatch: pytest.MonkeyPatch, current: tuple[Any, ...] | None, expanding: bool
) -> None:
    """A stale pass cannot register, acknowledge, revoke or grant."""
    writer = _Writer(current)
    inputs = {("job", uuid4())}
    await _serve(
        monkeypatch, writer, seen=set() if expanding else inputs, inputs=inputs
    )
    assert not writer.registered and not writer.renewed
    assert not writer.deleted and not writer.added


@pytest.mark.parametrize(
    "current",
    [
        (41, True, 18, AT),
        (41, True, 17, AT + timedelta(seconds=1)),
        (41, False, 17, AT),
    ],
)
async def test_publication_requires_the_held_generation_time_and_live_scope(
    monkeypatch: pytest.MonkeyPatch, current: tuple[Any, ...]
) -> None:
    """Even an unchanged token cannot grant a different header or a closed page."""
    writer = _Writer(current)
    with pytest.raises(RuntimeError, match="header or scope"):
        await _serve(monkeypatch, writer, seen=set(), inputs=set())
    assert not writer.deleted and not writer.added


async def test_deletion_retires_the_watches(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deleted benchmark leaves neither a standing grant nor watch debt."""
    deleted = (44, None, None, None)
    writer = _Writer(deleted)
    await _serve(
        monkeypatch, writer, seen={("user", uuid4())}, inputs=set(), request=deleted
    )
    assert writer.deleted == {
        "public_benchmark_rounds",
        "public_benchmark_round_watches",
        "public_benchmark_round_asks",
    }
    assert not writer.added


async def test_a_failed_read_does_not_starve_another_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Back off on a failed request after making progress on its neighbor."""
    broken, other = uuid4(), uuid4()
    factory = MagicMock(return_value=nullcontext(Session(scalars=[[broken, other]])))
    completed = []

    async def serve(_factory: object, benchmark_id: Any) -> None:
        """Fail one benchmark and let the other complete."""
        if benchmark_id == broken:
            raise RuntimeError("read failed")
        completed.append(benchmark_id)

    monkeypatch.setattr(worker, "_serve_rounds", serve)
    assert await worker.drain_public_round_asks(factory) == (True, True)
    assert completed == [other]
