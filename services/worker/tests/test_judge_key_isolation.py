"""STA-101 (TM-26): a gateway-judged run's agent key never reaches the judge alias;
the verifier gets a judge-only key of its own. Mocked, no database."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from gateway_route_stubs import GatewayRouteLifecycleStubs
from sqlalchemy.dialects import postgresql

import ge_worker.service as worker_service
from ge_api.db.tables import Job, JobGatewayRoute, PluginRunGatewayRoute
from ge_core.models.credential import CredentialRole
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
)
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_worker import store
from ge_worker.service import (
    JobService,
    _agent_key_extra_models,
    _forget_agent_token_without_judge_key,
)

AGENT_MODEL = "openrouter/openai/gpt-4.1"
JUDGE_MODEL = "sh-1a2b3c4d-gemma"


class KeyMinter(GatewayRouteLifecycleStubs):
    """A gateway that mints one key per route id and serves each its own secret."""

    def __init__(self, *, failed_releases: int = 0) -> None:
        """Start with no keys minted or released."""
        self.prepared: list[GatewayRouteRequest] = []
        self.released: list[GatewayRoute] = []
        self.failed_releases = failed_releases

    @property
    def gateway_id(self) -> str:
        """This fake gateway's identifier."""
        return "https://gateway.test"

    def secret_ref(self, job_id: UUID) -> str:
        """Where the key minted for *job_id* is stored."""
        return f"vault:gateway:{job_id}"

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Record *request* and mint a key named by its route id."""
        self.prepared.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id=f"token-{request.job_id}",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        """The key stored at *route*'s secret, after the identity check the real
        lifecycle makes."""
        assert route.token_id is not None
        assert route.key_alias == f"ge-job-{route.job_id}"
        assert route.secret_ref == self.secret_ref(route.job_id)
        return GatewayRuntime(key=f"sk-{route.job_id}", base_url="https://gateway.test")

    async def release(self, route: GatewayRoute) -> None:
        """Record *route*'s revoke; raise while *failed_releases* is positive."""
        self.released.append(route)
        if self.failed_releases:
            self.failed_releases -= 1
            raise OSError("proxy unavailable")


def _service(gateway: KeyMinter) -> Any:
    """A worker with only the gateway and settings these paths read; the docker
    lane names no runtime address of its own."""
    service: Any = object.__new__(JobService)
    service._services = SimpleNamespace(
        gateway_route_lifecycle=gateway,
        settings=SimpleNamespace(
            meter=SimpleNamespace(runtime_base_url_for=lambda _lane: None)
        ),
    )
    service._settings = SimpleNamespace(gateway_release_escalation_attempts=3)
    return service


def _route(
    gateway: KeyMinter, job_id: UUID, *, judge_key: bool = True, **columns: Any
) -> JobGatewayRoute:
    """A fresh run's route as submission writes it, its agent key already minted."""
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    values: dict[str, Any] = {
        "job_id": job_id,
        "gateway_id": gateway.gateway_id,
        "key_alias": f"ge-job-{job_id}",
        "model": AGENT_MODEL,
        "judge_model": JUDGE_MODEL,
        "token_id": f"token-{job_id}",
        "secret_ref": gateway.secret_ref(job_id),
        "judge_secret_ref": gateway.secret_ref(judge_id) if judge_key else None,
    }
    values.update(columns)
    return JobGatewayRoute(**values)


def _job(
    route: JobGatewayRoute, *, judge_binding: UUID | None = None
) -> SimpleNamespace:
    """The job row fields the gateway paths read."""
    return SimpleNamespace(
        job_id=route.job_id,
        submitted_by="dev-contributor",
        environment="docker",
        gateway_route=route,
        credential_for=Mock(return_value=judge_binding),
    )


def test_the_agent_key_lists_no_judge_once_the_route_carries_a_judge_key() -> None:
    """A fresh run's agent key reaches only its own model; an older shared-key route
    keeps the judge on it, and a regrade route, whose model is the judge, adds none."""
    gateway = KeyMinter()
    job_id = uuid4()

    assert _agent_key_extra_models(_route(gateway, job_id)) == ()
    assert _agent_key_extra_models(_route(gateway, job_id, judge_key=False)) == (
        JUDGE_MODEL,
    )
    regrade = _route(gateway, job_id, judge_key=False, model=JUDGE_MODEL)
    assert _agent_key_extra_models(regrade) == ()


