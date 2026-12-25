"""Terminal processing retains gateway spend and recovers missing results."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from judge_gateway_stubs import KeyMinter, _job, _launchable, _route, _service
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import BooleanClauseList

import ge_worker.service as worker_service
from ge_api.db.tables import Job, JobGatewayRoute, PluginRunGatewayRoute
from ge_core.models.credential import CredentialRole
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayRoute, GatewayUsage
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_worker.service import JobService


class Meter(KeyMinter):
    """A gateway whose spend log answers each minted key with that key's own spend."""

    def __init__(self, spend: dict[str, float], *, fails: bool = False) -> None:
        """Log *spend* by token id; every read raises when *fails*."""
        super().__init__()
        self.spend = spend
        self.fails = fails
        self.read: list[GatewayRoute] = []

    async def usage(self, route: GatewayRoute) -> GatewayUsage | None:
        """Record *route*'s read and answer with the spend logged on its token."""
        self.read.append(route)
        if self.fails:
            raise OSError("spend log unavailable")
        assert route.token_id is not None
        return GatewayUsage(
            requests=2,
            prompt_tokens=40,
            completion_tokens=8,
            spend_usd=self.spend[route.token_id],
        )


def _judge_lookup(route: PluginRunGatewayRoute | None = None) -> SimpleNamespace:
    """A session whose own-key judge route lookup answers *route*."""
    return SimpleNamespace(get=AsyncMock(return_value=route))


async def test_ingest_reads_the_judge_spend_on_the_judge_only_key() -> None:
    """The judge's usage is its own key's, never the agent key it was split from."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({f"token-{job_id}": 1.5, f"token-{judge_id}": 0.25})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    session = _judge_lookup()

    agent, usage = await _service(gateway)._terminal_usage(session, _job(route))

    assert agent is not None and agent.spend_usd == 1.5
    assert usage is not None and usage.spend_usd == 0.25
    assert {r.key_alias for r in gateway.read} == {
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    }
    session.get.assert_not_awaited()


async def test_ingest_reads_an_own_key_judges_spend_on_its_route_key() -> None:
    """A judge spending a saved API key is read through its own judge route."""
    job_id = uuid4()
    own_id = uuid4()
    gateway = Meter({f"token-{job_id}": 1.5, "token-own": 0.4})
    own = PluginRunGatewayRoute(
        run_id=job_id,
        role=JUDGE_ROLE,
        route_id=own_id,
        gateway_id=gateway.gateway_id,
        key_alias=f"ge-job-{own_id}",
        secret_ref=gateway.secret_ref(own_id),
        token_id="token-own",
    )
    session = _judge_lookup(own)
    job = _job(_route(gateway, job_id, judge_key=False), judge_binding=uuid4())

    agent, usage = await _service(gateway)._terminal_usage(session, job)

    assert agent is not None and agent.spend_usd == 1.5
    assert usage is not None and usage.spend_usd == 0.4
    assert {r.key_alias for r in gateway.read} == {
        f"ge-job-{job_id}",
        f"ge-job-{own_id}",
    }
    job.credential_for.assert_called_once_with(CredentialRole.JUDGE)
    session.get.assert_awaited_once_with(PluginRunGatewayRoute, (job_id, JUDGE_ROLE))


async def test_failed_gateway_reads_yield_no_terminal_readings() -> None:
    """A failure on each metering route leaves both amounts unavailable."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({}, fails=True)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")

    assert await _service(gateway)._terminal_usage(_judge_lookup(), _job(route)) == (
        None,
        None,
    )
    assert {item.key_alias for item in gateway.read} == {
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    }


