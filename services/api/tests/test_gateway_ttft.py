"""A gateway-routed job's calls to its own model become per-trial first-token delays:
each call goes to the one trial whose agent window holds it (ADR-0035)."""

from __future__ import annotations

import io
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
from ge_api.services.gateway_ttft import agent_windows, trial_ttft
from ge_cli_core.models.model_shapes import login_deployment_alias

T1 = UUID("00000000-0000-0000-0000-0000000000a1")
T2 = UUID("00000000-0000-0000-0000-0000000000a2")
JOB = UUID("00000000-0000-0000-0000-0000000000b1")
BASE = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    """A moment *seconds* after 10:00 UTC."""
    return BASE + timedelta(seconds=seconds)


def _phase(start: float, end: float) -> dict[str, str]:
    """A Harbor `TimingInfo` from *start* to *end* seconds, as the payload stores it."""
    return {"started_at": _at(start).isoformat(), "finished_at": _at(end).isoformat()}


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


def _trial(
    trial_id: UUID = T1, job_id: UUID = JOB, *, execution: dict[str, str] | None = None
) -> SimpleNamespace:
    """The selected trial metadata for the normalized SQL window input."""
    return SimpleNamespace(
        trial_id=trial_id, job_id=job_id, agent_execution=execution, step_results=None
    )


async def test_trial_timing_and_explicit_only_trials_reach_the_aggregate():
    """SQL receives inclusive bounds and trial identity even without a time window."""
    route = SimpleNamespace(job_id=JOB, model="agent-model", deployment_alias=None)
    result = SimpleNamespace(trial_id=T1, percentiles=[250.0, 475.0])
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Rows([route]),
                Rows([_trial(execution=_phase(0, 10)), _trial(T2)]),
                Rows([result]),
            ]
        )
    )
    assert await trial_ttft(session, {JOB}) == {T1: (250.0, 475.0)}
    params = session.execute.await_args.args[1]
    assert params == {
        "job_ids": [str(JOB)],
        "models": ["agent-model"],
        "span_jobs": [str(JOB), str(JOB)],
        "span_trials": [str(T1), str(T2)],
        "starts": [_at(0), None],
        "ends": [_at(10), None],
    }


async def test_a_call_under_the_routes_gateway_entry_counts():
    """Both a login and a self-hosted entry retain their paired model match."""
    login = UUID("817dec7b-266a-4235-b146-8ca159b42464")
    entries = [
        ("cheaperinference/m1", login_deployment_alias(login, "openai/m1")),
        ("acme/qwen3", "team-qwen3"),
    ]
    for model, entry in entries:
        route = SimpleNamespace(job_id=JOB, model=model, deployment_alias=entry)
        session: Any = SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    Rows([route]),
                    Rows([_trial(execution=_phase(0, 10))]),
                    Rows([]),
                ]
            )
        )
        assert await trial_ttft(session, {JOB}) == {}
        params = session.execute.await_args.args[1]
        assert set(zip(params["job_ids"], params["models"], strict=True)) == {
            (str(JOB), model),
            (str(JOB), entry),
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
        execute=AsyncMock(
            side_effect=[Rows(routes), Rows([_trial(), _trial(T2, other)]), Rows([])]
        )
    )
    assert await trial_ttft(session, {JOB, other}) == {}
    statement, params = session.execute.await_args.args
    assert set(zip(params["job_ids"], params["models"], strict=True)) == {
        (str(JOB), "primary"),
        (str(JOB), "entry"),
        (str(other), "other"),
    }
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "(job_id, model) IN (SELECT unnest(" in sql
    assert "PARTITION BY job_id, session" in sql
    assert "percentile_cont(" in sql


def test_ttft_migration_indexes_routed_pairs_and_queues_inserted_rows():
    """The concurrent index and both statement triggers use the shared score queue."""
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
    assert "AFTER UPDATE ON gateway_call_records" in sql
    assert "REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows" in sql
    assert "FROM old_score_rows EXCEPT SELECT" in sql
    assert "FROM new_score_rows EXCEPT SELECT" in sql
    assert (
        "object_name, job_id, model, key_kind, status, started_at, "
        "first_token_at, session, trial_id" in sql
    )
    assert "AFTER DELETE ON gateway_call_records" not in sql
