"""Self-hosted models on the run surface: roster, judges, submission (144)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import selectinload
from test_direct_cli_gateway import MODEL, _own_key, _submit

from ge_api.db.tables import (
    EndpointModel,
    Job,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
    Trial,
)
from ge_api.deps import get_harness_registry
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, local_trial_dir, ship_local_run, write_bundle
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import MeterSettings, RelaySettings
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    installed_source_sha256,
)
from ge_core.models.load_settings import (
    MAX_COPIED_SETTINGS_BYTES,
    copied_settings_bytes,
    published_load_settings,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_shapes import self_hosted_canonical_model
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.models.task import TaskVisibility
from ge_core.ports.gateway_route import GatewayRoute, GatewayRouteRequest
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
LMSTUDIO_V1 = {
    "models": [
        {
            "type": "llm",
            "key": "qwen/qwen3.8-27b",
            "display_name": "Qwen 3.8 27B",
            "max_context_length": 40553,
            "loaded_instances": [{"id": "x"}],
            "capabilities": {"vision": False, "trained_for_tool_use": True},
        },
        {
            "type": "llm",
            "key": "gemma-4-2b",
            "display_name": "Gemma 4 2B",
            "loaded_instances": [],
        },
    ]
}


class FakeServer:
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        path = "/" + url.split("://", 1)[1].partition("/")[2]
        if (method, path) == ("GET", "/api/v1/models"):
            return HttpResponse(200, json.dumps(LMSTUDIO_V1).encode())
        if (method, path) == ("POST", "/v1/messages"):
            return HttpResponse(400, b"{}")
        return HttpResponse(404, b"{}")


class RecordingLifecycle:
    def __init__(self) -> None:
        self.prepared: list[GatewayRouteRequest] = []

    @property
    def gateway_id(self) -> str:
        return "https://gateway.example"

    def secret_ref(self, job_id: UUID) -> str:
        return f"secret://gateway/{job_id}"

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        self.prepared.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id="tok",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route):  # pragma: no cover
        raise AssertionError("the API must not resolve a gateway secret")

    async def release(self, route) -> None:  # pragma: no cover
        raise AssertionError("a successful submission must retain its route")


def _registry(api_app, *, self_hosted_harness: str | tuple[str, ...] = "goose") -> None:
    """Give the app a registry with each named agent proven on a self-hosted route."""
    proven = (
        {self_hosted_harness}
        if isinstance(self_hosted_harness, str)
        else set(self_hosted_harness)
    )
    rows = tuple(
        HarnessRegistryRow(
            name=support.harness,
            classification=support.routing_class,
            routing_mechanism=support.routing_mechanism,
            accepted_providers=tuple(sorted(support.accepted_providers)),
            model_name_separator=support.model_name_separator,
            credential_channel=support.key_resolution,
            source_sha256=installed_source_sha256(support.harness),
            gateway_protocol=support.gateway_protocol,
            gateway_blocker=support.gateway_blocker,
            gateway_smoke_proven=False,
            gateway_smoke_model=None,
            self_hosted_smoke_proven=support.harness in proven,
            self_hosted_smoke_model=(
                "sh-00000000-proof" if support.harness in proven else None
            ),
        )
        for support in PINNED_HARNESS_PROVIDER_SUPPORT.values()
    )
    view = HarnessRegistryView(
        rows=rows, freshness="fresh", generated_at=datetime.now(UTC)
    )

    async def registry() -> HarnessRegistryView:
        return view

    api_app.dependency_overrides[get_harness_registry] = registry


def _fake_ca(tmp_path) -> str:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    return str(ca)


@pytest.fixture(autouse=True)
def wired(api_app, tmp_path):
    seen: list[tuple[str, dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append((request.url.path, body))
        if request.url.path == "/model/update":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Authentication Error, model not found",
                        "type": "auth_error",
                        "param": "None",
                        "code": "400",
                    }
                },
            )
        if request.url.path == "/model/delete":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "{'error': 'Model with id=x not found in db'}",
                        "type": "auth_error",
                        "param": "None",
                        "code": "400",
                    }
                },
            )
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-virtual", "token_id": "tok-1"})
        return httpx.Response(200, json={})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000", master_key="sk-master", http=http
    )
    services = api_app.state.services
    settings = services.settings.model_copy(
        update={
            "relay": RelaySettings(
                public_host="relay.example.com",
                port_range="25000-25001",
                tls_ca_file=_fake_ca(tmp_path),
            ),
            "meter": MeterSettings(default_max_job_usd=10.0),
        }
    )
    lifecycle = RecordingLifecycle()
    api_app.state.services = dataclasses.replace(
        services,
        settings=settings,
        secrets=LocalFileSecretStore(tmp_path / "secrets"),
        litellm_proxy=proxy,
        gateway_route_lifecycle=lifecycle,
        meter=NoopCostMeter(settings.meter),
    )
    api_app.state.endpoint_transport = FakeServer()
    _registry(api_app)
    yield lifecycle
    api_app.state.endpoint_transport = None
    api_app.dependency_overrides.pop(get_harness_registry, None)


@pytest.fixture
async def task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


async def _connected_endpoint(client: httpx.AsyncClient, api_app) -> dict[str, Any]:
    headers = as_user("dev-contributor")
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert isinstance(body, dict), refreshed.text[:300]
    return body










_NAME = "self-hosted/qwen/qwen3.8-27b"
_ENTRY = "sh-1a2b3c4d-qwen-qwen3.8-27b"








async def _state_last_load(
    session, alias: str, *, lanes: int | None = None, **settings: object
) -> None:
    """Write what a Studio refresh stores for a model's last load (its reported
    settings and lanes), replacing whatever the row held."""
    model = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.gateway_alias == alias)
    )
    model.load_settings = settings
    if lanes is not None:
        model.parallel_slots = lanes
    await session.commit()


_LAST_LOAD = {
    "cache_type_kv": "q8_0",
    "speculative_type": "off",
    "gpu_memory_mode": "manual",
    "llama_extra_args": ("--top-k", "1"),
}






async def _launch(client: httpx.AsyncClient, task, alias: str) -> httpx.Response:
    """Submit one goose job on the self-hosted alias through the platform gateway."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
















