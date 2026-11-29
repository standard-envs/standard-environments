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


async def test_roster_offers_self_hosted_models_only_where_proven(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    aliases = sorted(model["gateway_alias"] for model in endpoint["models"])

    roster = await client.get("/agents", headers=as_user("dev-contributor"))
    assert roster.status_code == 200, roster.text
    rows = {row["name"]: row for row in roster.json()["items"]}
    goose = rows["goose"]
    assert goose["routing"]["self_hosted_smoke_proven"] is True
    assert goose["state"] == "available"
    assert goose["self_hosted_models"]["choices"] == aliases
    assert goose["self_hosted_models"]["state"] == "gateway_proven"
    # Subscripted, not `.get`: a renamed field must read as a break, not a pass.
    assert rows["aider"]["self_hosted_models"] is None
    assert rows["aider"]["routing"]["self_hosted_smoke_proven"] is False

    other = await client.get("/agents", headers=as_user("dev-lab"))
    items = other.json()["items"]
    assert items and all(row["self_hosted_models"] is None for row in items)


async def test_judges_list_only_certified_self_hosted_models(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    headers = as_user("dev-contributor")
    before = await client.get("/judges/models", headers=headers)
    source = next(s for s in before.json()["sources"] if s["id"] == "self-hosted")
    assert source["state"] == "unavailable" and source["models"] == []

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    alias = endpoint["models"][0]["gateway_alias"]
    certified = await client.post(
        f"/settings/endpoints/{endpoint['endpoint_id']}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.status_code == 200, certified.text
    after = await client.get("/judges/models", headers=headers)
    source = next(s for s in after.json()["sources"] if s["id"] == "self-hosted")
    assert source["state"] == "live"
    assert [m["slug"] for m in source["models"]] == [alias]
    assert source["judge_selector"] == "provider_route"


async def test_submission_routes_a_self_hosted_alias_through_the_gateway(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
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
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(model_format="gguf", quantization="UD-IQ1_M")
    )
    await session.commit()

    unproven = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=headers,
    )
    assert unproven.status_code == 409, unproven.text
    assert "platform-gateway or self-hosted smoke run" in unproven.text

    foreign = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "sh-deadbeef-nope"}],
            "gateway": "litellm",
        },
        headers=headers,
    )
    assert foreign.status_code == 409 and "connected endpoints" in foreign.text

    uncertified_judge = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=headers,
    )
    assert (
        uncertified_judge.status_code == 409
        and "not certified" in uncertified_judge.text
    )

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint['endpoint_id']}/models/{judge_alias}/certify-judge",
        headers=headers,
    )
    assert certified.status_code == 200

    stored = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "judge_key",
            "secret": "sk-or-v1-judge-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8E",
        },
        headers=headers,
    )
    assert stored.status_code == 201, stored.text
    with_credential = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
            "judge_credential_id": stored.json()["credential_id"],
        },
        headers=headers,
    )
    assert with_credential.status_code == 409, with_credential.text
    assert "cannot be combined with a judge credential" in with_credential.text

    accepted = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    route = await session.get(JobGatewayRoute, UUID(accepted.json()["job_id"]))
    assert route is not None
    # The job carries the model's own name; the nickname only names its gateway entry.
    assert route.model == "self-hosted/qwen/qwen3.8-27b"
    assert (route.deployment_alias, route.entry_model) == (alias, alias)
    assert route.funding_route == "platform"
    assert route.judge_model == judge_alias
    assert route.model_quantization == "UD-IQ1_M"
    assert route.judge_model_quantization is None
    assert route.protocol == "openai_compatible"
    assert accepted.json()["model_quantization"] == "UD-IQ1_M"
    assert wired.prepared == []
    config = (
        await session.execute(
            sa.text("SELECT harbor_job_config FROM job_submissions WHERE job_id = :j"),
            {"j": route.job_id},
        )
    ).scalar_one()
    assert config["agents"][0]["model_name"] == "openai/self-hosted/qwen/qwen3.8-27b"
    assert alias not in json.dumps(config)


def test_a_named_self_hosted_route_puts_its_build_in_the_group_comparison() -> None:
    from ge_api.services.run_groups import _frozen_build

    def route(model: str, **facts: object) -> JobGatewayRoute:
        """A self-hosted route row with the given facts."""
        return JobGatewayRoute(
            gateway_id="https://gateway.example",
            key_alias="ge-job-x",
            model=model,
            secret_ref="secret://gateway/x",
            **facts,
        )

    named = route(
        "self-hosted/qwen/qwen3.8-27b",
        deployment_alias="sh-1a2b3c4d-qwen",
        model_quantization="UD-IQ1_M",
        model_context_length=32768,
    )
    assert _frozen_build(named) == (
        ("context_length", 32768),
        ("quantization", "UD-IQ1_M"),
    )
    # The two load settings that define a round join it; the speed-only ones do not.
    loaded = route(
        "self-hosted/qwen/qwen3.8-27b",
        deployment_alias="sh-1a2b3c4d-qwen",
        model_quantization="UD-IQ1_M",
        model_load_settings={
            "cache_type_kv": "q8_0",
            "speculative_type": "off",
            "llama_extra_args": ("--top-k", "1"),
        },
        model_parallel_slots=4,
    )
    assert _frozen_build(loaded) == (
        ("cache_type_kv", "q8_0"),
        ("llama_extra_args", ("--top-k", "1")),
        ("quantization", "UD-IQ1_M"),
    )
    # A group launched under the alias, or on a hosted model, keeps its digest.
    assert _frozen_build(route("sh-1a2b3c4d-qwen", model_quantization="UD-IQ1_M")) == ()
    assert _frozen_build(route("openrouter/openai/gpt-5.5")) == ()
    assert _frozen_build(None) == ()


_NAME = "self-hosted/qwen/qwen3.8-27b"
_ENTRY = "sh-1a2b3c4d-qwen-qwen3.8-27b"


@pytest.mark.parametrize(
    ("model", "entry", "judge", "funded"),
    [
        # A self-hosted route under the model's name, alone or with its own judge.
        (_NAME, _ENTRY, None, False),
        (_NAME, _ENTRY, "sh-1a2b3c4d-gemma", False),
        # A route admitted before 2026-10-06: the alias is its model, no entry.
        (_ENTRY, None, None, False),
        # A judge the owner's key pays for makes the route platform-funded.
        (_NAME, _ENTRY, "cheaperinference/gpt-5.4-mini", True),
        ("openrouter/openai/gpt-5.5", None, None, True),
        # A self-hosted-looking name with no self-hosted entry is not exempt.
        (_NAME, None, None, True),
    ],
)
def test_only_a_route_served_wholly_by_self_hosted_entries_spends_no_platform_key(
    model: str, entry: str | None, judge: str | None, funded: bool
) -> None:
    from ge_api.services.owner_key_spend import spends_owner_keys

    route = JobGatewayRoute(model=model, deployment_alias=entry, judge_model=judge)

    assert spends_owner_keys(False, route.entry_model, route.judge_model) is funded
    assert spends_owner_keys(True, route.entry_model, route.judge_model) is False


@pytest.mark.parametrize(
    ("usage", "trials", "cost"),
    [
        (None, 1, None),
        # The gateway saw no request: nothing was metered.
        ((0, 0.0), 1, None),
        ((20, 0.0), 1, 0.0),
        ((20, 0.42), 1, 0.42),
        # A job that spent nothing cost each trial nothing; a spend cannot be split.
        ((20, 0.0), 3, 0.0),
        ((20, 0.42), 3, None),
    ],
)
def test_a_self_hosted_trials_cost_is_what_the_gateway_metered(
    usage: tuple[int, float] | None, trials: int, cost: float | None
) -> None:
    from ge_api.services.results import _gateway_metered_cost
    from ge_core.models.trial import CostMeasurementSource
    from ge_core.ports.gateway_route import GatewayUsage

    metered = (
        GatewayUsage(
            requests=usage[0], prompt_tokens=10, completion_tokens=5, spend_usd=usage[1]
        )
        if usage is not None
        else None
    )

    assert _gateway_metered_cost(metered, trials) == (
        cost,
        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT if cost is not None else None,
    )


async def test_a_retry_keeps_the_frozen_context_window_and_refuses_once_it_changed(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(context_length=32768)
    )
    await session.commit()
    source = await _failed_self_hosted_job(client, session, task, alias)
    assert source.gateway_route.model_context_length == 32768

    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text
    route = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert route is not None and route.model_context_length == 32768

    # The owner reloads the model with another window: the frozen run is not this one.
    reloaded = await _failed_self_hosted_job(client, session, task, alias)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(context_length=8192)
    )
    await session.commit()
    refused = await client.post(f"/jobs/{reloaded.job_id}/retry-agent", headers=headers)
    assert refused.status_code == 409, refused.text
    assert "context window changed from 32768 to 8192" in refused.text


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