def _terminal_case(
    gateway: Meter,
    route: JobGatewayRoute,
    *,
    status: RunStatus,
    missing_result: bool = False,
) -> tuple[Any, SimpleNamespace, SimpleNamespace, RunHandle]:
    """Build worker stubs for testing terminalization around a mocked ingest."""
    job = _launchable(_job(route))
    job.terminalization_attempts = 0
    job.max_attempts = 3
    job.output_dir = None
    service = _service(gateway)
    service._services.storage = None
    service._services.settings.bundle_root = None
    service._model_catalogs = None
    service._credential_provenance = AsyncMock(return_value=(None, str, None))
    service._live_preview_scrubber = AsyncMock(return_value=str)
    collect = AsyncMock(
        return_value={}, side_effect=FileNotFoundError if missing_result else None
    )
    service._runner_for = Mock(return_value=SimpleNamespace(collect=collect))
    handle = RunHandle(job_id=job.job_id, status=status)
    service._promote_graded_agent_errors = AsyncMock(return_value=handle)
    service._reconcile_model_usage = AsyncMock()
    service._demote_failed_attempts = AsyncMock(return_value=handle)
    service._reconcile_terminal_previews = AsyncMock()
    service._record_provider_metadata = AsyncMock()
    service._record_retained_evidence_digests = AsyncMock()
    service._record_terminal_failure = AsyncMock(return_value=handle)
    service._cleanup_and_ack_terminal = AsyncMock(return_value=handle)
    service._relock_owned = AsyncMock(return_value=job)
    service._retry_after_terminal_error = AsyncMock(
        side_effect=AssertionError("metering failure aborted ingest")
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    return service, job, session, handle


@pytest.mark.parametrize("marker", ["_ge_timeout_zero", "_ge_budget_zero"])
async def test_a_complete_job_promotes_on_either_scored_zero_marker(
    monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    """A graded job can finish with a synthetic zero from any budget limit."""
    gateway = Meter({})
    job_id = uuid4()
    job = _launchable(_job(_route(gateway, job_id)))
    failed = RunHandle(job_id=job_id, status=RunStatus.FAILED, error="no reward")

    async def find_counted_job(statement: Any) -> Any:
        """Return the job if the worker's query considers its only zero marker."""
        other = (
            "_ge_budget_zero" if marker == "_ge_timeout_zero" else "_ge_timeout_zero"
        )
        alternatives = [
            {
                frozenset(clause.compile(dialect=postgresql.dialect()).params.values())
                for clause in node.clauses
            }
            for node in visitors.iterate(statement)
            if isinstance(node, BooleanClauseList) and node.operator is operators.or_
        ]
        assert {frozenset({marker}), frozenset({other})} in alternatives
        return job_id

    session: Any = SimpleNamespace(scalar=AsyncMock(side_effect=find_counted_job))
    monkeypatch.setattr(
        worker_service, "jobs_with_every_attempt_failed", AsyncMock(return_value=set())
    )

    promoted = await _service(gateway)._promote_graded_agent_errors(
        session, job, failed
    )

    assert promoted.status == RunStatus.SUCCEEDED
    assert promoted.error is None


async def test_a_failed_judge_spend_read_still_lets_ingest_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal ingest keeps the agent's usage when the judge spend read fails."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({f"token-{job_id}": 0.25})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED
    )
    ingest = AsyncMock()
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    ingest.assert_awaited_once()
    assert ingest.await_args is not None
    assert ingest.await_args.kwargs["gateway_usage"].spend_usd == 0.25
    assert ingest.await_args.kwargs["judge_usage"] is None
    assert {r.key_alias for r in gateway.read} == {
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    }


@pytest.mark.parametrize(
    ("config", "own_task"),
    [({"start_sh": {"args": []}}, True), ({"agents": [{"name": "codex"}]}, False)],
    ids=["start-sh", "ordinary"],
)
async def test_only_a_start_sh_run_names_its_own_task_to_ingest(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], own_task: bool
) -> None:
    """Its launcher ran a changed copy, so the digest finds no task for its trial."""
    gateway = Meter({})
    route = _route(gateway, uuid4(), judge_key=False)
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED
    )
    monkeypatch.setattr(gateway, "usage", AsyncMock(return_value=None))
    job.harbor_job_config = config
    job.task_id = uuid4()
    ingest = AsyncMock()
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    await service._finish_terminal(session, job, handle, handle)

    assert ingest.await_args is not None
    sent = ingest.await_args.kwargs
    assert sent["slot_task_id"] == (job.task_id if own_task else None)
    assert sent["resolve_task_by_digest"] is not own_task


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED])
@pytest.mark.parametrize(
    ("agent", "judge"),
    [(0.25, 0.07), (0.25, None), (None, 0.07), (0.0, None)],
    ids=["both", "agent", "judge", "metered-zero"],
)
async def test_a_terminal_job_missing_its_result_keeps_agent_and_judge_spend(
    monkeypatch: pytest.MonkeyPatch,
    status: RunStatus,
    agent: float | None,
    judge: float | None,
) -> None:
    """Check the emitted cost upsert for a missing aggregate without a database."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter(
        {
            f"token-{key}": cost
            for key, cost in [(job_id, agent), (judge_id, judge)]
            if cost is not None
        }
    )
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=status, missing_result=True
    )
    ingest = AsyncMock()
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    ingest.assert_not_awaited()
    session.execute.assert_awaited_once()
    assert session.commit.await_count == 2
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert statement.params["job_id"] == job_id
    sql = str(statement)
    assert "ON CONFLICT (job_id) DO UPDATE" in sql
    assert "harbor_payload =" not in sql
    for column, cost in [("cost_usd", agent), ("judge_cost_usd", judge)]:
        monotonic = f"greatest(jobs.{column}, excluded.{column})"
        if cost is None:
            assert column not in statement.params
            assert monotonic not in sql
        else:
            assert statement.params[column] == cost
            assert monotonic in sql
    if agent is None:
        assert "cost_measurement_source" not in statement.params
        assert "cost_measurement_source =" not in sql
    else:
        assert (
            statement.params["cost_measurement_source"]
            is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
        )
        assert "jobs.cost_usd IS NULL OR excluded.cost_usd >= jobs.cost_usd" in sql
        assert (
            "THEN excluded.cost_measurement_source ELSE jobs.cost_measurement_source"
            in sql
        )


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED])
@pytest.mark.parametrize(
    "usage", [None, GatewayUsage(0, 0, 0, 0.0)], ids=["missing", "zero-requests"]
)
async def test_a_terminal_job_missing_result_and_usage_writes_no_spend_row(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, usage: GatewayUsage | None
) -> None:
    """Without a metered request, a missing result leaves no Job row."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({})
    read_usage = AsyncMock(return_value=usage)
    monkeypatch.setattr(gateway, "usage", read_usage)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=status, missing_result=True
    )
    ingest = AsyncMock()
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    assert read_usage.await_count == 2
    ingest.assert_not_awaited()
    session.execute.assert_not_awaited()
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("missing_at", "usage", "rollbacks"),
    [
        ("collection", None, 0),
        ("collection", GatewayUsage(2, 30, 6, 0.25), 1),
        ("ingest", None, 1),
    ],
    ids=["unmetered-collection", "metered-collection", "partial-ingest"],
)
async def test_resultless_cancellation_rolls_back_only_when_needed(
    monkeypatch: pytest.MonkeyPatch,
    missing_at: str,
    usage: GatewayUsage | None,
    rollbacks: int,
) -> None:
    """Keep the owned transaction until partial ingest or metering needs rollback."""
    job_id = uuid4()
    gateway = Meter({})
    monkeypatch.setattr(gateway, "usage", AsyncMock(return_value=usage))
    route = _route(gateway, job_id, judge_key=False)
    service, job, session, handle = _terminal_case(
        gateway,
        route,
        status=RunStatus.CANCELLED,
        missing_result=missing_at == "collection",
    )
    ingest = AsyncMock(side_effect=FileNotFoundError("missing ingest file"))
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    assert ingest.await_count == (1 if missing_at == "ingest" else 0)
    assert session.rollback.await_count == rollbacks


