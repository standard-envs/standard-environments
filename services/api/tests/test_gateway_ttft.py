"""A gateway-routed job's calls to its own model become per-trial first-token delays:
each call goes to the one trial whose agent window holds it (ADR-0035)."""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from score_projection_support import array_binds
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import GatewayCallRecord
from ge_api.services.gateway_ttft import (
    GatewayCall,
    agent_windows,
    place_calls,
    trial_ttft,
)
from ge_cli_core.models.model_shapes import login_deployment_alias

T1 = UUID("00000000-0000-0000-0000-0000000000a1")
T2 = UUID("00000000-0000-0000-0000-0000000000a2")
JOB = UUID("00000000-0000-0000-0000-0000000000b1")
BASE = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    """A moment *seconds* after 10:00 UTC."""
    return BASE + timedelta(seconds=seconds)


def _call(seconds: float, ttft_ms: float | None = 500, **fields: str) -> GatewayCall:
    """A call started at *seconds*, its first token *ttft_ms* later, or none."""
    first = None if ttft_ms is None else _at(seconds) + timedelta(milliseconds=ttft_ms)
    return GatewayCall(_at(seconds), first, **fields)


def _phase(start: float, end: float) -> dict[str, str]:
    """A Harbor `TimingInfo` from *start* to *end* seconds, as the payload stores it."""
    return {"started_at": _at(start).isoformat(), "finished_at": _at(end).isoformat()}


def test_a_call_goes_to_the_trial_whose_window_holds_it_ends_included():
    """Calls at a window's first and last instant are its trial's; a call in no
    window, such as a verifier's after the agent, is no trial's."""
    windows = {T1: [(_at(0), _at(10))], T2: [(_at(20), _at(30))]}
    calls = [_call(0), _call(10), _call(25), _call(15), _call(40)]
    placed = place_calls(windows, calls)
    assert placed == {T1: [calls[0], calls[1]], T2: [calls[2]]}


def test_a_call_in_overlapping_windows_follows_its_sessions_other_calls():
    """Where two trials run at once, a call goes to the trial its session's calls
    outside the overlap sit in, and stays unplaced without such a session."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    own = _call(5, session="s1")
    shared = _call(15, session="s1")
    nobody = _call(16)
    other = _call(25, session="s2")
    placed = place_calls(windows, [own, shared, nobody, other])
    assert placed == {T1: [own, shared], T2: [other]}


def test_a_session_seen_in_two_trials_places_no_shared_call():
    """A session whose clear calls sit in both trials decides nothing."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    calls = [_call(5, session="s"), _call(15, session="s"), _call(25, session="s")]
    placed = place_calls(windows, calls)
    assert placed == {T1: [calls[0]], T2: [calls[2]]}


def test_an_untimed_anchor_places_a_sample_without_becoming_one():
    """An anchor outside the overlap establishes ownership and takes no sample slot."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    anchor = _call(5, None, session="s")
    sample = _call(15, session="s")
    unrelated = _call(7, None, session="other")
    assert place_calls(windows, [sample, unrelated, anchor]) == {T1: [sample]}


def test_an_untimed_conflict_prevents_assignment_of_an_overlapping_sample():
    """A second trial's anchor can invalidate ownership even without a first token."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    own = _call(5, session="s")
    shared = _call(15, session="s")
    anchor = _call(25, None, session="s")
    assert place_calls(windows, [own, shared, anchor]) == {T1: [own]}