async def test_submission_freezes_the_load_settings_and_lanes_and_a_retry_keeps_them(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A route freezes the model's settings and lanes, and a retry copies them."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    await _state_last_load(session, alias, lanes=2, **_LAST_LOAD)

    source = await _failed_self_hosted_job(client, session, task, alias)

    assert source.gateway_route.model_load_settings == _LAST_LOAD
    assert source.gateway_route.model_parallel_slots == 2
    read = (await client.get(f"/jobs/{source.job_id}", headers=headers)).json()
    assert read["model_load_settings"] == {
        **_LAST_LOAD,
        "llama_extra_args": ["--top-k", "1"],
    }
    assert read["model_parallel_slots"] == 2
    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text
    clone = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert clone is not None and clone.model_load_settings == _LAST_LOAD
    assert clone.model_parallel_slots == 2


async def test_a_route_freezes_and_a_retry_copies_a_budget_sized_argument_list(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """No undated cap (Code rule 12) on the route copy: settings at the 32,768-byte
    copied budget are frozen whole, and a retry copies them again."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    model = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.gateway_alias == alias)
    )
    others = (
        model.reasoning_style,
        model.reasoning_efforts,
        model.default_reasoning_effort,
    )
    settings = {"llama_extra_args": ("--x", "")}
    room = MAX_COPIED_SETTINGS_BYTES - copied_settings_bytes(settings, *others)
    settings = {"llama_extra_args": ("--x", "a" * room)}
    assert copied_settings_bytes(settings, *others) == MAX_COPIED_SETTINGS_BYTES
    await _state_last_load(session, alias, lanes=2, **settings)

    source = await _failed_self_hosted_job(client, session, task, alias)

    assert source.gateway_route.model_load_settings == settings
    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text
    clone = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert clone is not None and clone.model_load_settings == settings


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


async def test_a_stored_row_over_the_copied_budget_refuses_a_launch(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Codex security review (2026-11-28): a row saved under the old 32,768-character
    cap can hold ~128 KiB. A launch is refused, not recorded as no settings."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await _state_last_load(session, alias, llama_extra_args=("\U0001f600" * 32_767,))
    model = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.gateway_alias == alias)
    )
    assert copied_settings_bytes(model.load_settings) > MAX_COPIED_SETTINGS_BYTES

    refused = await _launch(client, task, alias)

    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text
    assert "refresh the endpoint" in refused.text


async def test_a_model_a_probe_marked_over_the_budget_refuses_until_it_is_clear(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A probe clears an over-budget model's settings and marks it; the empty settings
    do not read as none set, so a launch is refused until a refresh clears the mark."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(copied_over_budget=True)
    )
    await session.commit()

    refused = await _launch(client, task, alias)
    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text

    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(copied_over_budget=False)
    )
    await session.commit()
    assert (await _launch(client, task, alias)).status_code == 202


async def test_a_refresh_within_the_budget_clears_a_mark_on_a_kind_without_settings(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Only Studio reports settings, so on any other kind a refresh within the budget
    must itself clear a mark an earlier probe left; the launch is accepted again."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(copied_over_budget=True)
    )
    await session.commit()
    assert (await _launch(client, task, alias)).status_code == 409

    refreshed = await client.post(
        f"/settings/endpoints/{endpoint['endpoint_id']}/refresh",
        headers=as_user("dev-contributor"),
    )
    assert refreshed.status_code == 200, refreshed.text

    model = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .execution_options(populate_existing=True)
    )
    assert model.copied_over_budget is False
    assert (await _launch(client, task, alias)).status_code == 202


async def test_a_kind_without_settings_drops_stored_settings_past_the_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Settings an earlier Studio kind stored past the budget cannot be reported again,
    so a refresh on a kind without settings drops them and the launch is accepted."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    model = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.gateway_alias == alias)
    )
    model.load_settings = {"llama_extra_args": ("--x", "a" * 40_000)}
    await session.commit()
    assert (await _launch(client, task, alias)).status_code == 409

    refreshed = await client.post(
        f"/settings/endpoints/{endpoint['endpoint_id']}/refresh",
        headers=as_user("dev-contributor"),
    )
    assert refreshed.status_code == 200, refreshed.text

    await session.refresh(model)
    assert model.load_settings == {}
    assert model.copied_over_budget is False
    assert (await _launch(client, task, alias)).status_code == 202


async def test_a_retry_is_refused_once_the_model_passes_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A run recorded no settings; the model now holds more than a route can copy. An
    empty copy against an empty record is no match, so the retry is refused."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    source = await _failed_self_hosted_job(client, session, task, alias)
    assert source.gateway_route.model_load_settings == {}
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(copied_over_budget=True)
    )
    await session.commit()

    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text


async def test_a_retry_admits_a_speed_only_change_and_refuses_a_changed_kv_cache_type(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A retry passes after a speed-only change and not after a KV change."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    await _state_last_load(session, alias, lanes=2, **_LAST_LOAD)
    source = await _failed_self_hosted_job(client, session, task, alias)

    # Speculative decoding, GPU memory mode and lanes change speed, not answers.
    await _state_last_load(
        session,
        alias,
        lanes=4,
        **{**_LAST_LOAD, "speculative_type": "auto", "gpu_memory_mode": "auto"},
    )
    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text

    again = await _failed_self_hosted_job(client, session, task, alias)
    await _state_last_load(session, alias, **{**_LAST_LOAD, "cache_type_kv": "q4_0"})
    refused = await client.post(f"/jobs/{again.job_id}/retry-agent", headers=headers)
    assert refused.status_code == 409, refused.text
    assert "KV cache type changed from q8_0 to q4_0" in refused.text

    changed = await _failed_self_hosted_job(client, session, task, alias)
    await _state_last_load(
        session,
        alias,
        **{**_LAST_LOAD, "cache_type_kv": "q4_0", "llama_extra_args": ()},
    )
    refused = await client.post(f"/jobs/{changed.job_id}/retry-agent", headers=headers)
    assert refused.status_code == 409, refused.text
    # The same text is stored on a queued run anyone may read, so it names the
    # arguments by fingerprint.
    was = published_load_settings(_LAST_LOAD)["llama_extra_args"]
    assert f"Extra arguments changed from {was} to none" in refused.text
    assert "--top-k" not in refused.text


async def test_a_run_frozen_with_no_load_setting_refuses_a_retry_once_the_model_has_one(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A route that recorded none ran with none, a route from before the columns
    included; on a model still holding neither it retries."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    source = await _failed_self_hosted_job(client, session, task, alias)
    assert source.gateway_route.model_load_settings == {}

    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text

    unrecorded = await _failed_self_hosted_job(client, session, task, alias)
    await _state_last_load(session, alias, cache_type_kv="q8_0")
    refused = await client.post(
        f"/jobs/{unrecorded.job_id}/retry-agent", headers=headers
    )
    assert refused.status_code == 409, refused.text
    assert "KV cache type changed from none to q8_0" in refused.text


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


async def test_self_hosted_run_freezes_compaction_on_by_default(
    client: httpx.AsyncClient, session, task, api_app, compacting_goose
) -> None:
    """With nothing asked, a model with a window freezes its agent's setting."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)

    route = await _submitted_route(client, session, task, alias)

    assert route.model_context_length == 32768
    assert route.compaction is True
    job = await session.get(JobSubmission, route.job_id)
    assert job is not None
    # The row's setting is frozen as templates; the launch fills the numbers.
    assert job.harbor_job_config["gateway_compaction"] == {
        "goose": {
            "env": {"FIXTURE_COMPACT_AT": "{compact_at}"},
            "kwargs": {},
            "reserve": 0,
            "assumed_window": None,
            "least_context": 0,
            "most_context": None,
        }
    }


async def test_self_hosted_run_freezes_compaction_off_when_asked(
    client: httpx.AsyncClient, session, task, api_app, compacting_goose
) -> None:
    """A card switched off freezes no setting and leaves the route off."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)

    route = await _submitted_route(
        client, session, task, alias, compaction={"goose": False}
    )

    assert route.model_context_length == 32768
    assert route.compaction is False
    job = await session.get(JobSubmission, route.job_id)
    assert job is not None and "gateway_compaction" not in job.harbor_job_config


async def test_a_run_group_passes_each_cards_compaction_choice_to_its_child_jobs(
    client: httpx.AsyncClient, session, users: dict[str, str], api_app, compacting_goose
) -> None:
    """The run-group launch path forwards `run.compaction`: goose switched off on a
    model with a window leaves every child job's route off and freezes no setting."""
    from run_groups_api_support import _benchmark

    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    dataset_id, _tasks = await _benchmark(session, count=2)
    await session.commit()

    created = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "all"},
            "idempotency_key": "compaction-off-group",
            "run": {
                "sandbox": {"provider": "docker"},
                "targets": [{"harness": "goose", "provider_model_id": alias}],
                "gateway": "litellm",
                "compaction": {"goose": False},
            },
        },
        headers=as_user("dev-contributor"),
    )

    assert created.status_code == 202, created.text
    routes = (await session.scalars(sa.select(JobGatewayRoute))).all()
    assert len(routes) == 2
    for route in routes:
        assert route.model_context_length == 32768
        assert route.compaction is False
        job = await session.get(JobSubmission, route.job_id)
        assert job is not None and "gateway_compaction" not in job.harbor_job_config


