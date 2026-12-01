"""STA-101 (TM-26): a gateway-judged run's agent key never reaches the judge alias;
the verifier gets a judge-only key of its own. Mocked, no database."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from gateway_route_stubs import GatewayRouteLifecycleStubs

from ge_api.db.tables import JobGatewayRoute
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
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


def _job(route: JobGatewayRoute) -> SimpleNamespace:
    """The job row fields the gateway paths read."""
    return SimpleNamespace(
        job_id=route.job_id,
        submitted_by="dev-contributor",
        environment="docker",
        gateway_route=route,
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
        None, _job(route), None, None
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
        None, _job(route), None, None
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
        await _service(gateway)._judge_gateway_runtime(None, _job(route), None, None)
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
        None, _job(route), None, None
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
        (f"ge-job-{judge_id}", f"token-{judge_id}"),
        (f"ge-job-{job_id}", f"token-{job_id}"),
    ]
    assert route.released_at is not None


async def test_a_failed_judge_revoke_keeps_the_route_unreleased() -> None:
    """The route stays for the cleanup pass to retry when the judge revoke fails."""
    gateway = KeyMinter(failed_releases=1)
    job_id = uuid4()
    route = _route(gateway, job_id, judge_token_id="token-judge")
    route.release_attempts = 0

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is False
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


async def test_a_minted_agent_key_takes_no_lock_for_its_judge_key() -> None:
    """Only an unminted agent key takes the job-row lock, as before STA-101."""
    gateway = KeyMinter()
    route = _route(gateway, uuid4(), protocol="openai_compatible")
    job = _job(route)
    job.workflow_run_id = "run-owner"
    session = SimpleNamespace(scalar=AsyncMock())

    runtime = await _service(gateway)._gateway_runtime(session, job)

    assert runtime is not None and runtime.key == f"sk-{route.job_id}"
    session.scalar.assert_not_awaited()
    assert gateway.prepared == []