async def test_the_verifier_gets_a_judge_only_key_minted_beside_the_agents() -> None:
    """The judge key is a second key, named by the job's judge role, whose only
    model is the judge alias; the verifier runtime is that key, not the agent's."""
    gateway = KeyMinter()
    job_id = uuid4()
    route = _route(gateway, job_id)
    judge_id = role_route_id(job_id, JUDGE_ROLE)

    runtime = await _service(gateway)._judge_gateway_runtime(
        None, _job(route), None, None, beside_agent_mint=True
    )

    assert gateway.prepared == [
        GatewayRouteRequest(
            job_id=judge_id, user_id="dev-contributor", model=JUDGE_MODEL
        )
    ]
    assert route.judge_token_id == f"token-{judge_id}"
    assert runtime is not None
    assert runtime.key == f"sk-{judge_id}"
    assert runtime.key != f"sk-{job_id}"


async def test_a_relaunch_reuses_the_minted_judge_key() -> None:
    """A judge key already minted is read back, never minted twice."""
    gateway = KeyMinter()
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")

    runtime = await _service(gateway)._judge_gateway_runtime(
        None, _job(route), None, None, beside_agent_mint=True
    )

    assert gateway.prepared == []
    assert runtime is not None and runtime.key == f"sk-{judge_id}"


async def test_a_judge_key_minted_under_another_name_is_revoked_and_refused() -> None:
    """A gateway that answers with a key other than the route's is not trusted."""

    class Stray(KeyMinter):
        """Mints under an alias the route never named."""

        async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
            """Mint, then answer with a stray alias."""
            route = await super().prepare(request)
            return replace(route, key_alias="ge-job-stray")

    gateway = Stray()
    route = _route(gateway, uuid4())

    try:
        await _service(gateway)._judge_gateway_runtime(
            None, _job(route), None, None, beside_agent_mint=True
        )
    except RuntimeError as exc:
        assert "disagreed" in str(exc)
    else:
        raise AssertionError("a stray judge key was accepted")
    assert [released.key_alias for released in gateway.released] == ["ge-job-stray"]
    assert route.judge_token_id is None


async def test_a_route_without_a_judge_key_gives_the_verifier_none() -> None:
    """An older shared-key route keeps its verifier on the agent's key."""
    gateway = KeyMinter()
    route = _route(gateway, uuid4(), judge_key=False)

    runtime = await _service(gateway)._judge_gateway_runtime(
        None, _job(route), None, None, beside_agent_mint=True
    )

    assert runtime is None
    assert gateway.prepared == []


async def test_release_revokes_the_judge_key_with_the_agents() -> None:
    """A finished job revokes both keys before its route is marked released."""
    gateway = KeyMinter()
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is True
    assert [(r.key_alias, r.token_id) for r in gateway.released] == [
        (f"ge-job-{job_id}", f"token-{job_id}"),
        (f"ge-job-{judge_id}", f"token-{judge_id}"),
    ]
    assert route.released_at is not None


async def test_a_failed_agent_revoke_still_revokes_the_judge_key() -> None:
    """A failed agent revoke still revokes the judge key, and the route stays for the
    cleanup pass to retry."""
    gateway = KeyMinter(failed_releases=1)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id="token-judge")
    route.release_attempts = 0

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is False
    assert [r.key_alias for r in gateway.released] == [
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    ]
    assert route.released_at is None
    assert route.release_attempts == 1


class JudgeCleanupFails(KeyMinter):
    """A gateway that revokes the judge key, then fails its cleanup, every time."""

    async def release(self, route: GatewayRoute) -> None:
        """Record *route*'s revoke; raise for a judge key, never for an agent's."""
        self.released.append(route)
        if route.key_alias != f"ge-job-{self.agent_job_id}":
            raise OSError("secret delete failed")


async def test_a_judge_cleanup_that_keeps_failing_still_revokes_the_agent_key() -> None:
    """A hostile run holds the agent's key, so a judge release that fails on every
    retry must not leave that key live."""
    gateway = JudgeCleanupFails()
    job_id = uuid4()
    gateway.agent_job_id = job_id
    route = _route(gateway, job_id, judge_token_id="token-judge")
    route.release_attempts = 0

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is False
    assert f"ge-job-{job_id}" in [r.key_alias for r in gateway.released]
    assert route.released_at is None
    assert route.release_attempts == 1