async def test_a_mixed_order_on_one_model_is_one_job_with_each_agents_own_setting(
    client: httpx.AsyncClient,
    session,
    task,
    api_app,
    give_compaction_setting,
    monkeypatch,
) -> None:
    """Three agents on one self-hosted model share one job and one channel; the
    config freezes a setting only under the name of an agent whose row has one."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    agents = ["goose", "opencode", "terminus-2"]
    _registry(api_app, self_hosted_harness=tuple(agents))
    # The one without: its row states no setting, whatever the registry ships.
    monkeypatch.setitem(
        PINNED_HARNESS_PROVIDER_SUPPORT,
        "opencode",
        replace(PINNED_HARNESS_PROVIDER_SUPPORT["opencode"], compaction=None),
    )
    give_compaction_setting("goose")
    threshold = {"proactive_summarization_threshold": "{compact_at}"}
    give_compaction_setting("terminus-2", kwargs=threshold)

    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": name, "provider_model_id": alias} for name in agents
            ],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert created.status_code == 202, created.text
    job = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert job is not None
    config = job.harbor_job_config
    assert [entry["name"] for entry in config["agents"]] == agents
    assert len({entry["model_name"] for entry in config["agents"]}) == 1
    assert config["gateway_channel"]["api_key_env"] == "OPENAI_API_KEY"
    assert config["gateway_compaction"] == {
        "goose": {
            "env": {"FIXTURE_COMPACT_AT": "{compact_at}"},
            "kwargs": {},
            "reserve": 0,
            "assumed_window": None,
            "least_context": 0,
            "most_context": None,
        },
        "terminus-2": {
            "env": {},
            "kwargs": threshold,
            "reserve": 0,
            "assumed_window": None,
            "least_context": 0,
            "most_context": None,
        },
    }
    route = await session.get(JobGatewayRoute, job.job_id)
    assert route is not None and route.compaction is True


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


async def test_one_agent_switched_off_in_an_order_leaves_the_other_on(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Each card's switch stands alone: the job freezes a setting only for the
    agent left on, and the route says some agent had one applied. Real rows."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    _registry(api_app, self_hosted_harness=("goose", "terminus-2"))

    created = await _two_agent_order(client, task, alias, {"terminus-2": False})

    assert created.status_code == 202, created.text
    job = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert job is not None
    assert [entry["name"] for entry in job.harbor_job_config["agents"]] == [
        "goose",
        "terminus-2",
    ]
    assert set(job.harbor_job_config["gateway_compaction"]) == {"goose"}
    route = await session.get(JobGatewayRoute, job.job_id)
    assert route is not None and route.compaction is True

    # Every card off: nothing frozen, and the route carries no window to the launch.
    both_off = await _two_agent_order(
        client, task, alias, {"goose": False, "terminus-2": False}
    )
    assert both_off.status_code == 409, both_off.text
    assert both_off.json()["detail"] == (
        "active job has incompatible intent: gateway_route"
    )


@pytest.mark.parametrize(
    "other", [{}, {"goose": False}, {"goose": False, "terminus-2": False}]
)
async def test_an_active_job_with_another_agents_choice_is_incompatible(
    client: httpx.AsyncClient, session, task, api_app, other: dict[str, bool]
) -> None:
    """The comparison is per agent: two orders that both apply compaction to some
    agent still differ when they apply it to different agents."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    _registry(api_app, self_hosted_harness=("goose", "terminus-2"))
    first = await _two_agent_order(client, task, alias, {"terminus-2": False})
    assert first.status_code == 202, first.text

    second = await _two_agent_order(client, task, alias, other)

    assert second.status_code == 409, second.text
    assert second.json()["detail"] == (
        "active job has incompatible intent: gateway_route"
    )
    # A choice that cannot apply (an agent with no setting, or not in the order)
    # is no difference: the same order replays the active job.
    same = await _two_agent_order(
        client, task, alias, {"terminus-2": False, "aider": False}
    )
    assert same.status_code == 202, same.text
    assert same.json()["job_id"] == first.json()["job_id"]


@pytest.mark.parametrize(
    ("compaction", "parameters"),
    [
        ({}, {"context_length": 32768, "compact_at": 29491}),
        ({"goose": False}, {"context_length": 32768}),
    ],
)
async def test_a_routes_record_states_compact_at_only_when_compaction_applied(
    client: httpx.AsyncClient,
    session,
    task,
    api_app,
    compacting_goose,
    compaction: dict[str, bool],
    parameters: dict[str, int],
) -> None:
    """The record reads the route `_platform_gateway_intent` froze at submit."""
    from ge_api.services.evaluation_config_lineage import (
        route_frozen_compaction,
        route_model_parameters,
        self_hosted_route_facts,
    )

    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    route = await _submitted_route(client, session, task, alias, compaction=compaction)

    assert await route_model_parameters(session, route.job_id) == parameters
    facts = await self_hosted_route_facts(session, [route.job_id])
    assert facts[route.job_id][1] == parameters
    # The record checks a trial against this copy, never today's registry row.
    frozen = await route_frozen_compaction(session, route.job_id)
    assert set(frozen or {}) == ({"goose"} if "compact_at" in parameters else set())


