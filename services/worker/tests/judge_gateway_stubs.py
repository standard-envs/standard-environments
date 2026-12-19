"""Mock gateway and worker builders for judge-key and terminal-spend cases."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

from gateway_route_stubs import GatewayRouteLifecycleStubs

from ge_api.db.tables import JobGatewayRoute
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_worker.service import JobService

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
        harbor_job_config={},
        gateway_route=route,
        source_agent_job_id=None,
        credential_for=Mock(return_value=judge_binding),
    )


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
    job.organization_id = uuid4()
    job.workflow_run_id = "run-owner"
    return job