@pytest.mark.parametrize("exhausted", [False, True], ids=["retry", "exhausted"])
async def test_a_missing_success_result_remembers_spend_across_retries(
    exhausted: bool,
) -> None:
    """Retain spend from an early read where the final attempt may read none."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({f"token-{job_id}": 0.25, f"token-{judge_id}": 0.07})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED, missing_result=True
    )
    job.terminalization_attempts = job.max_attempts - 1 if exhausted else 0
    job.failure_reason = None
    job.retry_of_trial_id = None
    job.source_agent_job_id = None
    session.rollback = AsyncMock()
    service._relock_owned = AsyncMock(return_value=job)
    service._retry_after_terminal_error = (
        JobService._retry_after_terminal_error.__get__(service)
    )
    service._commit_serving_providers = AsyncMock()
    runner = service._runner_for(job)
    if exhausted:
        session.get.return_value = Job(
            job_id=job_id,
            harbor_payload={"_ge_terminal_spend_only": True},
            cost_usd=0.25,
        )
        # The final agent read fails after an earlier retry recorded its spend.
        gateway.spend.pop(f"token-{job_id}")

    async def cleanup_before_ack(_: object) -> SimpleNamespace:
        """Spend is committed in the owned terminal transaction before cleanup."""
        session.execute.assert_awaited_once()
        session.commit.assert_awaited_once()
        return SimpleNamespace(complete=True)

    service._discard_run_secrets = AsyncMock(side_effect=cleanup_before_ack)
    service._ack_terminal = AsyncMock()
    service._discard_run_output = AsyncMock()

    outcome = await service._finish_terminal(session, job, handle, handle)

    session.rollback.assert_awaited_once()
    service._relock_owned.assert_awaited_once_with(session, job_id, job.workflow_run_id)
    runner.collect.assert_awaited_once_with(handle)
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert statement.params["harbor_payload"] == {"_ge_terminal_spend_only": True}
    assert statement.params["judge_cost_usd"] == 0.07
    if exhausted:
        assert outcome.status is RunStatus.FAILED
        assert "cost_usd" not in statement.params
        service._ack_terminal.assert_awaited_once_with(
            session, job, status=RunStatus.FAILED
        )
    else:
        assert outcome.status is RunStatus.RUNNING
        assert statement.params["cost_usd"] == 0.25
        session.commit.assert_awaited_once()
        service._discard_run_secrets.assert_not_awaited()
        service._ack_terminal.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["collect", "ingest", "bookkeeping", "digests", "commit"]
)
async def test_a_failed_terminal_retry_commits_spend_before_cleanup(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Persist both sampled costs when terminal result processing exhausts retries."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({f"token-{job_id}": 0.25, f"token-{judge_id}": 0.07})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED
    )
    job.terminalization_attempts = job.max_attempts - 1
    job.failure_reason = None
    job.retry_of_trial_id = None
    job.source_agent_job_id = None
    service._retry_after_terminal_error = (
        JobService._retry_after_terminal_error.__get__(service)
    )
    runner = service._runner_for(job)
    ingest = AsyncMock()
    failing_call = {
        "collect": runner.collect,
        "ingest": ingest,
        "bookkeeping": service._reconcile_model_usage,
        "digests": service._record_retained_evidence_digests,
        "commit": session.commit,
    }[failure]
    error = RuntimeError(f"{failure} failed")
    failing_call.side_effect = [error, None] if failure == "commit" else error
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    async def cleanup(_: object) -> SimpleNamespace:
        """Check persistence precedes secret cleanup and terminal acknowledgement."""
        session.rollback.assert_awaited_once()
        service._relock_owned.assert_awaited_once_with(
            session, job_id, job.workflow_run_id
        )
        session.execute.assert_awaited_once()
        assert session.commit.await_count == (2 if failure == "commit" else 1)
        return SimpleNamespace(complete=True)

    service._discard_run_secrets = AsyncMock(side_effect=cleanup)
    service._ack_terminal = AsyncMock()
    service._discard_run_output = AsyncMock()

    outcome = await service._finish_terminal(session, job, handle, handle)

    assert failing_call.await_count == (2 if failure == "commit" else 1)
    assert outcome.status is RunStatus.FAILED
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert statement.params["harbor_payload"] == {"_ge_terminal_spend_only": True}
    assert statement.params["cost_usd"] == 0.25
    assert statement.params["judge_cost_usd"] == 0.07
    service._ack_terminal.assert_awaited_once_with(
        session, job, status=RunStatus.FAILED
    )


@pytest.mark.parametrize(
    ("agent_spend", "judge_spend", "spend_write_fails"),
    [(0.25, 0.07, False), (0.25, 0.07, True), (0.0, 0.0, False)],
    ids=["saved", "schema-error", "metered-zero"],
)
async def test_schema_restart_attempts_sampled_spend_before_restarting(
    monkeypatch: pytest.MonkeyPatch,
    agent_spend: float,
    judge_spend: float,
    spend_write_fails: bool,
) -> None:
    """A failed spend write rolls back its savepoint while restart still proceeds."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({f"token-{job_id}": agent_spend, f"token-{judge_id}": judge_spend})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED
    )
    service._retry_after_terminal_error = (
        JobService._retry_after_terminal_error.__get__(service)
    )
    service._sessionmaker = object()
    service._reconcile_model_usage.side_effect = sa.exc.ProgrammingError(
        "write model usage", {}, RuntimeError("schema error")
    )
    events: list[str] = []

    @asynccontextmanager
    async def savepoint() -> AsyncIterator[None]:
        """Record whether the attempted spend write commits its savepoint."""
        events.append("savepoint")
        try:
            yield
        except sa.exc.SQLAlchemyError:
            events.append("rollback spend")
            raise
        else:
            events.append("keep spend")

    async def execute(statement: Any) -> None:
        """Check both metered amounts at the SQL bind, then simulate a schema fault."""
        values = statement.compile(dialect=postgresql.dialect()).params
        assert values["job_id"] == job_id
        assert values["cost_usd"] == agent_spend
        assert (
            values["cost_measurement_source"]
            is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
        )
        assert values["judge_cost_usd"] == judge_spend
        events.append("write spend")
        if spend_write_fails:
            raise sa.exc.ProgrammingError(
                "write spend", {}, RuntimeError("schema error")
            )

    session.begin_nested = savepoint
    session.execute.side_effect = execute
    session.rollback.side_effect = lambda: events.append("rollback ingest")
    service._relock_owned.side_effect = lambda *_: events.append("relock") or job
    session.commit.side_effect = lambda: events.append("commit failure marker")
    check_schema = AsyncMock(side_effect=lambda _: events.append("check schema"))
    monkeypatch.setattr(worker_service, "assert_database_schema_current", check_schema)
    monkeypatch.setattr(worker_service, "ingest_job_result", AsyncMock())
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    with pytest.raises(worker_service.WorkerRestartRequired):
        await service._finish_terminal(session, job, handle, handle)

    assert events == [
        "rollback ingest",
        "relock",
        "savepoint",
        "write spend",
        "rollback spend" if spend_write_fails else "keep spend",
        "commit failure marker",
        "check schema",
    ]
    service._relock_owned.assert_awaited_once_with(session, job_id, job.workflow_run_id)
    check_schema.assert_awaited_once_with(service._sessionmaker)
    assert job.terminalization_attempts == 1
    service._cleanup_and_ack_terminal.assert_not_awaited()