async def test_run_on_an_agent_without_a_setting_freezes_compaction_off(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """opencode's row states no compaction setting: on is asked, nothing applies."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    _registry(api_app, self_hosted_harness="opencode")

    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "opencode", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert created.status_code == 202, created.text
    route = await session.get(JobGatewayRoute, UUID(created.json()["job_id"]))
    assert route is not None and route.model_context_length == 32768
    assert route.compaction is False


async def test_self_hosted_run_without_a_frozen_window_freezes_compaction_off(
    client: httpx.AsyncClient, session, task, api_app, compacting_goose
) -> None:
    """A model that states no context length gets no setting, whatever is asked."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, None)

    route = await _submitted_route(client, session, task, alias)

    assert route.model_context_length is None
    assert route.compaction is False


async def test_active_job_with_the_other_compaction_choice_is_incompatible(
    client: httpx.AsyncClient, session, task, api_app, compacting_goose
) -> None:
    """A second request with another choice is refused while the first job is active."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    await _submitted_route(client, session, task, alias)

    other = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "compaction": {"goose": False},
        },
        headers=as_user("dev-contributor"),
    )

    assert other.status_code == 409, other.text
    assert other.json()["detail"] == (
        "active job has incompatible intent: gateway_route"
    )


@pytest.mark.parametrize("compaction", [{}, {"goose": False}])
async def test_a_retry_keeps_the_source_route_compaction(
    client: httpx.AsyncClient, session, task, api_app, compacting_goose, compaction
) -> None:
    """A retry copies the source route's column and its frozen settings."""
    alias = await _self_hosted_alias_with_window(client, session, api_app, 32768)
    created = await _submitted_route(
        client, session, task, alias, compaction=compaction
    )
    source = await session.get(JobSubmission, created.job_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.commit()

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert retried.status_code == 202, retried.text
    clone = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert clone is not None and clone.compaction is (compaction == {})
    # The per-agent settings ride the copied job config.
    retry = await session.get(JobSubmission, clone.job_id)
    assert retry is not None
    assert retry.harbor_job_config.get("gateway_compaction") == (
        source.harbor_job_config.get("gateway_compaction")
    )
    assert ("gateway_compaction" in retry.harbor_job_config) is (compaction == {})


def test_a_route_with_compaction_on_says_so_in_the_group_comparison() -> None:
    """The group comparison names the agents compaction was applied to."""
    from ge_api.services.run_groups import _frozen_build

    def route(**facts: object) -> JobGatewayRoute:
        """A self-hosted route row with the given facts."""
        return JobGatewayRoute(
            gateway_id="https://gateway.example",
            key_alias="ge-job-x",
            model="self-hosted/qwen/qwen3.8-27b",
            deployment_alias="sh-1a2b3c4d-qwen",
            secret_ref="secret://gateway/x",
            model_context_length=32768,
            **facts,
        )

    # The agents that had a setting applied, as the job config's frozen names.
    assert _frozen_build(route(compaction=True), ["terminus-2", "goose"]) == (
        ("compaction", "goose,terminus-2"),
        ("context_length", 32768),
    )
    # None applied reads as a route from before the switch: those digests stay.
    assert _frozen_build(route(compaction=False)) == (("context_length", 32768),)
    assert _frozen_build(route()) == (("context_length", 32768),)


def test_replacement_routes_keep_the_judge_alias() -> None:

    from ge_api.services.run_group_retries import _clone_gateway_route

    source = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias="ge-job-x",
        model="sh-1a2b3c4d-qwen",
        judge_model="sh-1a2b3c4d-gemma",
        model_quantization="UD-IQ1_M",
        judge_model_quantization="Q4_K_M",
        judge_model_context_length=128000,
        model_context_length=32768,
        model_supports_reasoning=True,
        model_default_reasoning_effort="high",
        protocol="openai_compatible",
        token_id=None,
        secret_ref="secret://gateway/x",
    )
    clone = _clone_gateway_route(source, RecordingLifecycle(), uuid4())
    assert clone is not None
    assert clone.judge_model == "sh-1a2b3c4d-gemma"
    assert clone.model == source.model
    assert clone.model_quantization == "UD-IQ1_M"
    assert clone.judge_model_quantization == "Q4_K_M"
    assert clone.judge_model_context_length == 128000
    assert clone.model_context_length == 32768
    assert clone.model_supports_reasoning is True
    assert clone.model_default_reasoning_effort == "high"


@pytest.mark.parametrize("compaction", [True, False])
def test_replacement_route_keeps_the_source_compaction(compaction: bool) -> None:
    """A run group's retry clones the route; the columns are a self-hosted route's
    as `PlatformGatewayIntent.route_row` writes them."""
    from ge_api.services.run_group_retries import _clone_gateway_route

    source = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias="ge-job-x",
        model="self-hosted/qwen/qwen3.8-27b",
        deployment_alias="sh-1a2b3c4d-qwen",
        model_context_length=32768,
        compaction=compaction,
        protocol="openai_compatible",
        token_id=None,
        secret_ref="secret://gateway/x",
    )

    clone = _clone_gateway_route(source, RecordingLifecycle(), uuid4())

    assert clone is not None and clone.compaction is compaction


@pytest.mark.parametrize(
    ("target_ordinal", "kept"), [(0, {"goose"}), (1, set()), (2, {"terminus-2"})]
)
def test_a_retry_of_one_agent_keeps_only_that_agents_compaction(
    target_ordinal: int, kept: set[str]
) -> None:
    """A retry narrows a mixed job to one agent, so its config and route state that
    agent's compaction alone: `task_job_config` froze goose and terminus-2 here."""
    from ge_api.db.tables import RunGroupAttemptSlot
    from ge_api.services.run_group_retries import (
        HARBOR_RUN_KIND,
        _build_frozen_replacement,
    )

    setting = {
        "env": {"FIXTURE_COMPACT_AT": "{compact_at}"},
        "kwargs": {},
        "reserve": 0,
        "assumed_window": None,
        "least_context": 0,
        "most_context": None,
    }
    source = JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        environment="docker",
        harbor_job_config={
            "agents": [{"name": "goose"}, {"name": "opencode"}, {"name": "terminus-2"}],
            "gateway_compaction": {"goose": setting, "terminus-2": setting},
        },
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.example",
            key_alias="ge-job-x",
            model="self-hosted/qwen/qwen3.8-27b",
            deployment_alias="sh-1a2b3c4d-qwen",
            model_context_length=32768,
            compaction=True,
            protocol="openai_compatible",
            token_id=None,
            secret_ref="secret://gateway/x",
        ),
    )
    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=target_ordinal)

    retry = _build_frozen_replacement(source, slot, 0, RecordingLifecycle())

    assert set(retry.harbor_job_config.get("gateway_compaction", {})) == kept
    assert ("gateway_compaction" in retry.harbor_job_config) is bool(kept)
    assert retry.gateway_route is not None
    assert retry.gateway_route.compaction is bool(kept)
    # The source job is left as it was frozen.
    assert set(source.harbor_job_config["gateway_compaction"]) == {
        "goose",
        "terminus-2",
    }


async def test_roster_flags_agents_that_take_a_compaction_setting(
    client: httpx.AsyncClient, users: dict[str, str], api_app, compacting_goose
) -> None:
    """The roster says which agents take a setting and the range it lands on."""
    roster = await client.get("/agents", headers=as_user("dev-contributor"))

    assert roster.status_code == 200, roster.text
    rows = {row["name"]: row for row in roster.json()["items"]}
    assert rows["goose"]["compaction"] is True
    # The real Claude Code row: the form offers its switch only inside this range.
    assert rows["claude-code"]["compaction_least_context"] == 74_445
    assert rows["claude-code"]["compaction_most_context"] == 185_555
    assert rows["swe-agent"].get("compaction_most_context") is None
    assert rows["swe-agent"]["compaction"] is False
    assert rows["oracle"]["compaction"] is False


async def test_unknown_gguf_quantization_is_visible_but_cannot_run(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    model = endpoint["models"][0]
    alias = model["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(model_format="gguf", quantization=None)
    )
    await session.commit()

    settings = await client.get(
        "/settings/endpoints", headers=as_user("dev-contributor")
    )
    stored = next(
        item
        for endpoint_row in settings.json()
        for item in endpoint_row["models"]
        if item["gateway_alias"] == alias
    )
    assert stored["model_format"] == "gguf" and stored["quantization"] is None

    roster = await client.get("/agents", headers=as_user("dev-contributor"))
    goose = next(row for row in roster.json()["items"] if row["name"] == "goose")
    assert alias not in (goose["self_hosted_models"] or {}).get("choices", [])
    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "quantization is unknown" in refused.text


async def test_a_silent_connector_takes_its_models_off_the_run_surface(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    roster = await client.get("/agents", headers=headers)
    goose = next(r for r in roster.json()["items"] if r["name"] == "goose")
    assert alias in goose["self_hosted_models"]["choices"]

    # Three missed heartbeats: still status=connected, no longer live.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint["endpoint_id"]))
        .values(last_seen_at=datetime.now(UTC) - timedelta(minutes=10))
    )
    await session.commit()
    roster = await client.get("/agents", headers=headers)
    goose = next(r for r in roster.json()["items"] if r["name"] == "goose")
    assert goose["self_hosted_models"] is None
    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=headers,
    )
    assert refused.status_code == 409 and "connected endpoints" in refused.text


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


async def test_retry_refuses_when_alias_now_serves_another_quantization(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(model_format="gguf", quantization="UD-IQ1_M")
    )
    await session.commit()
    source = await _failed_self_hosted_job(client, session, task, alias)
    assert source.gateway_route.model_quantization == "UD-IQ1_M"

    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(quantization="UD-Q4_K_XL")
    )
    await session.commit()
    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "quantization changed" in refused.text


async def test_agent_retry_readmits_the_frozen_self_hosted_alias(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    live = await _failed_self_hosted_job(client, session, task, alias)
    retried = await client.post(f"/jobs/{live.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text
    route = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert route is not None
    assert (route.model, route.deployment_alias) == (
        self_hosted_canonical_model(endpoint["models"][0]["model_id"]),
        alias,
    )

    # The endpoint goes silent: still status=connected, no longer live.
    silent = await _failed_self_hosted_job(client, session, task, alias)
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint["endpoint_id"]))
        .values(last_seen_at=datetime.now(UTC) - timedelta(minutes=10))
    )
    await session.commit()
    refused = await client.post(f"/jobs/{silent.job_id}/retry-agent", headers=headers)
    assert refused.status_code == 409, refused.text
    # Still listed, only unchecked: the refusal names the endpoint to refresh.
    assert "has not been checked recently or is disconnected" in refused.text
    assert endpoint["label"] in refused.text

    # Revoked outright: the deleted deployment is never copied into a retry.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint["endpoint_id"]))
        .values(last_seen_at=datetime.now(UTC))
    )
    await session.commit()
    revoked_source = await _failed_self_hosted_job(client, session, task, alias)
    revoked = await client.delete(
        f"/settings/endpoints/{endpoint['endpoint_id']}", headers=headers
    )
    assert revoked.status_code == 200, revoked.text
    refused = await client.post(
        f"/jobs/{revoked_source.job_id}/retry-agent", headers=headers
    )
    assert refused.status_code == 409 and "no longer served" in refused.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == revoked_source.job_id)
        )
        == 0
    )