async def _self_hosted_alias_with_window(
    client: httpx.AsyncClient, session, api_app, context_length: int | None
) -> str:
    """One connected model's alias, its window set as a server refresh sets it."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(context_length=context_length)
    )
    await session.commit()
    return alias


async def _submitted_route(
    client: httpx.AsyncClient, session, task, alias: str, **body: Any
) -> JobGatewayRoute:
    """Submit one goose run on *alias* and return the route it froze."""
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            **body,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    route = await session.get(JobGatewayRoute, UUID(created.json()["job_id"]))
    assert route is not None
    return route










async def _two_agent_order(
    client: httpx.AsyncClient, task, alias: str, compaction: dict[str, bool]
) -> httpx.Response:
    """Post goose and terminus-2 on one self-hosted model with each card's choice."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": name, "provider_model_id": alias}
                for name in ("goose", "terminus-2")
            ],
            "gateway": "litellm",
            "compaction": compaction,
        },
        headers=as_user("dev-contributor"),
    )






























async def _failed_self_hosted_job(
    client: httpx.AsyncClient, session, task, alias: str, *, harness: str = "goose"
) -> JobSubmission:
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": harness, "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.commit()
    return source
















async def _self_hosted_grading_source(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> tuple[Trial, str, str]:
    """A retained trial graded by a certified self-hosted judge, plus an
    OpenRouter judge credential: (trial, judge alias, credential id)."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = next(
        m["gateway_alias"]
        for m in endpoint["models"]
        if m["model_id"].startswith("qwen")
    )
    judge_alias = next(
        m["gateway_alias"] for m in endpoint["models"] if m["model_id"] == "gemma-4-2b"
    )
    headers = as_user("dev-contributor")

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint['endpoint_id']}"
        f"/models/{judge_alias}/certify-judge",
        headers=headers,
    )
    assert certified.status_code == 200, certified.text

    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=headers,
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert source is not None and source.gateway_route.judge_model == judge_alias

    # Retained agent evidence whose verifier timed out: the regrade candidate.
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    trial_name = "widget__self-hosted"
    trial_dir = local_trial_dir(
        tmp_path / "self-hosted-grading-source", source, trial_name
    )
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    # The worker ships the finished folder (457); a regrade reads only that tree.
    await ship_local_run(session, source, api_app.state.services.storage)
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        trial_name=trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="goose",
        credential_source=CredentialSource.OWNER_KEYS,
        exception_type="VerifierTimeoutError",
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(trial)
    await session.flush()
    stored = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "regrade_key",
            "secret": "sk-or-v1-regrade-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8E",
        },
        headers=headers,
    )
    assert stored.status_code == 201, stored.text
    return trial, judge_alias, stored.json()["credential_id"]














async def _studio_endpoint(
    session,
    *,
    alias: str,
    parallel_slots: int | None,
    loaded: bool | None,
    server_kind: ServerKind = ServerKind.UNSLOTH_STUDIO,
) -> ModelEndpoint:
    """A Studio-kind endpoint row without a full probe simulation (415):
    submission's lane-ceiling refusal reads server_kind/parallel_slots/loaded."""
    endpoint = ModelEndpoint(
        user_id="dev-contributor",
        label="studio-box",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=server_kind,
        last_probe_at=datetime.now(UTC),
    )
    session.add(endpoint)
    await session.flush()
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id=f"unsloth/{alias}",
            display_name=alias,
            gateway_alias=alias,
            parallel_slots=parallel_slots,
            loaded=loaded,
            seen_at=datetime.now(UTC),
        )
    )
    await session.commit()
    return endpoint
















# -- Sampling frozen on the run ----------------------------------------------


async def _set_sampling(
    client: httpx.AsyncClient, endpoint: dict[str, Any], alias: str, sampling: dict
) -> httpx.Response:
    """Save `sampling` on one of the endpoint's models through the API."""
    return await client.put(
        f"/settings/endpoints/{endpoint['endpoint_id']}/models/{alias}/sampling",
        json={"sampling": sampling},
        headers=as_user("dev-contributor"),
    )










async def _state_reasoning_switch(session, alias: str) -> None:
    """Write the reasoning columns a Studio refresh stores for the loaded Nemotron
    (its recorded /v1/status, 2026-10-06)."""
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(
            supports_reasoning=True,
            reasoning_style="enable_thinking",
            reasoning_always_on=False,
        )
    )
    await session.commit()






