async def test_terminal_commit_rechecks_result_when_acknowledgement_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A committed result reaches cleanup even when the commit call raised."""
    job_id = uuid4()
    gateway = Meter({f"token-{job_id}": 0.25})
    route = _route(gateway, job_id, judge_key=False)
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED
    )
    job.terminalization_attempts = job.max_attempts - 1
    service._retry_after_terminal_error = (
        JobService._retry_after_terminal_error.__get__(service)
    )
    committed = False

    async def commit() -> None:
        """The transaction was applied before its connection failed."""
        nonlocal committed
        committed = True
        raise ConnectionError("commit acknowledgement lost")

    async def get(table: object, *_args: object, **_kwargs: object) -> Job | None:
        """Before commit there is no result; after relock it is readable."""
        if table is Job and committed:
            return Job(job_id=job_id, harbor_payload={"n_total_trials": 1})
        return None

    session.commit.side_effect = commit
    session.get.side_effect = get
    monkeypatch.setattr(worker_service, "ingest_job_result", AsyncMock())
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    assert job.terminalization_attempts == job.max_attempts - 1
    session.rollback.assert_awaited_once()
    service._relock_owned.assert_awaited_once_with(session, job_id, job.workflow_run_id)
    service._cleanup_and_ack_terminal.assert_awaited_once_with(
        session, job, handle, ingested=None
    )
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED])
async def test_resultless_spend_survives_later_bookkeeping_rollback(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus
) -> None:
    """One successful read remains available even if bookkeeping and rereading fail."""
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = Meter({f"token-{job_id}": 0.25, f"token-{judge_id}": 0.07})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=status, missing_result=True
    )
    staged: dict[str, float] = {}
    committed: dict[str, float] = {}

    async def execute(statement: Any) -> None:
        """Capture the spend this transaction would persist."""
        params = statement.compile(dialect=postgresql.dialect()).params
        staged.update({key: params[key] for key in ("cost_usd", "judge_cost_usd")})

    async def commit() -> None:
        """Persist the writes that have not rolled back."""
        committed.update(staged)
        staged.clear()

    session.execute.side_effect = execute
    session.rollback = AsyncMock(side_effect=staged.clear)
    session.commit.side_effect = commit
    service._relock_owned = AsyncMock(return_value=job)
    service._retry_after_terminal_error = (
        JobService._retry_after_terminal_error.__get__(service)
    )
    service._reconcile_model_usage.side_effect = RuntimeError("late bookkeeping error")
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    first = await service._finish_terminal(session, job, handle, handle)

    assert first.status is RunStatus.RUNNING
    assert committed == {"cost_usd": 0.25, "judge_cost_usd": 0.07}
    session.get.return_value = Job(
        job_id=job_id,
        harbor_payload=Job.spend_only_payload(),
        **committed,
    )
    gateway.fails = True
    service._reconcile_model_usage.side_effect = None

    assert await service._finish_terminal(session, job, handle, handle) is handle
    assert service._reconcile_model_usage.await_count == 2
    assert session.execute.await_count == 1
    assert committed == {"cost_usd": 0.25, "judge_cost_usd": 0.07}


@pytest.mark.parametrize("commit_before_loss", [False, True], ids=["before", "after"])
async def test_resultless_spend_stops_when_terminal_ownership_is_lost(
    monkeypatch: pytest.MonkeyPatch, commit_before_loss: bool
) -> None:
    """Only the owner can write spend or continue terminal bookkeeping."""
    job_id = uuid4()
    gateway = Meter({f"token-{job_id}": 0.25})
    route = _route(gateway, job_id, judge_key=False)
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.FAILED, missing_result=True
    )
    service._relock_owned.side_effect = [job, None] if commit_before_loss else [None]
    serving_providers = AsyncMock()
    monkeypatch.setattr(
        worker_service, "record_job_serving_providers", serving_providers
    )

    outcome = await service._finish_terminal(session, job, handle, handle)

    assert outcome.status is RunStatus.RUNNING
    assert outcome.job_id == job_id
    assert session.execute.await_count == int(commit_before_loss)
    assert session.commit.await_count == int(commit_before_loss)
    service._reconcile_model_usage.assert_not_awaited()
    serving_providers.assert_not_awaited()
    service._cleanup_and_ack_terminal.assert_not_awaited()


@pytest.mark.parametrize(
    "status", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
)
@pytest.mark.parametrize(
    "result_ingested", [False, True], ids=["spend-only", "ingested"]
)
async def test_a_spend_only_row_resumes_collection_or_cleanup(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, result_ingested: bool
) -> None:
    """Terminal processing stops collecting after a result commits, for any status."""
    job_id = uuid4()
    gateway = Meter({f"token-{job_id}": 0.25})
    route = _route(gateway, job_id, judge_key=False)
    service, job, session, handle = _terminal_case(gateway, route, status=status)
    row = Job(
        job_id=job_id,
        harbor_payload={"id": "result"}
        if result_ingested
        else Job.spend_only_payload(),
        cost_usd=0.25,
    )
    session.get.side_effect = lambda table, *_a, **_k: row if table is Job else None
    ingest = AsyncMock()
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    if not result_ingested:
        service._runner_for(job).collect.assert_awaited_once_with(handle)
        ingest.assert_awaited_once()
        session.commit.assert_awaited_once()
    else:
        service._runner_for.assert_not_called()
        ingest.assert_not_awaited()
        service._cleanup_and_ack_terminal.assert_awaited_once_with(
            session, job, handle, ingested=None
        )


async def test_terminal_ingest_overlaps_the_agent_and_judge_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both gateway reads start together and arrive at ingest in their own slots."""
    active = peak = 0

    class ConcurrentMeter(Meter):
        """Yield once on each read so a concurrently started partner is observable."""

        async def usage(self, route: GatewayRoute) -> GatewayUsage | None:
            """Count overlapping gateway reads while preserving their values."""
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                return await super().usage(route)
            finally:
                active -= 1

    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    gateway = ConcurrentMeter({f"token-{job_id}": 0.25, f"token-{judge_id}": 0.07})
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    service, job, session, handle = _terminal_case(
        gateway, route, status=RunStatus.SUCCEEDED
    )
    ingest = AsyncMock()
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    assert await service._finish_terminal(session, job, handle, handle) is handle

    assert peak == 2
    assert ingest.await_args is not None
    assert ingest.await_args.kwargs["gateway_usage"].spend_usd == 0.25
    assert ingest.await_args.kwargs["judge_usage"].spend_usd == 0.07


async def test_a_job_with_no_minted_judge_key_reads_no_judge_spend() -> None:
    """A shared-key route, or one an older worker launched, has no judge key to read."""
    shared_id, older_id = uuid4(), uuid4()
    gateway = Meter({f"token-{shared_id}": 0.25, f"token-{older_id}": 0.45})
    shared = _route(gateway, shared_id, judge_key=False)
    older_worker = _route(gateway, older_id)

    session = _judge_lookup()
    service = _service(gateway)
    for route, expected in [(shared, 0.25), (older_worker, 0.45)]:
        agent, judge = await service._terminal_usage(session, _job(route))
        assert agent is not None and agent.spend_usd == expected
        assert judge is None
    session.get.assert_not_awaited()
    assert {r.key_alias for r in gateway.read} == {
        f"ge-job-{shared_id}",
        f"ge-job-{older_id}",
    }