async def test_retries_refuse_a_judge_alias_that_lost_its_certification(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    from ge_api.db.tables import EndpointModel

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
        f"/settings/endpoints/{endpoint['endpoint_id']}/models/{judge_alias}/certify-judge",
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
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    # The judge model's certification is withdrawn (a re-probe changed it).
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=None)
    )
    await session.commit()

    refused = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert refused.status_code == 409, refused.text
    assert "not certified" in refused.text


def test_liveness_is_heartbeat_for_relay_and_probe_age_for_public() -> None:
    from types import SimpleNamespace

    from ge_api.services.endpoints import endpoint_is_live
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

    now = datetime.now(UTC)

    def row(**kw):
        base = dict(
            revoked_at=None,
            status=EndpointStatus.CONNECTED,
            access=EndpointAccess.RELAY,
            last_seen_at=now,
            last_probe_at=now,
        )
        base.update(kw)
        return SimpleNamespace(**base)

    assert endpoint_is_live(row(), now)
    assert not endpoint_is_live(row(last_seen_at=now - timedelta(minutes=4)), now)
    assert endpoint_is_live(
        row(access=EndpointAccess.PUBLIC_URL, last_seen_at=None), now
    )
    assert not endpoint_is_live(
        row(
            access=EndpointAccess.PUBLIC_URL,
            last_probe_at=now - timedelta(minutes=31),
        ),
        now,
    )
    assert not endpoint_is_live(row(status=EndpointStatus.DISCONNECTED), now)
    from ge_api.services.endpoints import effective_status

    assert effective_status(row(), now) is EndpointStatus.CONNECTED
    assert (
        effective_status(row(last_seen_at=now - timedelta(minutes=4)), now)
        is EndpointStatus.DISCONNECTED
    )
    assert (
        effective_status(row(access=EndpointAccess.PUBLIC_URL, last_seen_at=None), now)
        is EndpointStatus.CONNECTED
    )
    # Connected again but not yet probed since: the old catalog is not offered.
    assert not endpoint_is_live(row(last_probe_at=None), now)


async def test_another_users_live_alias_is_neither_runnable_nor_offered(
    client: httpx.AsyncClient, session, task, api_app, users: dict[str, str]
) -> None:
    """`owned_alias_facts` scopes by user, so A's live alias is B's stranger."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = next(
        m["gateway_alias"]
        for m in endpoint["models"]
        if m["model_id"].startswith("qwen")
    )
    task.visibility = TaskVisibility.BENCHMARK
    await session.flush()

    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-lab"),
    )
    assert refused.status_code == 409, refused.text
    assert "connected endpoints" in refused.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.submitted_by == "dev-lab")
        )
        == 0
    )

    stranger = await client.get("/agents", headers=as_user("dev-lab"))
    rows = stranger.json()["items"]
    assert rows and all(row["self_hosted_models"] is None for row in rows)

    # The alias really is live right now; only its owner may name it.
    owner = await client.get("/agents", headers=as_user("dev-contributor"))
    goose = next(r for r in owner.json()["items"] if r["name"] == "goose")
    assert alias in goose["self_hosted_models"]["choices"]


async def test_a_self_hosted_judge_without_the_gateway_is_refused(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A self-hosted judge grades through the platform key or not at all."""
    endpoint = await _connected_endpoint(client, api_app)
    judge_alias = next(
        m["gateway_alias"] for m in endpoint["models"] if m["model_id"] == "gemma-4-2b"
    )

    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "a self-hosted judge requires the platform gateway route" in refused.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_an_own_key_cli_order_with_a_self_hosted_judge_keeps_the_refusal(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> None:
    """The own-key redirect never gives the agent key a gateway judge alias (TM-26)."""
    endpoint = await _connected_endpoint(client, api_app)
    judge_alias = next(
        m["gateway_alias"] for m in endpoint["models"] if m["model_id"] == "gemma-4-2b"
    )

    class Judge:
        """A judge transport that always answers pass."""

        async def post(self, url, *, headers, json_body):
            """Return a passing verdict for any request."""
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint['endpoint_id']}/models/{judge_alias}/certify-judge",
        headers=as_user("dev-contributor"),
    )
    assert certified.status_code == 200, certified.text
    credential = await _own_key(api_app, session, tmp_path)

    refused = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
        env={"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
    )

    assert refused.status_code == 409, refused.text
    assert "a self-hosted judge requires the platform gateway route" in refused.text
    for table in (JobSubmission, JobGatewayRoute):
        count = sa.select(sa.func.count()).select_from(table)
        assert await session.scalar(count) == 0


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


async def test_a_regrade_switches_from_a_self_hosted_judge_to_a_credentialed_one(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> None:
    """445: "select a different judge of any nature". The replacement drops the
    source's route, so the agent's self-hosted model need not be loaded to grade."""
    trial, _, credential_id = await _self_hosted_grading_source(
        client, session, task, api_app, tmp_path
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": {"REWARDKIT_JUDGE": "openrouter/x-ai/grok-4"},
            "judge_credential_id": credential_id,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == UUID(response.json()["job_id"]))
        .options(
            selectinload(JobSubmission.gateway_route),
            selectinload(JobSubmission.credentials),
            selectinload(JobSubmission.env),
        )
    )
    assert replacement is not None and replacement.gateway_route is None
    assert [str(row.credential_id) for row in replacement.credentials] == [
        credential_id
    ]
    assert {row.name: row.value for row in replacement.env}["REWARDKIT_JUDGE"] == (
        "openrouter/x-ai/grok-4"
    )


async def test_grading_retry_refuses_a_judge_alias_that_lost_its_certification(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> None:
    """`_readmit_self_hosted_route` guards the regrade path, not only retry-agent."""
    from ge_api.db.tables import EndpointModel

    trial, judge_alias, credential_id = await _self_hosted_grading_source(
        client, session, task, api_app, tmp_path
    )
    headers = as_user("dev-contributor")
    combined = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"judge_credential_id": credential_id},
        headers=headers,
    )
    assert combined.status_code == 409, combined.text
    assert "cannot be combined with a judge credential" in combined.text
    # CodeRabbit outside-diff on PR 431: the refusal names the route's own kind.
    assert "a self-hosted judge grades" in combined.text
    # A re-probe withdrew the judge certification while the evidence sat.
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=None)
    )
    await session.flush()

    refused = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=headers
    )
    assert refused.status_code == 409, refused.text
    assert "not certified" in refused.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_a_regrade_keeping_its_judge_carries_no_agent_model(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> None:
    """An unchanged judge cloned the agent's whole route, so a regrade was refused
    (and the worker loaded the model) when only the agent's alias was gone."""
    from ge_api.db.tables import EndpointModel

    trial, judge_alias, _ = await _self_hosted_grading_source(
        client, session, task, api_app, tmp_path
    )
    source = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == trial.job_id)
        .options(selectinload(JobSubmission.gateway_route))
    )
    assert source is not None and source.gateway_route is not None
    agent_alias = source.gateway_route.entry_model
    assert agent_alias != judge_alias
    # The agent's model left the endpoint's listing; the judge is still served.
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == agent_alias)
        .values(disappeared_at=datetime.now(UTC))
    )
    # A judge with a Studio load setting must not read as drift from a frozen None.
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(load_cache_type_kv="q8_0")
    )
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    replacement = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == UUID(response.json()["job_id"]))
        .options(selectinload(JobSubmission.gateway_route))
    )
    assert replacement is not None and replacement.gateway_route is not None
    route = replacement.gateway_route
    assert (route.model, route.judge_model, route.entry_model) == (
        judge_alias,
        judge_alias,
        judge_alias,
    )
    assert route.model_load_settings == {"cache_type_kv": "q8_0"}