def test_a_call_that_names_a_trial_goes_to_it():
    """A call carrying a trial id of the job is that trial's, even where another
    trial's window also holds it."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    named = _call(15, trial_id=str(T2).upper())
    assert place_calls(windows, [named]) == {T2: [named]}


def test_agent_windows_read_the_phase_else_each_agent_step():
    """The whole agent phase wins; without it each step that started an agent counts,
    and a skipped, malformed or unordered timing is no window."""
    assert agent_windows(_phase(0, 9), None) == [(_at(0), _at(9))]
    steps = [
        {"agent_execution": _phase(0, 5)},
        {"agent_execution": _phase(6, 7), "agent_skipped": True},
        {"agent_execution": _phase(9, 8)},
        {"agent_execution": _phase(10, 12)},
        "not a step",
    ]
    assert agent_windows(None, steps) == [(_at(0), _at(5)), (_at(10), _at(12))]
    naive = {"started_at": "2026-12-11T10:00:00", "finished_at": "2026-12-11T10:00:01"}
    assert agent_windows(naive, None) == [(_at(0), _at(1))]
    assert agent_windows("nope", "nope") == []


async def _stream(rows: list[SimpleNamespace]) -> AsyncIterator[SimpleNamespace]:
    """Yield records as a server-side cursor would."""
    for row in rows:
        yield row


def _reader(route: SimpleNamespace, calls: list[tuple[float, datetime | None]]) -> Any:
    """Supply the routed calls with one session and one trial window."""
    rows = [
        SimpleNamespace(
            job_id=str(JOB),
            started_at=_at(seconds),
            first_token_at=first,
            session="session",
            trial_id=None,
        )
        for seconds, first in calls
    ]
    window = SimpleNamespace(
        trial_id=T1, job_id=JOB, agent_execution=_phase(0, 10), step_results=None
    )
    return SimpleNamespace(
        execute=AsyncMock(side_effect=[Rows([route]), Rows([window])]),
        stream=AsyncMock(return_value=_stream(rows)),
    )


async def test_a_matching_call_with_no_first_token_adds_no_delay():
    """The selected job calls still need a first token to contribute a delay."""
    route = SimpleNamespace(job_id=JOB, model="agent-model", deployment_alias=None)
    session = _reader(
        route,
        [
            (1, _at(1.25)),
            (2, None),
        ],
    )
    assert await trial_ttft(session, {JOB}) == {T1: (250.0,)}
    calls_read = session.stream.await_args.args[0]
    assert (str(JOB),) in array_binds(calls_read)
    assert ("agent-model",) in array_binds(calls_read)


async def test_a_call_under_the_routes_gateway_entry_counts():
    """A login or self-hosted route's calls name its gateway entry, which need not
    derive from the route's model: 33 calls of 2 benchmark jobs did (2026-12-11)."""
    login = UUID("817dec7b-266a-4235-b146-8ca159b42464")
    entries = [
        ("cheaperinference/m1", login_deployment_alias(login, "openai/m1")),
        ("acme/qwen3", "team-qwen3"),
    ]
    for model, entry in entries:
        route = SimpleNamespace(job_id=JOB, model=model, deployment_alias=entry)
        session = _reader(route, [(1, _at(1.5))])
        assert await trial_ttft(session, {JOB}) == {T1: (500.0,)}
        calls_read = session.stream.await_args.args[0]
        assert set(
            next(values for values in array_binds(calls_read) if entry in values)
        ) == {
            model,
            entry,
        }


async def test_a_job_with_no_gateway_route_reads_no_call_record():
    """Jobs that did not run through the gateway stop at the route read."""
    session: Any = SimpleNamespace(execute=AsyncMock(return_value=Rows([])))
    assert await trial_ttft(session, {JOB}) == {}
    session.execute.assert_awaited_once()
    assert (JOB,) in array_binds(session.execute.await_args.args[0])


async def test_call_read_binds_exact_job_model_pairs_for_a_generic_plan():
    """Each model or alias belongs to its own job; the partial predicate is fixed."""
    other = UUID("00000000-0000-0000-0000-0000000000b2")
    routes = [
        SimpleNamespace(job_id=JOB, model="primary", deployment_alias="entry"),
        SimpleNamespace(job_id=other, model="other", deployment_alias=None),
    ]
    session: Any = SimpleNamespace(
        execute=AsyncMock(side_effect=[Rows(routes), Rows([])]),
        stream=AsyncMock(return_value=_stream([])),
    )
    assert await trial_ttft(session, {JOB, other}) == {}
    statement = session.stream.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
    )
    assert len(statement.params) == 2
    job_ids, models = statement.params.values()
    assert set(zip(job_ids, models, strict=True)) == {
        (str(JOB), "primary"),
        (str(JOB), "entry"),
        (str(other), "other"),
    }
    assert str(statement).count("unnest(") == 2
    assert (
        "PARTITION BY gateway_call_records.job_id, gateway_call_records.session"
        in str(statement)
    )


def test_ttft_migration_indexes_routed_pairs_and_queues_inserted_rows():
    """The partial index is concurrent and the insert uses the shared score queue."""
    indexes = {
        str(idx.name): idx
        for idx in cast(sa.Table, GatewayCallRecord.__table__).indexes
    }
    index = indexes["ix_gateway_call_records_ttft"]
    assert [column.name for column in index.columns] == ["job_id", "model"]

    api = Path(__file__).resolve().parents[1]
    output = io.StringIO()
    migration = run_path(
        str(api / "migrations" / "versions" / "20261212_gateway_call_ttft.py")
    )
    context = MigrationContext.configure(
        dialect=postgresql.dialect(),
        opts={"as_sql": True, "output_buffer": output},
    )
    with Operations.context(context):
        migration["upgrade"]()
    sql = output.getvalue()
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_gateway_call_records_ttft" in sql
    assert str(index.dialect_options["postgresql"]["where"]) in sql
    assert "AFTER INSERT ON gateway_call_records" in sql
    assert "REFERENCING NEW TABLE AS new_score_rows" in sql
    assert "FOR EACH STATEMENT EXECUTE FUNCTION queue_score_refresh(" in sql