def test_a_failed_launch_forgets_an_agent_token_minted_without_its_judge_key() -> None:
    """The relaunch then mints both keys behind the agent mint's own lock; a route
    with both keys, or with no judge key, keeps its token."""
    gateway = KeyMinter()
    job_id = uuid4()
    half = _route(gateway, job_id)
    both = _route(gateway, job_id, judge_token_id="token-judge")
    legacy = _route(gateway, job_id, judge_key=False)

    for route in (half, both, legacy, None):
        _forget_agent_token_without_judge_key(route)

    assert half.token_id is None
    assert both.token_id == f"token-{job_id}"
    assert legacy.token_id == f"token-{job_id}"


class OrderedMinter(KeyMinter):
    """Records each mint in *events*; fails the judge mint *failed_judge_mints* times
    before minting it."""

    def __init__(self, events: list[str], *, failed_judge_mints: int = 0) -> None:
        """Share *events* with the session, so lock and mint order can be read."""
        super().__init__()
        self.events = events
        self.failed_judge_mints = failed_judge_mints

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Record the mint, then mint, or fail it while the judge's mints fail."""
        self.events.append(f"mint {request.job_id}")
        if request.model == JUDGE_MODEL and self.failed_judge_mints:
            self.failed_judge_mints -= 1
            raise OSError("proxy unavailable")
        return await super().prepare(request)


def _locking_session(job: SimpleNamespace, events: list[str]) -> SimpleNamespace:
    """A session that answers the locked job read, then the route re-read, recording
    a FOR UPDATE read as "lock"; it has no commit, so none can run between mints."""
    rows = iter([job, job.gateway_route])

    async def scalar(statement: Any) -> Any:
        """Record whether *statement* locks, and answer the next row."""
        events.append("lock" if statement._for_update_arg is not None else "read")
        return next(rows)

    return SimpleNamespace(scalar=scalar)


async def _launch(service: Any, job: SimpleNamespace, session: Any) -> Any:
    """The launch's gateway step, as `claim_and_launch` calls it."""
    return await service._launch_gateway_runtimes(
        session,
        job,
        pledge_quote=None,
        judge_credential_id=None,
        judge_selector=None,
    )


async def test_a_launch_mints_the_judge_key_behind_the_agent_mints_lock() -> None:
    """A fresh route takes the job-row lock, then mints the agent's key and the
    judge's in that one transaction; the agent's lists no judge."""
    events: list[str] = []
    gateway = OrderedMinter(events)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    job = _job(_route(gateway, job_id, token_id=None, protocol="openai_compatible"))
    job.workflow_run_id = "run-owner"

    agent, judge = await _launch(_service(gateway), job, _locking_session(job, events))

    assert events == ["lock", "read", f"mint {job_id}", f"mint {judge_id}"]
    assert gateway.prepared[0].extra_models == ()
    assert agent.key == f"sk-{job_id}"
    assert judge.key == f"sk-{judge_id}"
    assert job.gateway_route.token_id == f"token-{job_id}"
    assert job.gateway_route.judge_token_id == f"token-{judge_id}"


async def test_a_failed_judge_mint_never_leaves_a_launch_on_the_fallback() -> None:
    """A launch whose judge mint fails keeps no agent token, so its relaunch takes
    the lock and mints both keys instead of judging on the agent's key."""
    events: list[str] = []
    gateway = OrderedMinter(events, failed_judge_mints=1)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    job = _job(_route(gateway, job_id, token_id=None, protocol="openai_compatible"))
    job.workflow_run_id = "run-owner"
    service = _service(gateway)

    try:
        await _launch(service, job, _locking_session(job, events))
    except OSError:
        pass
    else:
        raise AssertionError("the failed judge mint was not raised")
    assert job.gateway_route.token_id is None
    events.clear()

    agent, judge = await _launch(service, job, _locking_session(job, events))

    assert events == ["lock", "read", f"mint {job_id}", f"mint {judge_id}"]
    assert agent.key == f"sk-{job_id}"
    assert judge is not None and judge.key == f"sk-{judge_id}"


async def test_a_route_an_older_worker_launched_judges_on_its_agent_key() -> None:
    """The in-flight fallback: an agent key minted before STA-101 lists the judge, so
    the verifier keeps it, and no judge key is minted outside the lock."""
    events: list[str] = []
    gateway = OrderedMinter(events)
    route = _route(gateway, uuid4(), protocol="openai_compatible")
    job = _job(route)
    job.workflow_run_id = "run-owner"

    agent, judge = await _launch(_service(gateway), job, _locking_session(job, events))

    assert agent.key == f"sk-{route.job_id}"
    assert judge is None
    assert events == []
    assert route.judge_token_id is None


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


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED])
@pytest.mark.parametrize(("agent", "judge"), [(0.25, 0.07), (0.25, None), (None, 0.07)])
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