async def test_a_regrade_keeping_its_judge_rebuilds_on_the_current_gateway(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> None:
    """The judge-only key is fresh, so a source on an older gateway
    rebuilds on the current one, as a switched judge (445) does."""
    trial, judge_alias, _ = await _self_hosted_grading_source(
        client, session, task, api_app, tmp_path
    )
    source = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == trial.job_id)
        .options(selectinload(JobSubmission.gateway_route))
    )
    assert source is not None and source.gateway_route is not None
    source.gateway_route.gateway_id = "https://retired-gateway.example"
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None and route.judge_model == judge_alias
    lifecycle = api_app.state.services.gateway_route_lifecycle
    assert route.gateway_id == lifecycle.gateway_id


async def test_a_regrade_keeping_its_judge_refuses_what_cannot_serve_that_judge(
    client: httpx.AsyncClient, session, task, api_app, tmp_path
) -> None:
    """The judge-only route keeps the clone's guards: a silent judge endpoint and a
    missing gateway each refuse with their own reason."""
    from ge_api.db.tables import ModelEndpoint

    trial, _, _ = await _self_hosted_grading_source(
        client, session, task, api_app, tmp_path
    )
    headers = as_user("dev-contributor")
    url = f"/trials/{trial.trial_id}/retry-grading"
    await session.execute(
        sa.update(ModelEndpoint).values(
            last_seen_at=datetime.now(UTC) - timedelta(minutes=10)
        )
    )
    await session.commit()
    silent = await client.post(url, headers=headers)
    assert silent.status_code == 409, silent.text
    assert "has not been checked recently or is disconnected" in silent.text

    api_app.state.services = dataclasses.replace(
        api_app.state.services, gateway_route_lifecycle=None
    )
    gone = await client.post(url, headers=headers)
    assert gone.status_code == 409, gone.text
    assert "platform gateway route is unavailable" in gone.text


async def test_the_roster_drops_self_hosted_models_without_the_platform_gateway(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """`platform_gateway_available` gates the offer: no route, no aliases."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    headers = as_user("dev-contributor")
    roster = await client.get("/agents", headers=headers)
    goose = next(r for r in roster.json()["items"] if r["name"] == "goose")
    assert alias in goose["self_hosted_models"]["choices"]

    api_app.state.services = dataclasses.replace(
        api_app.state.services, gateway_route_lifecycle=None
    )
    roster = await client.get("/agents", headers=headers)
    rows = roster.json()["items"]
    assert rows and all(row["self_hosted_models"] is None for row in rows)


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


async def test_submission_queues_an_unloaded_studio_target_for_the_worker_to_load(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """Codex (PR 430): the worker loads on admission, so submit must accept."""
    alias = "sh-00000020-model"
    await _studio_endpoint(session, alias=alias, parallel_slots=None, loaded=None)
    accepted = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["status"] == "pending"


async def test_submission_queues_even_when_trials_exceed_the_loaded_lanes(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    alias = "sh-00000021-model"
    await _studio_endpoint(session, alias=alias, parallel_slots=1, loaded=True)
    accepted = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "n_attempts": 5,
        },
        headers=as_user("dev-contributor"),
    )
    assert accepted.status_code == 202, accepted.text
    job = await session.get(JobSubmission, UUID(accepted.json()["job_id"]))
    assert job is not None and job.status == RunStatus.PENDING


async def test_retry_readmission_allows_an_unloaded_studio_route(
    session, users
) -> None:
    """Codex (PR 430): a load failure leaves the endpoint unloaded, so the
    retry clone must be readmitted for admission to load it again."""
    from ge_api.services.endpoints import self_hosted_route_refusal

    alias = "sh-00000030-model"
    await _studio_endpoint(session, alias=alias, parallel_slots=None, loaded=False)

    assert (
        await self_hosted_route_refusal(
            session, user_id="dev-contributor", model=alias, judge_model=None
        )
        is None
    )


async def test_retry_readmission_still_refuses_an_unloaded_llamacpp_route(
    session, users
) -> None:
    """llama.cpp has no load API, so an unloaded route there still refuses."""
    from ge_api.services.endpoints import self_hosted_route_refusal

    alias = "sh-00000031-model"
    await _studio_endpoint(
        session,
        alias=alias,
        parallel_slots=None,
        loaded=False,
        server_kind=ServerKind.LLAMACPP,
    )

    reason = await self_hosted_route_refusal(
        session, user_id="dev-contributor", model=alias, judge_model=None
    )

    assert reason == "load the model on studio-box before launching"


async def test_a_retry_of_a_legacy_alias_run_still_resolves(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    from ge_core.models.self_hosted import legacy_gateway_alias

    endpoint = await _connected_endpoint(client, api_app)
    endpoint_id = UUID(endpoint["endpoint_id"])
    # A `publisher/model` id: its legacy name carries the digest.
    model_id = next(m["model_id"] for m in endpoint["models"] if "/" in m["model_id"])
    legacy = legacy_gateway_alias(endpoint_id, model_id)
    # A row named before the quant scheme, and a finished run frozen on that name.
    await session.execute(
        sa.update(EndpointModel)
        .where(
            EndpointModel.endpoint_id == endpoint_id,
            EndpointModel.model_id == model_id,
        )
        .values(gateway_alias=legacy)
    )
    await session.commit()
    source = await _failed_self_hosted_job(client, session, task, legacy)
    source.gateway_route.released_at = datetime.now(UTC)
    await session.commit()

    headers = as_user("dev-contributor")
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    moved = next(m for m in refreshed.json()["models"] if m["model_id"] == model_id)
    assert moved["gateway_alias"] != legacy

    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)
    assert retried.status_code == 202, retried.text
    route = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    # The frozen entry is kept; the gateway still registers the legacy name.
    assert route is not None
    assert (route.model, route.deployment_alias) == (
        self_hosted_canonical_model(model_id),
        legacy,
    )


async def test_a_route_admitted_under_its_alias_still_retries(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A route from before 2026-10-06 names the alias as its model and no entry."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    source = await _failed_self_hosted_job(client, session, task, alias)
    source.gateway_route.model = alias
    source.gateway_route.deployment_alias = None
    await session.commit()
    assert source.gateway_route.entry_model == alias

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text
    route = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert route is not None
    assert (route.model, route.deployment_alias) == (alias, None)

    # Its entry is still found by the alias: a silent endpoint refuses the retry.
    silent = await _failed_self_hosted_job(client, session, task, alias)
    silent.gateway_route.model = alias
    silent.gateway_route.deployment_alias = None
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint["endpoint_id"]))
        .values(last_seen_at=datetime.now(UTC) - timedelta(minutes=10))
    )
    await session.commit()
    refused = await client.post(
        f"/jobs/{silent.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert refused.status_code == 409, refused.text
    assert "has not been checked recently or is disconnected" in refused.text


async def test_submission_freezes_the_models_reasoning_facts_on_the_route(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    # The columns a Studio refresh writes from the recorded loaded /v1/status.
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(
            supports_reasoning=True,
            reasoning_efforts=["low", "medium", "high", "xhigh"],
            default_reasoning_effort="high",
        )
    )
    await session.commit()
    source = await _failed_self_hosted_job(client, session, task, alias)
    route = source.gateway_route
    assert route.model_supports_reasoning is True
    assert route.model_default_reasoning_effort == "high"

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text
    clone = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert clone is not None and clone.model_supports_reasoning is True
    assert clone.model_default_reasoning_effort == "high"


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


async def test_submission_freezes_the_models_sampling_and_a_retry_keeps_it(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """The route, the job read and a retry's route carry the values at submission."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    saved = await _set_sampling(
        client, endpoint, alias, {"temperature": 0.6, "top_p": 0.95}
    )
    assert saved.status_code == 200, saved.text

    source = await _failed_self_hosted_job(client, session, task, alias)

    assert source.gateway_route.model_sampling == {"temperature": 0.6, "top_p": 0.95}
    read = await client.get(
        f"/jobs/{source.job_id}", headers=as_user("dev-contributor")
    )
    assert read.json()["model_sampling"] == {"temperature": 0.6, "top_p": 0.95}
    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text
    clone = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert clone is not None
    assert clone.model_sampling == {"temperature": 0.6, "top_p": 0.95}


async def test_a_model_without_sampling_freezes_none_which_reads_as_the_default(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """No values set freezes none, and the job read returns null."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]

    source = await _failed_self_hosted_job(client, session, task, alias)

    assert source.gateway_route.model_sampling is None
    read = await client.get(
        f"/jobs/{source.job_id}", headers=as_user("dev-contributor")
    )
    assert read.json()["model_sampling"] is None


async def test_retry_refuses_when_the_models_sampling_changed_since_the_run(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A retry is refused, naming both values, once the model's sampling differs."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await _set_sampling(client, endpoint, alias, {"temperature": 0.6})
    source = await _failed_self_hosted_job(client, session, task, alias)

    changed = await _set_sampling(client, endpoint, alias, {"temperature": 1.0})
    assert changed.status_code == 200, changed.text
    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert "sampling changed" in refused.text
    assert "temperature 0.6" in refused.text
    assert "temperature 1" in refused.text


async def test_a_run_frozen_before_sampling_existed_refuses_a_retry_once_it_is_set(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A route with no frozen values is refused once the model has some."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    source = await _failed_self_hosted_job(client, session, task, alias)

    await _set_sampling(client, endpoint, alias, {"top_k": 20})
    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert "from the server default to top_k 20" in refused.text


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


async def test_submission_freezes_the_reasoning_literal_and_a_retry_checks_it(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A model with a switch freezes `on` unasked; once the owner turns it off a
    retry is refused naming both values, and a new run freezes `off`."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await _state_reasoning_switch(session, alias)

    source = await _failed_self_hosted_job(client, session, task, alias)

    assert source.gateway_route.model_sampling == {"reasoning": "on"}
    read = await client.get(
        f"/jobs/{source.job_id}", headers=as_user("dev-contributor")
    )
    assert read.json()["model_sampling"] == {"reasoning": "on"}
    off = await _set_sampling(client, endpoint, alias, {"reasoning": "off"})
    assert off.status_code == 200, off.text
    assert off.json()["sampling"] == {"reasoning": "off"}
    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert refused.status_code == 409, refused.text
    assert "sampling changed from reasoning on to reasoning off" in refused.text
    fresh = await _failed_self_hosted_job(client, session, task, alias)
    assert fresh.gateway_route.model_sampling == {"reasoning": "off"}


async def test_a_run_frozen_before_reasoning_was_recorded_retries_while_it_is_on(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A route that froze no reasoning ran with thinking on: it retries while the
    model is `on`, and is refused once the owner turned it `off`."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    source = await _failed_self_hosted_job(client, session, task, alias)
    # A second run from before the change: a job's retry answers once per source.
    other = await _failed_self_hosted_job(client, session, task, alias)
    assert source.gateway_route.model_sampling is None
    assert other.gateway_route.model_sampling is None

    await _state_reasoning_switch(session, alias)
    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text

    # The retry is unfinished, so finish it before the owner may change the model.
    clone = await session.get(JobSubmission, UUID(retried.json()["job_id"]))
    assert clone is not None
    clone.status = RunStatus.FAILED
    clone.finished_at = datetime.now(UTC)
    await session.commit()
    off = await _set_sampling(client, endpoint, alias, {"reasoning": "off"})
    assert off.status_code == 200, off.text
    refused = await client.post(
        f"/jobs/{other.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert "from the server default to reasoning off" in refused.text


async def test_reasoning_off_is_refused_on_a_model_whose_template_always_reasons(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """An always-on model lists reasoning with `on` alone and refuses `off`."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(
            supports_reasoning=True,
            reasoning_style="enable_thinking",
            reasoning_always_on=True,
        )
    )
    await session.commit()
    listed = await client.get("/settings/endpoints", headers=as_user("dev-contributor"))
    model = listed.json()[0]["models"][0]
    fields = {field["name"]: field for field in model["sampling_fields"]}
    assert fields["reasoning"]["choices"] == ["on"]
    assert model["sampling"] == {"reasoning": "on"}

    refused = await _set_sampling(client, endpoint, alias, {"reasoning": "off"})

    assert refused.status_code == 409, refused.text
    assert "reasoning cannot be set" in refused.text


async def test_reasoning_is_refused_on_a_model_whose_server_reports_no_switch(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Without a reported switch the model has no reasoning field and takes none."""
    endpoint = await _connected_endpoint(client, api_app)
    model = endpoint["models"][0]
    assert "reasoning" not in {field["name"] for field in model["sampling_fields"]}

    refused = await _set_sampling(
        client, endpoint, model["gateway_alias"], {"reasoning": "off"}
    )

    assert refused.status_code == 409, refused.text
    assert "no reasoning switch" in refused.text


async def test_sampling_cannot_change_while_a_run_on_the_model_is_unfinished(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A pending run blocks a change, the same values are accepted, and a
    finished run frees it."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await _set_sampling(client, endpoint, alias, {"temperature": 0.6})
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text

    refused = await _set_sampling(client, endpoint, alias, {"temperature": 1.0})
    assert refused.status_code == 409, refused.text
    assert "unfinished run" in refused.text
    same = await _set_sampling(client, endpoint, alias, {"temperature": 0.6})
    assert same.status_code == 200, same.text

    job = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert job is not None
    job.status = RunStatus.CANCELLED
    job.finished_at = datetime.now(UTC)
    await session.commit()
    allowed = await _set_sampling(client, endpoint, alias, {"temperature": 1.0})
    assert allowed.status_code == 200, allowed.text


async def test_an_anthropic_route_records_only_the_sampling_its_protocol_carries(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Top-k never reaches the server on the Anthropic route, so a Claude Code
    run does not record it, and its retry is not refused for the model's top-k."""
    _registry(api_app, self_hosted_harness="claude-code")
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await _set_sampling(client, endpoint, alias, {"temperature": 0.6, "top_k": 20})

    source = await _failed_self_hosted_job(
        client, session, task, alias, harness="claude-code"
    )

    assert source.gateway_route.protocol == "anthropic_compatible"
    assert source.gateway_route.model_sampling == {"temperature": 0.6}
    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text


async def test_a_regrade_onto_a_self_hosted_judge_freezes_that_judges_sampling(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """The judge-only route names the judge as its model, so it must freeze the
    judge's sampling or admission would refuse it as changed."""
    from ge_api.services.endpoints import self_hosted_route_refusal
    from ge_api.services.jobs import _regrade_judge_route

    endpoint = await _connected_endpoint(client, api_app)
    judge_alias = endpoint["models"][0]["gateway_alias"]
    await _set_sampling(client, endpoint, judge_alias, {"temperature": 0.2})
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=datetime.now(UTC), context_length=64000)
    )
    await session.commit()

    route = await _regrade_judge_route(
        session,
        None,
        wired,
        uuid4(),
        user_id="dev-contributor",
        judge_selector=f"openai/{judge_alias}",
        may_spend_owner_keys=False,
    )

    assert route is not None and route.model == route.judge_model == judge_alias
    assert route.model_context_length == 64000
    assert route.judge_model_context_length == 64000
    assert route.model_sampling == {"temperature": 0.2}
    assert route.judge_model_sampling == {"temperature": 0.2}
    refusal = await self_hosted_route_refusal(
        session,
        user_id="dev-contributor",
        model=route.model,
        judge_model=route.judge_model,
        model_sampling=route.model_sampling,
        judge_model_sampling=route.judge_model_sampling,
        protocol=route.protocol,
        require_snapshot_match=True,
    )
    assert refusal is None