@pytest.mark.parametrize("failure", ["collect", "ingest", "bookkeeping"])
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
    }[failure]
    failing_call.side_effect = RuntimeError(f"{failure} failed")
    monkeypatch.setattr(worker_service, "ingest_job_result", ingest)
    monkeypatch.setattr(worker_service, "record_job_serving_providers", AsyncMock())

    async def cleanup(_: object) -> SimpleNamespace:
        """Check persistence precedes secret cleanup and terminal acknowledgement."""
        session.rollback.assert_awaited_once()
        service._relock_owned.assert_awaited_once_with(
            session, job_id, job.workflow_run_id
        )
        session.execute.assert_awaited_once()
        session.commit.assert_awaited_once()
        return SimpleNamespace(complete=True)

    service._discard_run_secrets = AsyncMock(side_effect=cleanup)
    service._ack_terminal = AsyncMock()
    service._discard_run_output = AsyncMock()

    outcome = await service._finish_terminal(session, job, handle, handle)

    failing_call.assert_awaited_once()
    assert outcome.status is RunStatus.FAILED
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert statement.params["harbor_payload"] == {"_ge_terminal_spend_only": True}
    assert statement.params["cost_usd"] == 0.25
    assert statement.params["judge_cost_usd"] == 0.07
    service._ack_terminal.assert_awaited_once_with(
        session, job, status=RunStatus.FAILED
    )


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


async def test_a_partial_release_is_finished_by_the_next_release() -> None:
    """A release that revoked only the judge key leaves the route unreleased; the next
    try asks for both keys again and then marks the route released."""
    gateway = KeyMinter(failed_releases=1)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    route.release_attempts = 0
    service = _service(gateway)

    assert await service._release_gateway_route(_job(route)) is False
    assert route.released_at is None and route.release_error is not None
    gateway.released.clear()

    assert await service._release_gateway_route(_job(route)) is True
    assert [r.key_alias for r in gateway.released] == [
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    ]
    assert route.released_at is not None and route.release_error is None


def _launchable(job: SimpleNamespace) -> SimpleNamespace:
    """*job* with the row fields `claim_and_launch` reads on its way to the runner."""
    job.kind = "harbor_run"
    job.attempts = 2
    job.credentials = []
    job.env = []
    job.model_route = None
    job.environment_kwargs = {}
    job.gateway_launch_retries = 0
    job.harbor_job_config = {}
    job.litellm_key = None
    job.workflow_run_id = "run-owner"
    return job


async def test_the_runner_gets_the_judge_only_key_for_the_verifier_at_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`claim_and_launch` on a fresh gateway-judged route submits a spec whose
    verifier runtime is the judge-only key and whose agent runtime is the agent's."""
    gateway = KeyMinter()
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, token_id=None, protocol="openai_compatible")
    job = _launchable(_job(route))
    service = _service(gateway)
    service._services.settings.bundle_root = None
    service._services.storage = None
    runner = SimpleNamespace(submit=AsyncMock(side_effect=store.StaleRun("stop")))
    answers: dict[str, Any] = {
        "_stopped_before_launch": False,
        "_owner_suspended": False,
        "_prepare_pledge_quote": None,
        "_capture_log_redaction_context": None,
        "_bound_bundle_cache": None,
        "_task_secret_names": (),
        "_task_secrets": ({}, ()),
        "_require_launch_owner": None,
        "_prepared_launch_runner": runner,
    }
    for name, value in answers.items():
        setattr(service, name, AsyncMock(return_value=value))
    service._runner_for = lambda _job: runner
    service._placement_observer = lambda _job, _runner: None
    monkeypatch.setattr(worker_service, "prepare_task_job", AsyncMock())
    monkeypatch.setattr(worker_service, "prepare_grading_retry", AsyncMock())
    rows = iter(
        [job, job, route]
    )  # the claim re-read, then the mint's lock and re-read
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=lambda _statement: next(rows)), commit=AsyncMock()
    )

    with pytest.raises(store.StaleRun):
        await service.claim_and_launch(session, claimed_job=job, run_id="run-owner")

    spec = runner.submit.await_args.args[0]
    assert spec.gateway_runtime.key == f"sk-{job_id}"
    assert spec.judge_gateway_runtime.key == f"sk-{judge_id}"