async def test_a_regrade_onto_a_self_hosted_judge_freezes_that_judges_load_settings(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """The judge-only route names the judge as its model, so it must freeze the
    judge's load settings or admission would refuse it as changed."""
    from ge_api.services.endpoints import self_hosted_route_refusal
    from ge_api.services.jobs import _regrade_judge_route

    endpoint = await _connected_endpoint(client, api_app)
    judge_alias = endpoint["models"][0]["gateway_alias"]
    await _state_last_load(session, judge_alias, lanes=2, **_LAST_LOAD)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    route = await _regrade_judge_route(
        session,
        None,
        wired,
        uuid4(),
        user_id="dev-contributor",
        judge_selector=f"openai/{judge_alias}",
        may_spend_owner_keys=False,
    )

    assert route is not None and route.model == judge_alias
    assert route.model_load_settings == _LAST_LOAD
    assert route.model_parallel_slots == 2
    refusal = await self_hosted_route_refusal(
        session,
        user_id="dev-contributor",
        model=route.model,
        judge_model=route.judge_model,
        model_sampling=route.model_sampling,
        judge_model_sampling=route.judge_model_sampling,
        model_load_settings=route.model_load_settings,
        protocol=route.protocol,
        require_snapshot_match=True,
    )
    assert refusal is None


async def test_sampling_cannot_change_while_a_run_uses_the_model_as_its_judge(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A judge's requests take the deployment's sampling too, so an unfinished
    run grading with the model blocks a change like one running on it."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = next(
        m["gateway_alias"]
        for m in endpoint["models"]
        if m["model_id"].startswith("qwen")
    )
    judge_alias = next(
        m["gateway_alias"] for m in endpoint["models"] if m["model_id"] == "gemma-4-2b"
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text

    refused = await _set_sampling(client, endpoint, judge_alias, {"temperature": 0.2})

    assert refused.status_code == 409, refused.text
    assert "unfinished run" in refused.text


async def test_a_self_hosted_judges_sampling_is_frozen_and_checked_on_retry(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """The judge's deployment samples the grading calls, so its values are frozen
    beside the agent model's and a retry is refused once they differ."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = next(
        m["gateway_alias"]
        for m in endpoint["models"]
        if m["model_id"].startswith("qwen")
    )
    judge_alias = next(
        m["gateway_alias"] for m in endpoint["models"] if m["model_id"] == "gemma-4-2b"
    )

    async def certify() -> None:
        """Certify the judge the way a passed certify-judge call records it."""
        await session.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.gateway_alias == judge_alias)
            .values(judge_certified_at=datetime.now(UTC))
        )
        await session.commit()

    await _set_sampling(client, endpoint, judge_alias, {"temperature": 0.2})
    await certify()
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    assert created.json()["model_sampling"] is None
    assert created.json()["judge_model_sampling"] == {"temperature": 0.2}
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert source is not None
    assert source.gateway_route.judge_model_sampling == {"temperature": 0.2}
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.commit()

    changed = await _set_sampling(client, endpoint, judge_alias, {"temperature": 0.5})
    assert changed.status_code == 200, changed.text
    await certify()
    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert f"self-hosted judge {judge_alias} sampling changed" in refused.text
    assert "temperature 0.2" in refused.text and "temperature 0.5" in refused.text


async def test_judge_context_is_frozen_retried_and_checked_for_drift(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Judge context survives direct retries and refuses a changed serving window."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = next(
        m["gateway_alias"]
        for m in endpoint["models"]
        if m["model_id"].startswith("qwen")
    )
    judge_alias = next(
        m["gateway_alias"] for m in endpoint["models"] if m["model_id"] == "gemma-4-2b"
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(context_length=128000, judge_certified_at=datetime.now(UTC))
    )
    await session.commit()
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert source is not None
    assert source.gateway_route.judge_model_context_length == 128000
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.commit()
    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text
    clone = await session.get(JobSubmission, UUID(retried.json()["job_id"]))
    assert clone is not None
    assert clone.gateway_route.judge_model_context_length == 128000
    clone.status = RunStatus.FAILED
    clone.failure_stage = "agent"
    clone.failure_reason = "runner_transport"
    clone.failure_retryable = True
    clone.finished_at = datetime.now(UTC)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(context_length=4096)
    )
    await session.commit()
    refused = await client.post(
        f"/jobs/{clone.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert refused.status_code == 409, refused.text
    assert (
        f"self-hosted judge {judge_alias} context window changed from 128000 to 4096"
        in refused.text
    )


async def test_a_launch_is_refused_on_a_model_whose_stated_build_was_rejected(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """The server stated a build outside the vocabulary: the owner's declaration does
    not stand in for it, so the launch is refused as an unknown build."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(
            model_format="gguf",
            quantization=None,
            declared_quantization="Q4_K_M",
            quantization_unrecognized=True,
        )
    )
    await session.commit()

    refused = await _launch(client, task, alias)

    assert refused.status_code == 409, refused.text
    assert "quantization is unknown" in refused.text


async def _mark_judge(session, judge_alias: str, **values: Any) -> None:
    """Certify the judge alias and apply `values` to its model row."""
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=datetime.now(UTC), **values)
    )
    await session.commit()


async def _launch_with_judge(client, task, alias: str, judge_alias: str):
    """Submit one goose job on `alias`, graded by the self-hosted `judge_alias`."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=as_user("dev-contributor"),
    )


async def _agent_and_judge_aliases(client, api_app) -> tuple[str, str]:
    """The connected endpoint's qwen alias (agent) and gemma alias (judge)."""
    endpoint = await _connected_endpoint(client, api_app)
    models = endpoint["models"]
    alias = next(m["gateway_alias"] for m in models if m["model_id"].startswith("qwen"))
    judge = next(m["gateway_alias"] for m in models if m["model_id"] == "gemma-4-2b")
    return alias, judge


async def test_a_launch_is_refused_on_a_judge_marked_over_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A judge's settings are copied like a model's, so a mark on the judge refuses
    the launch, and clearing the mark admits it again."""
    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, copied_over_budget=True)

    refused = await _launch_with_judge(client, task, alias, judge)
    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text

    await _mark_judge(session, judge, copied_over_budget=False)
    assert (await _launch_with_judge(client, task, alias, judge)).status_code == 202


async def test_a_regrade_onto_a_judge_marked_over_the_copied_budget_is_refused(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """The judge-only route copies the judge's load settings; a mark on the judge
    refuses the switch instead of freezing the cleared, empty settings."""
    from ge_api.services.endpoints import OVER_COPIED_BUDGET_REFUSAL
    from ge_api.services.jobs import JobSubmissionRefused, _regrade_judge_route

    _, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, copied_over_budget=True)

    with pytest.raises(JobSubmissionRefused) as refused:
        await _regrade_judge_route(
            session,
            None,
            wired,
            uuid4(),
            user_id="dev-contributor",
            judge_selector=f"openai/{judge}",
            may_spend_owner_keys=False,
        )

    assert str(refused.value) == OVER_COPIED_BUDGET_REFUSAL


async def test_a_retry_is_refused_once_its_judge_passes_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A run graded by a judge that was in budget at launch is not retried once a
    probe marks that judge over it, as with the agent model."""
    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge)
    created = await _launch_with_judge(client, task, alias, judge)
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await _mark_judge(session, judge, copied_over_budget=True)

    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text


async def test_route_admission_refuses_a_judge_marked_over_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """The one admission check every caller shares (retry, regrade, the worker's
    Studio admission) refuses a marked judge beside an in-budget model."""
    from ge_api.services.endpoints import (
        OVER_COPIED_BUDGET_REFUSAL,
        self_hosted_route_refusal,
    )

    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge)
    assert (
        await self_hosted_route_refusal(
            session, user_id="dev-contributor", model=alias, judge_model=judge
        )
        is None
    )
    await _mark_judge(session, judge, copied_over_budget=True)

    refusal = await self_hosted_route_refusal(
        session, user_id="dev-contributor", model=alias, judge_model=judge
    )

    assert refusal == OVER_COPIED_BUDGET_REFUSAL


async def test_a_launch_is_refused_on_a_judge_whose_build_is_unknown(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A GGUF judge with no known build would grade on an unpinned one, so a launch
    naming it is refused even when its certificate was proven earlier."""
    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, model_format="gguf", quantization=None)

    refused = await _launch_with_judge(client, task, alias, judge)

    assert refused.status_code == 409, refused.text
    assert "judge quantization is unknown" in refused.text


async def test_a_regrade_onto_a_judge_whose_build_is_unknown_is_refused(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """The judge-only route would freeze no build for the judge it names."""
    from ge_api.services.jobs import JobSubmissionRefused, _regrade_judge_route

    _, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, model_format="gguf", quantization=None)

    with pytest.raises(JobSubmissionRefused, match="judge quantization is unknown"):
        await _regrade_judge_route(
            session,
            None,
            wired,
            uuid4(),
            user_id="dev-contributor",
            judge_selector=f"openai/{judge}",
            may_spend_owner_keys=False,
        )


async def test_a_launch_is_refused_on_a_marked_model_whose_format_is_unknown(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Neither the format nor the id says GGUF, but the server stated a build that
    was rejected: the run would record no build, so the launch is refused."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(model_format=None, quantization=None, quantization_unrecognized=True)
    )
    await session.commit()

    refused = await _launch(client, task, alias)

    assert refused.status_code == 409, refused.text
    assert "quantization is unknown" in refused.text


async def test_an_uncertified_judge_with_a_rejected_build_gets_one_refusal(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Submission and route admission judge a self-hosted judge by one decision, so an
    uncertified judge whose build is unknown is refused the same way by both."""
    from ge_api.services.endpoints import self_hosted_route_refusal

    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(
        session, judge, model_format="gguf", quantization_unrecognized=True
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge)
        .values(judge_certified_at=None)
    )
    await session.commit()

    submitted = await _launch_with_judge(client, task, alias, judge)
    admitted = await self_hosted_route_refusal(
        session, user_id="dev-contributor", model=alias, judge_model=judge
    )

    assert submitted.status_code == 409, submitted.text
    assert admitted is not None
    assert submitted.json()["detail"] == admitted
