"""`POST /jobs` -- the lab's front door (ticket 014, SPEC 8.7 item 1).

The service-level behaviour is `services/worker/tests/test_job_submission.py`.
What is defended here is the seam an actual caller meets: who may submit, what a
refusal looks like on the wire, and whether a job is still answerable after the
process that accepted it is gone.

**The refusal is the reason this file exists.** SPEC 5.5 says the pre-flight
ceiling check is the only point at which spend can still be refused, and a
refusal nobody receives is not a refusal. So the 402 test runs the *real*
`NoopCostMeter` -- real arithmetic on a real `SpendCeiling`, only the balance is
configured -- rather than a stub that always says no. A stub would prove the
route catches an exception; this proves the ceiling produces one.
"""

from __future__ import annotations

import asyncio
import builtins
import dataclasses
import json
import os
import shutil
import tarfile
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from harbor.trial.container_state import write_record
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload
from test_platform_catalogs import _catalog

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    DraftRevisionRun,
    Job,
    JobCredential,
    JobGatewayRoute,
    JobSandboxGpu,
    JobSandboxImage,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
    UserCredential,
)
from ge_api.deps import get_api_config, get_harness_registry
from ge_api.services.authoring import create_or_resume_new_draft
from ge_api.services.bundles import ingest_bundle
from ge_api.services.credentials import register_credential
from ge_api.services.dataset_images import record_registry_image
from ge_api.services.endpoints import SelfHostedAliasFacts
from ge_api.services.gate import GATE_KIND
from ge_api.services.jobs import (
    GRADING_OUTPUTS_UNAVAILABLE,
    JobSubmissionRefused,
    bounded_tree_digest,
    estimate_task_job_usd,
    prepare_grading_retry,
    retry_agent_job,
    retry_grading_job,
    shipped_output_digest,
    shipped_regrade_root,
    submit_task_job,
)
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.platform_catalogs import store_platform_catalog
from ge_api.services.run_outputs import (
    LOCAL_SHIP_PHASE,
    record_shipped,
    ship_run_folder,
)
from ge_api.services.trial_analysis import TRIAL_ANALYZE_KIND
from ge_api.settings import ApiSettings, get_api_settings
from ge_api.testing import (
    allow_only_lanes,
    as_user,
    local_trial_dir,
    ship_local_run,
    write_bundle,
)
from ge_core.adapters.factory import build_services
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import IdentityBackend, MeterSettings, Settings
from ge_core.harbor.batch_evidence import tree_digest
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    installed_source_sha256,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.models.task import TaskVisibility
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoute,
    GatewayRouteRequest,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelPrice,
    ModelTarget,
)
from ge_core.ports.runner import RunHandle, RunStatus, RuntimeState
from ge_worker.testing import drive, launch_next


class _PreparedOpenRouterGateway:
    def __init__(self) -> None:
        self.selections = []
        self.finished = []

    async def list_models(self, credential, freshness):  # pragma: no cover
        raise AssertionError("submission must use prepare_run")

    async def prepare_run(
        self, selection, credential, ceiling, *, spent_usd: float = 0.0
    ):
        from datetime import timedelta
        from decimal import Decimal

        from ge_core.models.credential import CredentialProvider
        from ge_core.ports.model_gateway import (
            GatewayKind,
            ModelPrice,
            ModelRoute,
            ModelRouteTarget,
            ProviderRuntimeRoute,
        )

        self.selections.append(selection)
        observed = datetime.now(UTC)
        price = ModelPrice(
            input_usd_per_token=Decimal("0.000001"),
            output_usd_per_token=Decimal("0.000002"),
            observed_at=observed,
        )
        total = Decimal(selection.attempts * len(selection.targets)) * Decimal("0.3")
        decision = ceiling.check(estimated_usd=float(total), spent_usd=spent_usd)
        if not decision.allowed:
            from ge_core.ports.meter import SpendRefused

            raise SpendRefused(decision)
        return ModelRoute(
            route_id=uuid4(),
            gateway_kind=GatewayKind.DIRECT_OPENROUTER,
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id,
            credential_source=credential.source,
            endpoint="https://openrouter.example/api/v1",
            catalog_observed_at=observed,
            fresh_until=observed + timedelta(minutes=5),
            targets=tuple(
                ModelRouteTarget(
                    ordinal=ordinal,
                    harness=target.harness,
                    provider_model_id=target.provider_model_id,
                    harbor_model_name=f"openrouter/{target.provider_model_id}",
                    price=price,
                )
                for ordinal, target in enumerate(selection.targets)
            ),
            total_estimated_usd=total,
            runtime=ProviderRuntimeRoute(
                api_key_env="OPENROUTER_API_KEY",
                base_url_env="OPENROUTER_BASE_URL",
                base_url="https://openrouter.example/api/v1",
            ),
        )

    async def finish_run(self, route, usage):
        self.finished.append((route, usage))


class _RecordingGatewayRouteLifecycle:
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
            token_id=f"token-{request.job_id}",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route):  # pragma: no cover - worker concern
        raise AssertionError("the API must not resolve a gateway secret")

    async def release(self, route) -> None:  # pragma: no cover - rollback concern
        raise AssertionError("a successful submission must retain its route")


class _ValidatingOpenRouterGateway(_PreparedOpenRouterGateway):
    async def prepare_run(
        self, selection, credential, ceiling, *, spent_usd: float = 0.0
    ):
        if any(
            target.provider_model_id == "missing/model" for target in selection.targets
        ):
            raise ValueError("OpenRouter model is unavailable: missing/model")
        return await super().prepare_run(
            selection, credential, ceiling, spent_usd=spent_usd
        )


async def _store_openrouter_list(session) -> None:
    """Store OpenRouter's public list fresh, as the worker leaves it at start, so a
    launch reads its row and never asks the gateway doubles above for the list."""
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "openai/gpt-4.1")
    )


CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
_PRIVATE_KEY_BODY = "g" * 40
_PRIVATE_KEY = (
    f"-----BEGIN PRIVATE KEY-----\n{_PRIVATE_KEY_BODY}\n-----END PRIVATE KEY-----"
)


@pytest.fixture
async def task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


def _with_meter(api_app, tmp_path: Path, *, max_job_usd: float | None) -> None:
    """Point the app at a meter with a real ceiling, and its own data dir.

    `data_dir` moves with it so a submitted job's bundle path is inside the
    test's directory rather than the developer's `~/.ge`.
    """
    settings = Settings(
        data_dir=tmp_path / "data",
        meter=MeterSettings(default_max_job_usd=max_job_usd),
    )
    # `replace` rather than a field-by-field `Services(...)`: the container gains
    # ports over time, and a literal constructor here breaks these tests the day
    # someone adds one, for reasons unrelated to what they assert.
    api_app.state.services = replace(
        build_services(settings),
        storage=api_app.state.services.storage,
        meter=NoopCostMeter(settings.meter),
    )


def _with_gateway_registry(
    api_app, *, smoke_proven: bool, smoke_harness: str = "goose"
) -> None:
    smoke_model = {
        "codex": "openrouter/openai/gpt-4.1",
        "goose": "openrouter/openai/gpt-4.1",
        "claude-code": "openrouter/inclusionai/ling-3.0-flash-fin:free",
        "terminus-2": "openrouter/openai/gpt-4.1",
        "mini-swe-agent": "openrouter/openai/gpt-4.1",
        "swe-agent": "openrouter/openai/gpt-4.1",
    }[smoke_harness]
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
            gateway_smoke_proven=(smoke_proven and support.harness == smoke_harness),
            gateway_smoke_model=(
                smoke_model
                if smoke_proven and support.harness == smoke_harness
                else None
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


async def _with_cheaperinference_byok(
    api_app,
    session,
    tmp_path: Path,
    *,
    price_age: timedelta = timedelta(0),
    catalog_calls: list[object] | None = None,
    fail_catalog_after: int | None = None,
    cache_write_usd_per_token: str = "0.00000002",
    request_usd: str | None = None,
) -> UserCredential:
    """One cheaperinference own-key catalog. `request_usd` is its per-request fee."""
    from decimal import Decimal

    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.models.model_providers import MODEL_PROVIDERS

    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="cheaperinference",
        secret="ci-test-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="jobs-api-cheaperinference",
    )
    observed = datetime.now(UTC)

    class Catalog:
        async def list_models(self, selected, freshness):
            if catalog_calls is not None:
                catalog_calls.append(selected)
            if (
                fail_catalog_after is not None
                and catalog_calls is not None
                and len(catalog_calls) > fail_catalog_after
            ):
                raise AssertionError("active replay must not refresh the catalog")
            assert selected is not None
            assert selected.credential_id == credential.credential_id
            return ModelCatalog(
                provider=CredentialProvider.CHEAPERINFERENCE,
                credential_id=credential.credential_id,
                endpoint="https://api.cheaperinference.com/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="gpt-4.1-nano",
                        harbor_model_name="cheaperinference/gpt-4.1-nano",
                        display_name="gpt-4.1-nano",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.000000085"),
                            output_usd_per_token=Decimal("0.00000034"),
                            input_cache_read_usd_per_token=Decimal("0.00000001"),
                            input_cache_write_usd_per_token=Decimal(
                                cache_write_usd_per_token
                            ),
                            observed_at=observed - price_age,
                            **(
                                {}
                                if request_usd is None
                                else {"request_usd": Decimal(request_usd)}
                            ),
                        ),
                    ),
                ),
                observed_at=observed,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    api_app.state.model_catalogs = ModelCatalogService(
        {"cheaperinference": Catalog()},
        {"cheaperinference": MODEL_PROVIDERS["cheaperinference"]},
    )
    return credential


DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()


async def _with_deepseek_byok(
    api_app, session, tmp_path: Path, *, seen: list[httpx.Request] | None = None
) -> UserCredential:
    """A DeepSeek key through the real OpenAI-compatible adapter, answering
    with the recorded live `/models` body (460)."""
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.DEEPSEEK,
        kind=CredentialKind.API_KEY,
        label="deepseek",
        secret="sk-deepseek-test-key-A9x_Kd3Qw8Ex2m",
        salt="jobs-api-deepseek",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    row = MODEL_PROVIDERS["deepseek"]
    api_app.state.model_catalogs = ModelCatalogService(
        {
            "deepseek": OpenAICompatibleModelsCatalog(
                row,
                api_app.state.services.secrets,
                transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            )
        },
        {"deepseek": row},
    )
    return credential


@pytest.mark.parametrize(
    ("provider", "provider_model_id"),
    [
        ("deepseek", "deepseek/deepseek-flash"),
        ("cheaperinference", "cheaperinference/gpt-4.1-nano"),
        ("anthropic", "anthropic/claude-haiku-5-5"),
    ],
)
async def test_the_runner_accepts_the_route_a_key_funded_launch_stores(
    client, api_app, session, task, tmp_path, provider: str, provider_model_id: str
) -> None:
    """The runner's channel check takes the model submit stores for an own-key
    run; jobs 7cb0f728 and 4f6bacfe failed there on a per-job nickname."""
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.gateway_route import GatewayRuntime
    from ge_core.ports.runner import JobSpec

    setup = {
        "deepseek": _with_deepseek_byok,
        "cheaperinference": _with_cheaperinference_byok,
        "anthropic": partial(_with_anthropic_byok, seen=[]),
    }[provider]
    credential = await setup(api_app, session, tmp_path)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": provider_model_id}],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert job is not None and route is not None
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        gateway_runtime=GatewayRuntime(
            key="sk-virtual", base_url="https://gw.test", protocol=route.protocol
        ),
    )
    channel, gateway_model = LocalHarborRunner._gateway_delivery(spec)
    assert channel is not None
    assert gateway_model == route.model == provider_model_id
    assert route.deployment_alias == login_deployment_alias(
        credential.credential_id, route.upstream_model
    )


async def test_a_deepseek_launch_records_a_byok_route_at_the_rows_prices(
    client, api_app, session, task, tmp_path
) -> None:
    seen: list[httpx.Request] = []
    credential = await _with_deepseek_byok(api_app, session, tmp_path, seen=seen)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "deepseek/deepseek-flash"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert seen[0].headers["authorization"] == (
        "Bearer sk-deepseek-test-key-A9x_Kd3Qw8Ex2m"
    )
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.funding_route == "byo_api_key"
    assert route.provider is CredentialProvider.DEEPSEEK
    assert route.credential_id == credential.credential_id
    assert route.upstream_model == "deepseek/deepseek-flash"
    # The job carries the real model; the login's gateway entry is named apart.
    assert route.model == "deepseek/deepseek-flash"
    assert route.deployment_alias == login_deployment_alias(
        credential.credential_id, "deepseek/deepseek-flash"
    )
    assert route.input_cost_per_token == pytest.approx(0.30e-6)
    assert route.output_cost_per_token == pytest.approx(1.20e-6)
    assert route.cache_read_input_token_cost == pytest.approx(0.006e-6)
    assert route.catalog_endpoint == "https://api.deepseek.com/models"
    assert route.catalog_observed_at is not None
    job = await session.get(JobSubmission, route.job_id)
    assert job is not None
    assert "sk-deepseek-test-key" not in json.dumps(job.harbor_job_config)


ANTHROPIC_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/anthropic-models-2026-10-22.json"
).read_bytes()


async def _with_anthropic_byok(
    api_app,
    session,
    tmp_path: Path,
    *,
    seen: list[httpx.Request],
    listing: httpx.Response | None = None,
) -> UserCredential:
    """An Anthropic key through the real listing adapter over the recorded
    `/v1/models` body; OpenRouter's public catalog prices it (2026-10-22)."""
    from decimal import Decimal

    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import AnthropicModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="anthropic",
        secret="sk-ant-api03-test-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="jobs-api-anthropic",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        """The recorded Anthropic listing, noting each request."""
        seen.append(request)
        return listing or httpx.Response(200, content=ANTHROPIC_MODELS_BODY)

    class OpenRouterCatalog:
        """OpenRouter's public catalog with one priced Claude model."""

        async def list_models(self, selected, freshness):
            """The fixed catalog this fake answers with."""
            now = datetime.now(UTC)
            return ModelCatalog(
                provider=CredentialProvider.OPENROUTER,
                credential_id=None,
                endpoint="https://openrouter.ai/api/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="anthropic/claude-haiku-5.5",
                        harbor_model_name="openrouter/anthropic/claude-haiku-5.5",
                        display_name="Anthropic: Claude Haiku 5.5",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.0000001"),
                            output_usd_per_token=Decimal("0.0000005"),
                            input_cache_read_usd_per_token=Decimal("0.00000001"),
                            input_cache_write_usd_per_token=Decimal("0.000000125"),
                            observed_at=now,
                        ),
                    ),
                ),
                observed_at=now,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    row = MODEL_PROVIDERS["anthropic"]
    api_app.state.model_catalogs = ModelCatalogService(
        {
            "anthropic": AnthropicModelsCatalog(
                row,
                api_app.state.services.secrets,
                transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            ),
            "openrouter": OpenRouterCatalog(),
        },
        # Production lists claude-code first, the row a key's listing must not take.
        {
            "claude-code": MODEL_PROVIDERS["claude-code"],
            "anthropic": row,
            "openrouter": MODEL_PROVIDERS["openrouter"],
        },
    )
    return credential


async def test_an_anthropic_keys_route_listing_is_its_own_key_catalog(
    client, api_app, session, task, tmp_path
) -> None:
    """Live launcher (2026-10-22): the per-key listing took claude-code's CLI-listed
    row, read `listing` forever, and hid the opencode Anthropic route."""
    from test_credential_models_api import _store_listing

    from ge_core.models.model_providers import MODEL_PROVIDERS

    credential = await _with_anthropic_byok(api_app, session, tmp_path, seen=[])
    service = api_app.state.model_catalogs
    service._providers = {
        "claude-code": MODEL_PROVIDERS["claude-code"],
        **service._providers,
    }
    await _store_listing(session, credential.credential_id, service, "anthropic")

    response = await client.get(
        f"/settings/credentials/{credential.credential_id}/models",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["freshness"] == "fresh", body
    priced = {m["provider_model_id"]: m["price"] for m in body["items"]}
    assert priced["claude-haiku-5-5"] is not None


async def test_a_key_whose_listing_fails_is_refused_with_the_listing_reason(
    client, api_app, session, task, tmp_path
) -> None:
    """Live check (2026-10-22): an organization Anthropic key's listing answers 400,
    and the refusal blamed a price instead of saying the key could not list models."""
    body = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "This API key is not scoped to a workspace, so this request "
            "must include the anthropic-workspace-id header",
        },
    }
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=[], listing=httpx.Response(400, json=body)
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "Anthropic could not list models for this key (provider_unavailable)"
    )


async def test_an_anthropic_key_launches_goose_on_its_own_key_route(
    client, api_app, session, task, tmp_path
) -> None:
    """The opencode bug (2026-10-22): an Anthropic key funds a gateway harness,
    priced at OpenRouter's rates for the same model since Anthropic lists none."""
    seen: list[httpx.Request] = []
    credential = await _with_anthropic_byok(api_app, session, tmp_path, seen=seen)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert seen[0].headers["x-api-key"] == (
        "sk-ant-api03-test-key-A9x_Kd3Qw8Ex2mQw8Ex2m"
    )
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.funding_route == "byo_api_key"
    assert route.provider is CredentialProvider.ANTHROPIC
    assert route.model == "anthropic/claude-haiku-5-5"
    assert route.upstream_model == "anthropic/claude-haiku-5-5"
    assert route.input_cost_per_token == pytest.approx(0.1e-6)
    assert route.output_cost_per_token == pytest.approx(0.5e-6)
    assert route.cache_read_input_token_cost == pytest.approx(0.01e-6)
    assert route.cache_creation_input_token_cost == pytest.approx(0.125e-6)
    assert route.catalog_endpoint == "https://api.anthropic.com/v1/models"


@pytest.mark.parametrize(
    "provider_model_id",
    # The roster's selection id, and the Harbor name the launcher sends once the
    # key's live listing is merged (rosterWithListings, web/src/lib/harness-routing.ts).
    ["anthropic/claude-haiku-5.5", "openrouter/anthropic/claude-haiku-5.5"],
)
async def test_an_openrouter_key_launches_goose_on_its_own_key_route(
    client, api_app, session, task, tmp_path, provider_model_id: str
) -> None:
    """Review of the own-key branch (P1): OpenRouter's public catalog ignored the key,
    so admission found no credential-scoped price; the route lists the key's account."""
    from decimal import Decimal

    from ge_core.adapters.model_catalogs import (
        GatewayCatalogSource,
        ModelCatalogService,
    )
    from ge_core.models.model_providers import MODEL_PROVIDERS

    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="openrouter",
        secret="sk-or-v1-own-key-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="jobs-api-openrouter-own-key",
    )

    class _Gateway:
        """OpenRouter's catalog, scoped to the key when one is forced."""

        async def list_models(self, selected, freshness) -> ModelCatalog:
            """One priced model, carrying the key it was listed with."""
            now = datetime.now(UTC)
            return ModelCatalog(
                provider=CredentialProvider.OPENROUTER,
                credential_id=None if selected is None else selected.credential_id,
                endpoint="https://openrouter.ai/api/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="anthropic/claude-haiku-5.5",
                        harbor_model_name="openrouter/anthropic/claude-haiku-5.5",
                        display_name="Anthropic: Claude Haiku 5.5",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.0000001"),
                            output_usd_per_token=Decimal("0.0000005"),
                            input_cache_read_usd_per_token=None,
                            input_cache_write_usd_per_token=None,
                            observed_at=now,
                        ),
                    ),
                ),
                observed_at=now,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    row = MODEL_PROVIDERS["openrouter"]
    api_app.state.model_catalogs = ModelCatalogService(
        {"openrouter": GatewayCatalogSource(row, _Gateway())}, {"openrouter": row}
    )
    model = "openrouter/anthropic/claude-haiku-5.5"

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": provider_model_id}],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.funding_route == "byo_api_key"
    assert route.provider is CredentialProvider.OPENROUTER
    assert route.model == model
    assert route.upstream_model == model
    assert route.input_cost_per_token == pytest.approx(0.1e-6)
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.gateway_route import GatewayRuntime
    from ge_core.ports.runner import JobSpec

    job = await session.get(JobSubmission, route.job_id)
    assert job is not None
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        gateway_runtime=GatewayRuntime(
            key="sk-virtual", base_url="https://gw.test", protocol=route.protocol
        ),
    )
    channel, gateway_model = LocalHarborRunner._gateway_delivery(spec)
    assert channel is not None and gateway_model == model


def test_a_harness_that_takes_a_providers_key_natively_keeps_its_native_route() -> None:
    """claude-code takes an Anthropic key itself, so the key never becomes an
    own-key gateway route there; goose has no native path and takes one."""
    from ge_api.services.jobs import _own_key_row_for

    model = "anthropic/claude-haiku-5-5"
    assert _own_key_row_for(ModelTarget("claude-code", model)) is None
    row = _own_key_row_for(ModelTarget("goose", model))
    assert row is not None and row.credential_provider is CredentialProvider.ANTHROPIC


async def test_a_key_is_refused_by_name_for_another_providers_model(
    client, api_app, session, task, tmp_path
) -> None:
    """Review of the own-key branch: a gateway-only model belongs to its own row, so
    a DeepSeek key on a CheaperInference model is refused naming both providers."""
    credential = await _with_deepseek_byok(api_app, session, tmp_path)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "cheaperinference/gpt-4.1-nano",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "this DeepSeek key cannot be combined with the CheaperInference model "
        "cheaperinference/gpt-4.1-nano"
    )


async def test_a_deepseek_model_the_row_does_not_price_is_refused(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    import ge_core.adapters.provider_http_catalogs as catalogs_module

    credential = await _with_deepseek_byok(api_app, session, tmp_path)
    document = json.loads(DEEPSEEK_MODELS_BODY)
    document["data"].append({**document["data"][0], "id": "deepseek-v5-next"})
    monkeypatch.setattr(
        catalogs_module, "_parse_json", lambda body: json.loads(json.dumps(document))
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "deepseek/deepseek-v5-next"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "DeepSeek model requires a fresh credential-scoped price"
    )


async def test_a_second_openai_compatible_provider_is_one_row_plus_one_enum_member(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """460's acceptance: a fake provider (DeepSeek's enum member standing in for the
    new one, since an enum cannot grow at runtime) is one upstream row and one model
    row, and registration, catalog, route and CHECK render all follow them."""
    import dataclasses
    from decimal import Decimal
    from types import MappingProxyType

    import ge_core.models.model_providers as providers_module
    import ge_core.models.provider_upstreams as upstreams_module
    from ge_api.db.gateway_routes_sql import render_funding_route_check
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import http_catalog_adapter
    from ge_core.models.model_providers import MODEL_PROVIDERS, ProviderPrice
    from ge_core.models.provider_upstreams import PROVIDER_UPSTREAMS, ProviderUpstream

    monkeypatch.setattr(
        upstreams_module,
        "PROVIDER_UPSTREAMS",
        MappingProxyType(
            {
                **PROVIDER_UPSTREAMS,
                CredentialProvider.DEEPSEEK: ProviderUpstream(
                    CredentialProvider.DEEPSEEK,
                    litellm_provider="openai",
                    api_base="https://api.fakeai.test/v1",
                    catalog_path="/models",
                ),
            }
        ),
    )
    fake = dataclasses.replace(
        MODEL_PROVIDERS["deepseek"],
        id="fakeai",
        label="fakeai_provider_model",
        harbor_model_prefix="fakeai",
        static_prices=(
            ProviderPrice("fake-model-1", Decimal("2"), Decimal("8"), date.today()),
        ),
    )
    table = {key: row for key, row in MODEL_PROVIDERS.items() if key != "deepseek"}
    monkeypatch.setattr(
        providers_module, "MODEL_PROVIDERS", MappingProxyType({**table, "fakeai": fake})
    )
    document = json.loads(DEEPSEEK_MODELS_BODY)
    document["data"] = [{**document["data"][0], "id": "fake-model-1", "name": "Fake"}]
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=document)

    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    adapter = http_catalog_adapter(fake)
    assert adapter is not None
    transport = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    real_validate = __import__(
        "ge_api.services.credentials", fromlist=["validate_credential_material"]
    ).validate_credential_material

    async def validate(provider, kind, secret, store):
        await real_validate(provider, kind, secret, store, http=transport)

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    registered = await client.post(
        "/settings/credentials",
        json={
            "provider": "deepseek",
            "kind": "api_key",
            "label": "fake",
            "secret": "sk-fakeai-private-A9x_Kd3Qw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert registered.status_code == 201, registered.text
    assert str(seen[0].url) == "https://api.fakeai.test/v1/models"
    api_app.state.model_catalogs = ModelCatalogService(
        {"fakeai": adapter(fake, api_app.state.services.secrets, transport=transport)},
        {"fakeai": fake},
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "fakeai/fake-model-1"}
            ],
            "credential_id": registered.json()["credential_id"],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.upstream_model == "openai/fake-model-1"
    assert route.input_cost_per_token == pytest.approx(2e-6)
    assert route.output_cost_per_token == pytest.approx(8e-6)
    assert route.catalog_endpoint == "https://api.fakeai.test/v1/models"
    assert (
        "provider::text IN ('anthropic', 'cheaperinference', 'deepseek', 'openai', "
        "'openrouter')"
    ) in render_funding_route_check()


async def test_launch_enqueues_and_returns_job_id(
    client, api_app, session, users, task, tmp_path
) -> None:
    """202, a durable row, and a `GET` that reads it back.

    202 rather than 200 because nothing has run: the response is a receipt for a
    job the worker has not claimed yet, and returning 200 would suggest a result
    exists somewhere.
    """
    _with_meter(api_app, tmp_path, max_job_usd=None)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 0.0},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["kind"] == "harbor_run"
    assert body["status"] == "pending"
    assert body["external_ref"] is None  # nothing launched yet
    assert body["estimated_usd"] == 0.0

    job = await session.get(JobSubmission, body["job_id"])
    assert job is not None
    assert job.submitted_by == "dev-contributor"
    assert job.harbor_job_config["agents"] == [{"name": "nop"}]

    read_back = await client.get(
        f"/jobs/{body['job_id']}", headers=as_user("dev-contributor")
    )
    assert read_back.status_code == 200
    assert read_back.json()["job_id"] == body["job_id"]
    assert read_back.json()["trial_ids"] == []


async def test_a_launch_refused_owner_key_spend_reads_no_catalog(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """Codex security review (PR 1100): a user refused platform spend never waits on the
    catalog read that freezes a route's reasoning; a stalled refresh holds nothing."""
    import ge_api.services.jobs as jobs_module

    asked: list[str] = []

    async def recording(intent, catalogs, *, session, admission):  # noqa: ANN001, ANN202
        """Record the lookup and change nothing."""
        asked.append(intent.plan.gateway_model)
        return intent

    monkeypatch.setattr(jobs_module, "_with_catalog_reasoning", recording)
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _hosted(api_app)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == OWNER_KEYS_SPEND_REFUSAL
    assert asked == []


async def test_explicit_litellm_gateway_persists_one_opaque_route(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
        "gateway": "litellm",
    }

    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]
    assert lifecycle.prepared == []
    route = await session.get(JobGatewayRoute, UUID(first.json()["job_id"]))
    assert route is not None
    assert route.gateway_id == lifecycle.gateway_id
    assert route.key_alias == f"ge-job-{route.job_id}"
    assert route.model == "openrouter/openai/gpt-4.1"
    assert route.protocol == GatewayProtocol.OPENAI_COMPATIBLE.value
    assert route.secret_ref == lifecycle.secret_ref(route.job_id)
    assert route.token_id is None
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobCredential)
            .where(JobCredential.job_id == route.job_id)
        )
        == 0
    )


async def test_a_cheaperinference_judge_with_a_gateway_route_assigns_no_credential(
    client, api_app, session, task, tmp_path
) -> None:
    """425 layer B: a CheaperInference judge rides the run's own gateway
    route and takes no judge credential, the way a self-hosted judge does."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.judge_model == "cheaperinference/glm-5.3-flash"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobCredential)
            .where(JobCredential.job_id == route.job_id)
        )
        == 0
    )
    # 425 Codex: the estimate covers agent and judge; 461: the estimate is
    # shown and metered; the key itself carries no budget.
    settings = get_api_settings()
    agent_only = estimate_task_job_usd(
        agents=["goose"],
        models=None,
        n_attempts=1,
        tokens_per_trial=settings.job_estimated_tokens_per_trial,
        usd_per_million_tokens=settings.job_blended_usd_per_million_tokens,
    )
    assert response.json()["estimated_usd"] == pytest.approx(2 * agent_only)
    # STA-101: the launch stores the judge share apart, for the retry ceiling to count.
    job = await session.get(JobSubmission, route.job_id)
    assert job is not None and job.judge_estimated_usd == pytest.approx(agent_only)


async def test_a_cheaperinference_judge_on_a_byok_route_is_refused(
    client, api_app, session, task, tmp_path
) -> None:
    """425 Codex: red before -- a platform-funded judge joined the user's own
    CheaperInference key, mixing two funding sources in one usage row."""
    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "cheaperinference/gpt-4.1-nano",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert (
        "is billed to the owner's key and cannot share a run on your own"
        in response.text
    )
    assert "platform" not in response.text.lower()
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_a_cheaperinference_judge_without_the_gateway_is_refused(
    client: httpx.AsyncClient, session, task
) -> None:
    """A CheaperInference judge grades through the platform gateway or not
    at all -- mirrors test_a_self_hosted_judge_without_the_gateway_is_refused."""
    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
        },
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert (
        "the CheaperInference judge rides the run's platform gateway route"
        in refused.text
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_gateway_launch_admits_a_live_model_absent_from_the_smoke_pin(
    client, api_app, session, task, tmp_path
) -> None:
    """193: gateway admission proves the route, not one pinned model; a live
    OpenRouter model absent from LiteLLM's table and the smoke pin is admitted."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)  # smoke model: openai/gpt-4.1
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "inclusionai/ling-3.0-flash-sante:free",
            }
        ],
        "gateway": "litellm",
    }

    created = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert created.status_code == 202, created.text
    route = await session.get(JobGatewayRoute, UUID(created.json()["job_id"]))
    assert route is not None
    assert route.model == "openrouter/inclusionai/ling-3.0-flash-sante:free"


async def test_claude_code_gateway_persists_anthropic_protocol(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="claude-code")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "claude-code",
                "provider_model_id": "inclusionai/ling-3.0-flash-fin:free",
            }
        ],
        "gateway": "litellm",
    }

    response = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.model == "openrouter/inclusionai/ling-3.0-flash-fin:free"
    assert route.protocol == GatewayProtocol.ANTHROPIC_COMPATIBLE.value


async def test_explicit_litellm_gateway_normalizes_exact_targets(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=100.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    target = {"harness": "goose", "provider_model_id": "openai/gpt-4.1"}

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [target, target],
            "gateway": "litellm",
            "n_attempts": 8,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "goose", "model_name": "openai/openrouter/openai/gpt-4.1"}
    ]
    assert job.harbor_job_config["n_attempts"] == 8


async def test_platform_gateway_freezes_the_resolved_channel_and_still_refuses_unproven(
    client, api_app, session, task, tmp_path
) -> None:
    """233b origin: three GCP Batch jobs failed on the VM with "terminus-2 has
    no source-proven gateway route" because the runner image's own copy of
    `PINNED_HARNESS_PROVIDER_SUPPORT` had fallen behind the control plane that
    offered the launch. `submit_task_job` (services/api/src/ge_api/services/
    jobs.py) now resolves `gateway_intent.plan.channel` -- the same
    `GatewayChannel` `_platform_gateway_intent` proved against the retained
    registry -- and `task_job_config` freezes it into
    `harbor_job_config["gateway_channel"]` so a runner never re-derives it."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="terminus-2")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "terminus-2", "provider_model_id": "openai/gpt-4.1"}
            ],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "terminus-2", "model_name": "openai/openrouter/openai/gpt-4.1"}
    ]
    assert job.harbor_job_config["gateway_channel"] == {
        "harbor_provider": "openai",
        "harbor_model_prefix": "openai",
        "reported_model_prefix": None,
        "api_key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "base_url_suffix": "/v1",
        "extra_env": {},
        "agent_kwargs": {},
    }

    # The registry still refuses an agent with no proven route (unchanged by
    # the freeze): only the harness the registry proved gets a channel at all.
    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "aider transport is awaiting a retained LiteLLM smoke run"
    )


def _hosted(api_app) -> None:
    """Outside `local` every identity is real, so the platform key is the owner's."""
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )


def _local_oidc(api_app) -> None:
    """Select local OIDC spend policy with existing authenticated-principal fixtures."""
    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={
            "backend": IdentityBackend.OIDC,
            "workos_client_id": "client_synthetic_spend",
            "oidc_issuer": "https://api.workos.com/user_management/client_synthetic_spend",
        }
    )
    api_app.state.services = replace(
        services,
        settings=services.settings.model_copy(
            update={"environment_name": "local", "identity": identity}
        ),
    )


def _platform_gateway_app(api_app, tmp_path: Path) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="terminus-2")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _hosted(api_app)


_PLATFORM_RUN = {
    "targets": [
        {"harness": "terminus-2", "provider_model_id": "deepseek/deepseek-chat"}
    ],
    "gateway": "litellm",
}


@pytest.mark.parametrize("user", ["dev-dev", "dev-contributor"])
@pytest.mark.parametrize("local_oidc", [False, True])
async def test_only_the_owner_spends_the_platform_key_when_identities_are_real(
    client, api_app, session, task, tmp_path, user, local_oidc
) -> None:
    """Real local and hosted identities cannot borrow the owner's model key."""
    _platform_gateway_app(api_app, tmp_path)
    if local_oidc:
        _local_oidc(api_app)

    refused = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), **_PLATFORM_RUN},
        headers=as_user(user),
    )

    assert refused.status_code == 409, refused.text
    assert "your own provider credential" in refused.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobGatewayRoute))
        == 0
    )


@pytest.mark.parametrize("local_oidc", [False, True])
async def test_the_owner_spends_the_platform_key_when_identities_are_real(
    client, api_app, session, task, tmp_path, local_oidc
) -> None:
    """The owner keeps platform funding on local and hosted OIDC stacks."""
    _platform_gateway_app(api_app, tmp_path)
    if local_oidc:
        _local_oidc(api_app)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), **_PLATFORM_RUN},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None and route.funding_route == "platform"


async def test_hosted_gateway_run_freezes_compaction_off(
    client, api_app, session, task, tmp_path, give_compaction_setting
) -> None:
    """A hosted model freezes no context window, so a setting on the agent's row
    has nothing to compact against and the route records none applied."""
    _platform_gateway_app(api_app, tmp_path)
    give_compaction_setting("terminus-2")

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), **_PLATFORM_RUN},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None and route.model_context_length is None
    assert route.compaction is False


@pytest.mark.parametrize("local_oidc", [False, True])
async def test_a_non_owner_launches_on_their_own_key_when_identities_are_real(
    client, api_app, session, task, tmp_path, local_oidc
) -> None:
    """Local and hosted OIDC developers can fund launches with their own keys."""
    credential = await _with_deepseek_byok(api_app, session, tmp_path)
    _hosted(api_app)
    if local_oidc:
        _local_oidc(api_app)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "deepseek/deepseek-flash"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None and route.funding_route == "byo_api_key"


async def test_platform_route_keeps_openrouters_deepseek_namespace(
    client, api_app, session, task, tmp_path
) -> None:
    """460 review: the roster's platform route offers OpenRouter's DeepSeek
    models as bare `deepseek/<id>` targets; the native row (a key of its own)
    must not capture them."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="terminus-2")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "terminus-2", "provider_model_id": "deepseek/deepseek-chat"}
            ],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "terminus-2", "model_name": "openai/openrouter/deepseek/deepseek-chat"}
    ]
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.funding_route == "platform"
    assert route.model == "openrouter/deepseek/deepseek-chat"


async def test_active_legacy_job_without_a_frozen_channel_still_dedupes(
    client, api_app, session, task, tmp_path
) -> None:
    """233b review round 1: `_incompatible_active_fields` compared the whole
    `harbor_job_config`, so an active job frozen before this PR (no
    `gateway_channel` key, the shape `task_job_config` wrote pre-change) made
    an identical replay look changed and returned 409 instead of the existing
    job id. `gateway_channel` is derived routing evidence, not caller intent."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="terminus-2")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [{"harness": "terminus-2", "provider_model_id": "openai/gpt-4.1"}],
        "gateway": "litellm",
    }

    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]

    job = await session.get(JobSubmission, job_id)
    assert job is not None
    assert "gateway_channel" in job.harbor_job_config
    legacy_config = dict(job.harbor_job_config)
    del legacy_config["gateway_channel"]
    job.harbor_job_config = legacy_config
    await session.commit()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == job_id


async def test_active_legacy_job_without_run_seconds_still_dedupes(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A pre-deploy active job matches the same request without the derived duration."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    payload = {"task_id": str(task.task_id), "agents": ["nop"]}
    headers = as_user("dev-contributor")
    first = await client.post("/jobs", json=payload, headers=headers)
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]
    job = await session.get(JobSubmission, UUID(job_id))
    config = dict(job.harbor_job_config)
    assert "credential_run_seconds" in config
    del config["credential_run_seconds"]
    job.harbor_job_config = config
    await session.commit()

    replay = await client.post("/jobs", json=payload, headers=headers)

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == job_id


async def test_a_running_jobs_lane_reservation_still_dedupes_an_identical_replay(
    client, api_app, session, task, tmp_path
) -> None:
    """415 finding 3: the worker stamps `n_concurrent_trials` onto a claimed
    job's config; an identical retry POST must still resolve to that job,
    not read the stamp as changed routing intent and 409."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="terminus-2")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [{"harness": "terminus-2", "provider_model_id": "openai/gpt-4.1"}],
        "gateway": "litellm",
    }

    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]

    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = RunStatus.RUNNING
    job.harbor_job_config = {**job.harbor_job_config, "n_concurrent_trials": 1}
    await session.commit()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == job_id


async def test_explicit_litellm_gateway_enforces_selection_attempt_limit(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=100.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "n_attempts": 9,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "selection attempts must be between 1 and 8"


async def test_explicit_litellm_gateway_refuses_source_blocked_harness(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "cursor-cli", "provider_model_id": "openai/gpt-4.1"}
            ],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "cursor-cli requires CURSOR_API_KEY from the scoped agent environment "
        "and exposes no base-URL seam; the gateway cannot replace Cursor's "
        "control plane."
    )


async def test_explicit_litellm_gateway_refuses_incompatible_wire_provider(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "gemini-cli", "provider_model_id": "google/gemini-3"}
            ],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "gemini-cli speaks Gemini generateContent through GOOGLE_GEMINI_BASE_URL "
        "and keeps only the final model segment; the platform gateway exposes "
        "OpenAI and Anthropic surfaces only."
    )


async def test_explicit_litellm_gateway_refuses_unproven_model_handoff(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "aider transport is awaiting a retained LiteLLM smoke run"
    )


async def test_explicit_litellm_gateway_refuses_unretained_smoke(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=False)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "goose transport is awaiting a retained LiteLLM smoke run"
    )


async def test_explicit_litellm_gateway_refuses_when_not_configured(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "LiteLLM gateway is not configured"


async def test_explicit_litellm_gateway_refuses_a_zero_budget_target(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "nop", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "zero-cost harnesses do not use the platform model gateway"
    )


async def test_explicit_litellm_gateway_refuses_an_unscoped_legacy_model(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["goose"],
            "models": ["gpt-4.1"],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "provider model id does not match its reviewed shape"
    )


async def test_settings_no_longer_serve_a_spend_limit(client) -> None:
    """GET and PUT on the removed spend-limit route both return 404."""
    for method in ("GET", "PUT"):
        response = await client.request(
            method,
            "/settings/spend-limit",
            json={"max_spend_per_run_usd": 10} if method == "PUT" else None,
            headers=as_user("dev-contributor"),
        )
        assert response.status_code == 404, (method, response.text)


async def test_explicit_litellm_gateway_canonicalizes_a_provider_model(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["goose"],
            "models": ["openai/gpt-4.1"],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.model == "openrouter/openai/gpt-4.1"
    assert route.protocol == GatewayProtocol.OPENAI_COMPATIBLE.value
    job = await session.get(JobSubmission, route.job_id)
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "goose", "model_name": "openai/openrouter/openai/gpt-4.1"}
    ]


async def test_explicit_litellm_gateway_accepts_cheaperinference_model(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["goose"],
            "models": ["cheaperinference/gpt-5.4-mini"],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.model == "cheaperinference/gpt-5.4-mini"
    assert route.protocol == GatewayProtocol.OPENAI_COMPATIBLE.value
    job = await session.get(JobSubmission, route.job_id)
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "goose", "model_name": "openai/cheaperinference/gpt-5.4-mini"}
    ]


async def test_explicit_litellm_gateway_refuses_an_infinite_legacy_estimate(
    client, api_app, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=float("inf"))
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        "/jobs",
        content=(
            '{"task_id":"'
            + str(task.task_id)
            + '","agents":["goose"],"models":["openai/gpt-4.1"],'
            '"gateway":"litellm","estimated_usd":Infinity}'
        ),
        headers={
            **as_user("dev-contributor"),
            "content-type": "application/json",
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "estimated spend must be finite"


async def test_concurrent_sessions_replay_one_active_principal_task_job(
    engine, tmp_path
) -> None:
    """The database, not localStorage timing, prevents duplicate paid spend."""
    user_id = f"job-concurrency-{uuid4()}"
    task_id = uuid4()
    digest = "sha256:" + "c" * 64
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO tasks (task_id, org, name, version, digest, "
                "archive_digest, state, contributor_id, title, domain) VALUES "
                "(:task, 'test', 'concurrent-job', 1, :digest, :digest, "
                "'draft'::review_state, :user, 'concurrent job', 'test')"
            ),
            {"task": task_id, "digest": digest, "user": user_id},
        )

    class BlockingMeter:
        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def check_ceiling(self, **_: object):
            self.calls += 1
            if self.calls == 1:
                self.entered.set()
                await self.release.wait()
            return type("Decision", (), {"allowed": True})()

    meter = BlockingMeter()
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def submit_once() -> JobSubmission:
        """Submit the task once, in a session of its own."""
        async with factory() as isolated:
            stored_task = await isolated.get(Task, task_id)
            assert stored_task is not None
            job = await submit_task_job(
                isolated,
                stored_task,
                meter=meter,
                model_catalogs=[],
                agents=["nop"],
                submitted_by=user_id,
                may_spend_owner_keys=False,
            )
            await isolated.commit()
            return job

    try:
        first_task = asyncio.create_task(submit_once())
        # Bounds a hang only; 2 s ran out at load average ~150 (pre-push, 2026-11-14).
        # Review (PR 1906), declined: Code rule 12 wants a limit's dated incident here.
        await asyncio.wait_for(meter.entered.wait(), timeout=30)
        second_task = asyncio.create_task(submit_once())
        await asyncio.sleep(0.05)
        meter.release.set()
        first, second = await asyncio.gather(first_task, second_task)

        assert first.job_id == second.job_id
        assert meter.calls == 1
        async with factory() as verify:
            assert (
                await verify.scalar(
                    sa.select(sa.func.count())
                    .select_from(JobSubmission)
                    .where(JobSubmission.task_id == task_id)
                )
                == 1
            )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"), {"task": task_id}
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


async def test_active_replay_is_idempotent_conflict_is_field_only_and_terminal_reruns(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    headers = as_user("dev-contributor")
    body = {"task_id": str(task.task_id), "agents": ["nop"]}

    first = await client.post("/jobs", json=body, headers=headers)
    replay = await client.post("/jobs", json=body, headers=headers)
    assert first.status_code == replay.status_code == 202
    assert replay.json()["job_id"] == first.json()["job_id"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 1

    conflict = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["oracle"]},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == (
        "active job has incompatible intent: agents/models/task fanout, estimated_usd"
    )
    assert "nop" not in conflict.text and "oracle" not in conflict.text

    active = await session.get(JobSubmission, first.json()["job_id"])
    assert active is not None
    active.status = RunStatus.SUCCEEDED
    await session.flush()
    rerun = await client.post("/jobs", json=body, headers=headers)
    assert rerun.status_code == 202
    assert rerun.json()["job_id"] != first.json()["job_id"]


async def test_active_job_read_is_principal_scoped_and_terminal_jobs_clear(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    body = {"task_id": str(task.task_id), "agents": ["nop"]}
    contributor = await client.post(
        "/jobs", json=body, headers=as_user("dev-contributor")
    )
    admin = await client.post("/jobs", json=body, headers=as_user("dev-admin"))
    assert contributor.status_code == admin.status_code == 202
    assert contributor.json()["job_id"] != admin.json()["job_id"]
    path = f"/jobs/active?task_id={task.task_id}"

    contributor_read = await client.get(path, headers=as_user("dev-contributor"))
    admin_read = await client.get(path, headers=as_user("dev-admin"))
    unrelated_read = await client.get(path, headers=as_user("dev-reviewer"))
    unauthenticated = await client.get(
        path, headers={"Authorization": "Bearer invalid"}
    )

    assert contributor_read.status_code == 200, contributor_read.text
    assert contributor_read.json()["job_id"] == contributor.json()["job_id"]
    assert admin_read.status_code == 200, admin_read.text
    assert admin_read.json()["job_id"] == admin.json()["job_id"]
    assert unrelated_read.status_code == 404
    assert unauthenticated.status_code == 401
    for response in (contributor_read, admin_read, unrelated_read, unauthenticated):
        assert response.headers["cache-control"] == "private, no-store"
        assert "X-Dev-User" in response.headers["vary"].split(", ")

    owned = await session.get(JobSubmission, contributor.json()["job_id"])
    assert owned is not None
    owned.status = RunStatus.SUCCEEDED
    await session.flush()
    cleared = await client.get(path, headers=as_user("dev-contributor"))
    assert cleared.status_code == 404
    rerun = await client.post("/jobs", json=body, headers=as_user("dev-contributor"))
    assert rerun.status_code == 202
    assert rerun.json()["job_id"] != contributor.json()["job_id"]
    replacement = await client.get(path, headers=as_user("dev-contributor"))
    assert replacement.status_code == 200
    assert replacement.json()["job_id"] == rerun.json()["job_id"]


async def test_active_job_read_fails_closed_when_scope_has_multiple_rows(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202
    session.add(
        JobSubmission(
            kind="harbor_run",
            submitted_by="dev-contributor",
            task_id=task.task_id,
            status=RunStatus.PENDING,
            environment="docker",
            harbor_job_config={"agents": [{"name": "nop"}]},
            estimated_usd=0.0,
        )
    )
    await session.flush()

    response = await client.get(
        f"/jobs/active?task_id={task.task_id}",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "multiple active jobs exist for this principal and task"
    }


def test_nop_has_zero_platform_estimate() -> None:
    assert (
        estimate_task_job_usd(
            agents=["nop"],
            models=None,
            n_attempts=3,
            tokens_per_trial=100_000,
            usd_per_million_tokens=15.0,
        )
        == 0.0
    )


def test_oracle_estimate_accounts_for_its_paid_judge() -> None:
    assert estimate_task_job_usd(
        agents=["oracle"],
        models=None,
        n_attempts=3,
        tokens_per_trial=100_000,
        usd_per_million_tokens=15.0,
    ) == pytest.approx(4.5)


async def test_server_estimate_cannot_be_bypassed_with_caller_chosen_zero(
    client, api_app, session, users, task, tmp_path
) -> None:
    """The caller may raise the estimate, but cannot claim a paid run is free."""
    _with_meter(api_app, tmp_path, max_job_usd=None)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "estimated_usd": 0.0,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["estimated_usd"] > 0
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.estimated_usd == response.json()["estimated_usd"]


async def test_oracle_paid_judge_is_refused_by_server_spend_ceiling(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Credential-free oracle work is not mistaken for spend-free nop work."""
    _with_meter(api_app, tmp_path, max_job_usd=0.01)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["oracle"],
            "estimated_usd": 0.0,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 402, response.text
    assert "exceeds the per-job ceiling" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_job_status_includes_trial_ids_after_ingest(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["job_id"]
    trial_id = uuid4()
    session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job_id,
            trial_name="widget__ticket104",
            task_name="acme/widget",
            agent_name="nop",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.flush()

    response = await client.get(f"/jobs/{job_id}", headers=as_user("dev-contributor"))

    assert response.status_code == 200, response.text
    assert response.json()["trial_ids"] == [str(trial_id)]


async def test_job_status_reports_the_sandbox_stage_the_run_list_shows(
    client, session, users, task
) -> None:
    """The exact-run page reads this route, so it carries the runs list's stage."""
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by="dev-contributor",
        task_id=task.task_id,
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"agents": [{"name": "nop"}]},
        estimated_usd=0.0,
        max_attempts=1,
        credential_source=CredentialSource.UNKNOWN,
        credentials=[],
        env=[],
        sandbox_images=[],
        sandbox_gpus=[],
        gateway_route=None,
    )
    job.external_ref = GcpBatchHandle(
        job_id=job.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(job_name=f"ge-{job.job_id}-agent", state="SCHEDULED"),
    ).model_dump_json()
    session.add(job)
    await session.flush()

    response = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert response.json()["stage"] == "acquiring_capacity"


async def test_job_reads_are_never_shared_across_dev_principals(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Owner data, hidden 404s, and auth failures share a private cache policy."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    path = f"/jobs/{created.json()['job_id']}"

    responses = [
        await client.get(path, headers=as_user("dev-contributor")),
        await client.get(path, headers=as_user("dev-reviewer")),
        await client.get(path, headers=as_user("dev-admin")),
        await client.get(path, headers={"Authorization": "Bearer invalid"}),
    ]

    assert [response.status_code for response in responses] == [200, 404, 200, 401]
    for response in responses:
        assert response.headers["cache-control"] == "private, no-store"
        assert "X-Dev-User" in response.headers["vary"].split(", ")


async def test_cancel_stops_a_running_job(
    client, api_app, session, users, task, tmp_path
) -> None:
    class RecordingRunner:
        def __init__(self) -> None:
            self.cancelled: list[RunHandle] = []
            self.discarded: list[object] = []

        async def cancel(self, handle: RunHandle) -> RunHandle:
            self.cancelled.append(handle)
            return handle.model_copy(
                update={"status": RunStatus.CANCELLED, "finished_at": datetime.now(UTC)}
            )

        async def status(self, handle: RunHandle) -> RunHandle:
            return handle.model_copy(
                update={"status": RunStatus.CANCELLED, "finished_at": datetime.now(UTC)}
            )

        async def collect(self, handle: RunHandle) -> dict[str, object]:
            raise FileNotFoundError("cancelled run wrote no aggregate")

        async def runtime_state(self, job_id) -> RuntimeState:
            return RuntimeState.ACTIVE

        def discard_secrets(self, job_id) -> None:
            self.discarded.append(job_id)

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    job.status = RunStatus.RUNNING
    job.external_ref = "ticket-104-runtime"
    job.output_dir = str(tmp_path / "jobs" / str(job.job_id))
    job.workflow_run_id = "test-run-fixture"  # owned by its workflow
    await session.flush()

    runner = RecordingRunner()
    api_app.state.services = replace(api_app.state.services, runner=runner)
    response = await client.post(
        f"/jobs/{job.job_id}/cancel", headers=as_user("dev-contributor")
    )

    # The request records intent only; the worker owns runner IO, the durable
    # terminal transition, and credential cleanup on its next poll.
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "running"
    assert runner.cancelled == []
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.cancel_requested_at is not None

    # The worker observes the durable cancelled handle, performs its credential
    # cleanup, and only then makes the database row terminal.
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    worker = JobService(lambda: session, api_app.state.services, WorkerSettings())
    outcome = await worker.poll(session, job)
    assert outcome.status is RunStatus.CANCELLED
    assert len(runner.cancelled) == 1
    assert runner.cancelled[0].job_id == job.job_id
    assert runner.cancelled[0].external_ref == "ticket-104-runtime"
    assert runner.discarded == [job.job_id]
    assert job.status is RunStatus.CANCELLED
    assert job.finished_at is not None


async def test_cancel_intent_is_accepted_when_runner_signal_fails(
    client, api_app, session, users, task, tmp_path
) -> None:
    class CrashingRunner:
        async def runtime_state(self, job_id) -> RuntimeState:
            return RuntimeState.ACTIVE

        async def cancel(self, handle: RunHandle) -> RunHandle:
            raise RuntimeError("simulated API process failure")

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    job.status = RunStatus.RUNNING
    job.external_ref = "ticket-104-runtime"
    job.workflow_run_id = "test-run-fixture"  # owned by its workflow
    await session.flush()
    api_app.state.services = replace(api_app.state.services, runner=CrashingRunner())

    response = await client.post(
        f"/jobs/{job.job_id}/cancel", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "running"
    assert response.json()["cancel_requested_at"] is not None
    read_back = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )
    assert read_back.status_code == 200, read_back.text
    assert (
        read_back.json()["cancel_requested_at"]
        == response.json()["cancel_requested_at"]
    )
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.cancel_requested_at is not None


async def test_cancel_intent_is_accepted_when_runtime_probe_fails(
    client, api_app, session, users, task, tmp_path
) -> None:
    class UnprovableRunner:
        async def runtime_state(self, job_id) -> RuntimeState:
            raise OSError("simulated probe failure")

        async def cancel(self, handle: RunHandle) -> RunHandle:
            pytest.fail("an unproven runtime must not be signalled by the API")

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    job.status = RunStatus.RUNNING
    job.external_ref = "ticket-104-runtime"
    job.workflow_run_id = "test-run-fixture"  # owned by its workflow
    await session.flush()
    api_app.state.services = replace(api_app.state.services, runner=UnprovableRunner())

    response = await client.post(
        f"/jobs/{job.job_id}/cancel", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "running"
    assert response.json()["cancel_requested_at"] is not None
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.cancel_requested_at is not None


async def test_cancel_records_pending_intent_before_any_runner_call(
    client, api_app, session, users, task, tmp_path
) -> None:
    class RefusingRunner:
        def __init__(self) -> None:
            self.discarded: list[object] = []

        async def cancel(self, handle: RunHandle) -> RunHandle:
            pytest.fail(f"pending job unexpectedly reached runner: {handle.job_id}")

        async def runtime_state(self, job_id) -> RuntimeState:
            return RuntimeState.INACTIVE

        def discard_secrets(self, job_id) -> None:
            self.discarded.append(job_id)

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    runner = RefusingRunner()
    api_app.state.services = replace(api_app.state.services, runner=runner)

    cancelled = await client.post(
        f"/jobs/{created.json()['job_id']}/cancel",
        headers=as_user("dev-contributor"),
    )

    assert cancelled.status_code == 202, cancelled.text
    assert cancelled.json()["status"] == "pending"
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.cancel_requested_at is not None
    assert runner.discarded == []

    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    worker = JobService(lambda: session, api_app.state.services, WorkerSettings())
    job_id = job.job_id
    await drive(worker)
    # Each step closes its session; read the row the steps wrote.
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    assert job.status is RunStatus.CANCELLED
    assert runner.discarded == [job.job_id]


async def test_cancel_accepts_a_pending_job_with_an_unproven_runtime(
    client, api_app, session, users, task, tmp_path
) -> None:
    class ActiveRunner:
        def __init__(self) -> None:
            self.discarded: list[object] = []

        async def runtime_state(self, job_id) -> RuntimeState:
            return RuntimeState.ACTIVE

        def discard_secrets(self, job_id) -> None:
            self.discarded.append(job_id)

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    runner = ActiveRunner()
    api_app.state.services = replace(api_app.state.services, runner=runner)

    response = await client.post(
        f"/jobs/{created.json()['job_id']}/cancel",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    assert job.status is RunStatus.PENDING
    assert job.cancel_requested_at is not None
    assert runner.discarded == []


async def test_cancel_accepts_a_running_job_after_its_runtime_has_stopped(
    client, api_app, session, users, task, tmp_path
) -> None:
    class InactiveRunner:
        def __init__(self) -> None:
            self.cancelled: list[RunHandle] = []

        async def runtime_state(self, job_id) -> RuntimeState:
            return RuntimeState.INACTIVE

        async def cancel(self, handle: RunHandle) -> RunHandle:
            self.cancelled.append(handle)
            return handle.model_copy(update={"status": RunStatus.CANCELLED})

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    job.status = RunStatus.RUNNING
    job.external_ref = "stale-pid"
    await session.flush()
    runner = InactiveRunner()
    api_app.state.services = replace(api_app.state.services, runner=runner)

    response = await client.post(
        f"/jobs/{job.job_id}/cancel", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    assert runner.cancelled == []
    assert job.status is RunStatus.RUNNING
    assert job.cancel_requested_at is not None


async def test_cancel_hides_someone_elses_job(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )

    refused = await client.post(
        f"/jobs/{created.json()['job_id']}/cancel",
        headers=as_user("dev-reviewer"),
    )

    assert refused.status_code == 404
    job = await session.get(JobSubmission, created.json()["job_id"])
    assert job is not None
    assert job.status is RunStatus.PENDING


async def test_retryable_agent_failure_creates_one_linked_replacement(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.last_error = "runner connection reset"
    source.litellm_key = "plaintext-platform-key-must-not-be-replayed"
    source.judge_estimated_usd = 0.4
    source.finished_at = datetime.now(UTC)
    await session.flush()

    responses = [
        await client.post(
            f"/jobs/{source.job_id}/retry-agent",
            headers=as_user("dev-contributor"),
        )
        for _ in range(2)
    ]

    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json()["job_id"] == responses[1].json()["job_id"]
    replacement_id = responses[0].json()["job_id"]
    assert responses[0].json()["retry_of_job_id"] == str(source.job_id)
    assert responses[0].json()["environment"] == source.environment
    replacement = await session.get(JobSubmission, replacement_id)
    assert replacement is not None
    assert replacement.harbor_job_config == source.harbor_job_config
    assert replacement.litellm_key is None
    assert replacement.judge_estimated_usd == 0.4
    source_read = await client.get(
        f"/jobs/{source.job_id}", headers=as_user("dev-contributor")
    )
    assert source_read.json()["replaced_by_job_id"] == replacement_id
    assert source_read.json()["replaced_by_job_status"] == "pending"
    assert source.status is RunStatus.FAILED
    assert source.last_error == "runner connection reset"


@pytest.mark.parametrize("deletion", ["owner-confirmation", "stale-tombstone"])
async def test_agent_retry_refuses_an_owner_deleted_source(
    client, api_app, session, users, task, tmp_path, deletion
) -> None:
    """Deleted failures cannot create retry work, including a stale ORM source."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    if deletion == "owner-confirmation":
        preview = await client.post(
            "/runs/delete/preview",
            json={"job_ids": [str(source.job_id)]},
            headers=as_user("dev-contributor"),
        )
        assert preview.status_code == 200, preview.text
        confirmed = await client.post(
            "/runs/delete",
            json={"preview_token": preview.json()["preview_token"]},
            headers=as_user("dev-contributor"),
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["deleted_job_ids"] == [str(source.job_id)]
    else:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == source.job_id)
            .values(purged_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        assert source.purged_at is None
    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == f"no job {source.job_id}"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


async def test_agent_retry_of_a_job_that_died_while_held_keeps_the_hold(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex security, PR 425: a held job that died retryably (lease expiry,
    transport) must hand its publish hold to the clone, so the worker rechecks
    and remaps before launch. Red before: the clone launched unresolved."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    # As production holds it: the task names an image still unpublished, unfrozen.
    task.runtime_image_references = ["unpublished-env:1"]
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.clear()
    source.wait_reason = "image_publish"
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.last_error = "lease expired while waiting for image publish"
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    workflow_id = f"dataset-images/plain/{task.org}"
    assert replacement.wait_reason == "image_publish"
    assert replacement.last_error == f"waiting for image publish {workflow_id}"


async def test_a_non_admin_retry_waits_on_the_image_publish(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A retry a user may press holds like an admin's: the worker starts the publish,
    where the job used to launch without its image."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    task.runtime_image_references = ["unpublished-env:1"]
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.clear()
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.wait_reason == "image_publish"


async def test_agent_retry_leaves_a_newly_mapped_image_to_the_workers_probe(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex, PR 1298: a replacement maps refs its source never froze; those wait on
    the worker's probe like the copied ones, never holding the retry's request."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    repository = "us-east1-docker.pkg.dev/p/ge/collector"
    digest = "sha256:" + "e" * 64
    await record_registry_image(session, "collector:1", f"{repository}:1", digest)
    task.runtime_image_references = [*task.runtime_image_references, "collector:1"]
    await session.flush()
    gone = f"{repository}@{digest}"

    probes: list[set[str]] = []

    async def liveness(refs: set[str]) -> set[str]:
        """Records a probe; the retry must not make one."""
        probes.append(refs)
        return refs & {gone}

    previous = getattr(api_app.state, "image_liveness", None)
    api_app.state.image_liveness = liveness
    try:
        response = await client.post(
            f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
        )
    finally:
        api_app.state.image_liveness = previous

    assert response.status_code == 202, response.text
    assert probes == []
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.wait_reason == "sandbox_preflight"
    await session.refresh(replacement, ["sandbox_images"])
    assert gone in {row.registry_reference for row in replacement.sandbox_images}


async def test_agent_retry_leaves_a_copied_image_to_the_workers_probe(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A retry never waits on the registry: its copied images hold it for the worker's
    one probe at claim, which fails a since-deleted digest before launch (427)."""
    from ge_api.db.tables import JobSandboxImage

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    gone = "us-east1-docker.pkg.dev/p/ge/ds-env@sha256:" + "e" * 64
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.append(
        JobSandboxImage(reference="ds-env:1", registry_reference=gone)
    )
    await session.flush()

    probes: list[set[str]] = []

    async def liveness(refs: set[str]) -> set[str]:
        """Records a probe; the retry must not make one."""
        probes.append(refs)
        return {gone}

    previous = getattr(api_app.state, "image_liveness", None)
    api_app.state.image_liveness = liveness
    try:
        response = await client.post(
            f"/jobs/{source.job_id}/retry-agent",
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.state.image_liveness = previous
    assert response.status_code == 202, response.text
    assert probes == []
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.wait_reason == "sandbox_preflight"


async def test_agent_retry_refuses_when_the_task_is_no_longer_visible(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    task.contributor_id = "dev-reviewer"
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == f"no task {task.task_id}"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


async def test_agent_retry_refuses_while_an_unrelated_task_run_is_active(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    newer = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert newer.status_code == 202, newer.text

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert "active job" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


async def _failed_openrouter_source(client, api_app, session, task, tmp_path):
    _with_meter(api_app, tmp_path, max_job_usd=10)
    api_app.state.services = replace(
        api_app.state.services, model_gateway=_PreparedOpenRouterGateway()
    )
    await _store_openrouter_list(session)
    original = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "original_route_key",
            "secret": "sk-or-v1-original-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert original.status_code == 201, original.text
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "credential_id": original.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    return source


async def test_agent_retry_rejects_different_provider_for_persisted_route(
    client, api_app, session, users, task, tmp_path
) -> None:
    source = await _failed_openrouter_source(client, api_app, session, task, tmp_path)
    incompatible = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "wrong_route_provider",
            "secret": "sk-proj-" + "R7mQ4xZ" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert incompatible.status_code == 201, incompatible.text

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        json={"credential_id": incompatible.json()["credential_id"]},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert "provider does not match" in response.json()["detail"]


async def test_agent_retry_rejects_oauth_for_api_key_route(
    client, api_app, session, users, task, tmp_path
) -> None:
    source = await _failed_openrouter_source(client, api_app, session, task, tmp_path)
    oauth = UserCredential(
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="incompatible_oauth",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="oauth.json",
    )
    session.add(oauth)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        json={"credential_id": str(oauth.credential_id)},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert "requires an API-key" in response.json()["detail"]


async def test_agent_retry_accepts_compatible_openrouter_api_key(
    client, api_app, session, users, task, tmp_path
) -> None:
    source = await _failed_openrouter_source(client, api_app, session, task, tmp_path)
    compatible = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "replacement_route_key",
            "secret": "sk-or-v1-replacement-shaped-B8y_Ld4Rx9Fy3nRx9Fy3n",
        },
        headers=as_user("dev-contributor"),
    )
    assert compatible.status_code == 201, compatible.text

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        json={"credential_id": compatible.json()["credential_id"]},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.model_route is not None
    assert replacement.model_route.route_id != source.model_route.route_id
    assert (
        str(replacement.model_route.credential_id) == compatible.json()["credential_id"]
    )
    assert replacement.model_route.credential_source is CredentialSource.BYO_API_KEY
    gateway = api_app.state.services.model_gateway
    assert isinstance(gateway, _PreparedOpenRouterGateway)
    assert len(gateway.selections) == 2


async def test_agent_retry_refuses_a_route_key_edited_before_enqueue(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    import ge_api.services.jobs as jobs_service
    from ge_core.ports.model_gateway import UsageDisposition

    source = await _failed_openrouter_source(client, api_app, session, task, tmp_path)
    lock_retry = jobs_service._lock_retry_scope_and_refuse_active

    async def edit_while_retry_waits(locked_session, **kwargs):
        await lock_retry(locked_session, **kwargs)
        await locked_session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == source.model_route.credential_id)
            .values(secret_ref="file:edited-in-place")
        )

    monkeypatch.setattr(
        jobs_service, "_lock_retry_scope_and_refuse_active", edit_while_retry_waits
    )
    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "OpenRouter credential became unusable before enqueue"
    )
    gateway = api_app.state.services.model_gateway
    assert [usage.disposition for _, usage in gateway.finished] == [
        UsageDisposition.ABANDONED_BEFORE_ENQUEUE
    ]


async def test_route_less_agent_retry_rejects_override_incompatible_with_harness(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    anthropic = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "original_claude_key",
            "secret": "sk-ant-api03-" + "Zq7Wm2p" * 8,
        },
        headers=as_user("dev-contributor"),
    )
    assert anthropic.status_code == 201, anthropic.text
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
            "credential_id": anthropic.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    assert source.model_route is None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    openai = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "wrong_claude_provider",
            "secret": "sk-proj-" + "R7mQ4xZ" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert openai.status_code == 201, openai.text

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        json={"credential_id": openai.json()["credential_id"]},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert "cannot run claude-code" in response.json()["detail"]


async def test_route_less_agent_retry_refuses_ambiguous_stored_credentials(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    original = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "first_claude_key",
            "secret": "sk-ant-api03-" + "Aa7Wm2p" * 8,
        },
        headers=as_user("dev-contributor"),
    )
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
            "credential_id": original.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.credentials.clear()
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    second = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "second_claude_key",
            "secret": "sk-ant-api03-" + "Bb8Xn3q" * 8,
        },
        headers=as_user("dev-contributor"),
    )
    assert second.status_code == 201, second.text
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert "more than one stored credential" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


async def test_a_model_route_agent_retry_with_a_judge_keeps_its_agent_credential(
    client, api_app, session, users, task, tmp_path
) -> None:
    """The judge was re-selected with no agents, and selection returned the
    lone other default as an agent credential that replaced the route's own."""
    from run_groups_api_support import _model_route

    _with_meter(api_app, tmp_path, max_job_usd=None)
    gateway = _PreparedOpenRouterGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    router = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-router-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert router.status_code == 201, router.text
    router_id = UUID(router.json()["credential_id"])
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    # hermes, because pinned Harbor routes OpenRouter for it and refuses nop; the entry
    # is what `_agent_entries` writes for the route's target below.
    config = dict(source.harbor_job_config)
    config["agents"] = [{"name": "hermes", "model_name": "openrouter/model-a"}]
    source.harbor_job_config = config
    judge = await _openai_key(client, "judge")
    stray = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "stray_default",
            "secret": "sk-ant-oat01-" + "A9x_Kd3" * 8,
        },
        headers=as_user("dev-contributor"),
    )
    assert stray.status_code == 201, stray.text
    designated = await client.put(
        f"/settings/credentials/{stray.json()['credential_id']}/default",
        headers=as_user("dev-contributor"),
    )
    assert designated.status_code == 200, designated.text
    source.credentials[:] = [
        JobCredential(role=CredentialRole.AGENT, credential_id=router_id),
        JobCredential(role=CredentialRole.JUDGE, credential_id=UUID(judge)),
    ]
    source.model_route = _model_route(router_id, model="model-a")
    source.model_route.targets[0].harness_name = "hermes"
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    await session.refresh(replacement, ["credentials"])
    assert {row.role: row.credential_id for row in replacement.credentials} == {
        CredentialRole.AGENT: router_id,
        CredentialRole.JUDGE: UUID(judge),
    }


@pytest.mark.parametrize(
    ("source_selector", "status"),
    [(None, 202), ("claude-code", 409)],
    ids=["no_selector", "stored_selector"],
)
async def test_a_model_route_retry_keeps_a_google_judge_key_only_with_no_selector(
    client, api_app, session, users, task, tmp_path, source_selector, status
) -> None:
    """The model-route branch re-selects the stored judge itself, so a Google key stays
    only when the stored env names no judge selector."""
    from run_groups_api_support import _model_route

    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    api_app.state.services = replace(
        api_app.state.services, model_gateway=_PreparedOpenRouterGateway()
    )
    await _store_openrouter_list(session)
    router = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-router-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert router.status_code == 201, router.text
    router_id = UUID(router.json()["credential_id"])
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    # hermes, because pinned Harbor routes OpenRouter for it and refuses nop; the entry
    # is what `_agent_entries` writes for the route's target below.
    config = dict(source.harbor_job_config)
    config["agents"] = [{"name": "hermes", "model_name": "openrouter/model-a"}]
    source.harbor_job_config = config
    judge = await _google_key(client, "gemini")
    source.credentials[:] = [
        JobCredential(role=CredentialRole.AGENT, credential_id=router_id),
        JobCredential(role=CredentialRole.JUDGE, credential_id=UUID(judge)),
    ]
    if source_selector is not None:
        source.env = [JobEnv(name="REWARDKIT_JUDGE", value=source_selector)]
    source.model_route = _model_route(router_id, model="model-a")
    source.model_route.targets[0].harness_name = "hermes"
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == status, response.text
    if status == 409:
        assert _GOOGLE_NAMED_SELECTOR_REFUSAL in response.json()["detail"]
    else:
        replacement = await session.get(JobSubmission, response.json()["job_id"])
        assert replacement is not None
        await session.refresh(replacement, ["credentials"])
        assert {row.role: row.credential_id for row in replacement.credentials} == {
            CredentialRole.AGENT: router_id,
            CredentialRole.JUDGE: UUID(judge),
        }


async def test_concurrent_agent_retries_return_one_replacement(
    engine, tmp_path
) -> None:
    user_id = f"retry-concurrency-{uuid4()}"
    task_id = uuid4()
    source_id = uuid4()
    digest = "sha256:" + "d" * 64
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO tasks (task_id, org, name, version, digest, "
                "archive_digest, state, contributor_id, title, domain) VALUES "
                "(:task, 'test', 'retry-concurrent', 1, :digest, :digest, "
                "'draft'::review_state, :user, 'retry concurrent', 'test')"
            ),
            {"task": task_id, "digest": digest, "user": user_id},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO job_submissions "
                "(job_id, kind, submitted_by, task_id, status, environment, "
                "harbor_job_config, estimated_usd, failure_stage, "
                "failure_reason, failure_retryable, finished_at) VALUES "
                "(:job, 'harbor_run', :user, :task, 'failed'::run_status, "
                "'docker', CAST(:config AS jsonb), 0, 'agent', "
                "'runner_transport', true, now())"
            ),
            {
                "job": source_id,
                "user": user_id,
                "task": task_id,
                "config": json.dumps({"agents": [{"name": "nop"}]}),
            },
        )

    factory = async_sessionmaker(engine, expire_on_commit=False)
    meter = NoopCostMeter(MeterSettings())

    async def retry_once() -> UUID:
        async with factory() as isolated:
            replacement = await retry_agent_job(
                isolated,
                source_id,
                meter=meter,
                principal=Principal(user_id=user_id, role=Role.CONTRIBUTOR),
                may_spend_owner_keys=False,
            )
            await isolated.commit()
            return replacement.job_id

    try:
        first, second = await asyncio.gather(retry_once(), retry_once())
        assert first == second
        async with factory() as verify:
            assert (
                await verify.scalar(
                    sa.select(sa.func.count())
                    .select_from(JobSubmission)
                    .where(JobSubmission.retry_of_job_id == source_id)
                )
                == 1
            )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"), {"task": task_id}
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


async def test_concurrent_grading_retries_return_one_replacement(
    engine, tmp_path
) -> None:
    from ge_core.adapters.local_storage import LocalFileStorage

    user_id = f"grading-retry-concurrency-{uuid4()}"
    task_id = uuid4()
    source_id = uuid4()
    trial_id = uuid4()
    digest = "sha256:" + "e" * 64
    storage = LocalFileStorage(tmp_path / "concurrent-grading-blobs")
    archive_digest = (
        await storage.put_dir_layered(
            write_bundle(tmp_path / "concurrent-grading-bundle")
        )
    ).digest
    # The worker's layout and ship (457): a regrade reads only the shipped tree.
    job_dir = tmp_path / "concurrent-grading-source" / str(source_id)
    source_dir = job_dir / "jobs" / str(source_id)
    trial_name = "widget__grading-concurrent"
    trial_dir = source_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    shipped_digest = (await storage.put_dir_layered(job_dir)).digest
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO tasks (task_id, org, name, version, digest, "
                "archive_digest, state, contributor_id, title, domain) VALUES "
                "(:task, 'test', 'grading-retry-concurrent', 1, :digest, :archive, "
                "'draft'::review_state, :user, 'grading retry concurrent', 'test')"
            ),
            {
                "task": task_id,
                "digest": digest,
                "archive": archive_digest,
                "user": user_id,
            },
        )
        await connection.execute(
            sa.text(
                "INSERT INTO job_submissions "
                "(job_id, kind, submitted_by, task_id, status, environment, "
                "harbor_job_config, estimated_usd, output_dir, finished_at) VALUES "
                "(:job, 'harbor_run', :user, :task, 'succeeded'::run_status, "
                "'docker', CAST(:config AS jsonb), 0, :output, now())"
            ),
            {
                "job": source_id,
                "user": user_id,
                "task": task_id,
                "config": json.dumps({"agents": [{"name": "nop"}]}),
                "output": str(source_dir),
            },
        )
        await connection.execute(
            sa.text(
                "INSERT INTO jobs "
                "(job_id, harbor_payload, n_total_trials, n_completed_trials, "
                "n_errored_trials, n_running_trials, n_pending_trials, "
                "n_cancelled_trials, n_retries) VALUES "
                "(:job, '{}'::jsonb, 1, 0, 1, 0, 0, 0, 0)"
            ),
            {"job": source_id},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO job_provider_phases "
                "(job_id, phase, provider, external_job_name, output_digest) "
                "VALUES (:job, :phase, 'docker', :name, :digest)"
            ),
            {
                "job": source_id,
                "phase": LOCAL_SHIP_PHASE,
                "name": str(source_id),
                "digest": shipped_digest,
            },
        )
        await connection.execute(
            sa.text(
                "INSERT INTO trials "
                "(trial_id, job_id, trial_name, task_id, task_name, task_digest, "
                "agent_name, submitted_by, credential_source, exception_type, "
                "harbor_payload) VALUES "
                "(:trial, :job, :trial_name, :task, 'test/grading-retry-concurrent', "
                ":digest, 'nop', :user, 'unknown'::credential_source, "
                "'VerifierTimeoutError', CAST(:payload AS jsonb))"
            ),
            {
                "trial": trial_id,
                "job": source_id,
                "trial_name": trial_name,
                "task": task_id,
                "digest": digest,
                "user": user_id,
                "payload": json.dumps({"agent_result": {"completed": True}}),
            },
        )

    factory = async_sessionmaker(engine, expire_on_commit=False)
    meter = NoopCostMeter(MeterSettings())
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)

    async def retry_once() -> UUID:
        async with factory() as isolated:
            replacement = await retry_grading_job(
                isolated,
                trial_id,
                meter=meter,
                principal=principal,
                storage=storage,
                may_spend_owner_keys=False,
            )
            await isolated.commit()
            return replacement.job_id

    try:
        first, second = await asyncio.gather(retry_once(), retry_once())
        assert first == second
        async with factory() as verify:
            assert (
                await verify.scalar(
                    sa.select(sa.func.count())
                    .select_from(JobSubmission)
                    .where(JobSubmission.retry_of_trial_id == trial_id)
                )
                == 1
            )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE retry_of_trial_id = :trial"),
                {"trial": trial_id},
            )
            await connection.execute(
                sa.text("DELETE FROM trials WHERE trial_id = :trial"),
                {"trial": trial_id},
            )
            await connection.execute(
                sa.text("DELETE FROM jobs WHERE job_id = :job"), {"job": source_id}
            )
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"), {"task": task_id}
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


@pytest.mark.parametrize(
    ("run_status", "failure_reason", "failure_retryable"),
    [
        (RunStatus.SUCCEEDED, None, None),
        (RunStatus.CANCELLED, None, None),
        (RunStatus.FAILED, "credential_unusable", False),
        (RunStatus.FAILED, "environment_configuration", False),
    ],
)
async def test_agent_retry_excludes_nonretryable_terminal_outcomes(
    client,
    api_app,
    session,
    users,
    task,
    tmp_path,
    run_status,
    failure_reason,
    failure_retryable,
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = run_status
    source.failure_stage = "agent" if failure_reason else None
    source.failure_reason = failure_reason
    source.failure_retryable = failure_retryable
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "this attempt has no retryable agent failure"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


@pytest.mark.parametrize("unsupported_kind", [GATE_KIND, TRIAL_ANALYZE_KIND])
async def test_agent_retry_excludes_non_harbor_job_kinds(
    client, api_app, session, users, task, tmp_path, unsupported_kind
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.kind = unsupported_kind
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "this attempt has no retryable agent failure"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


async def _failed_grading_source(
    client, api_app, session, task, tmp_path, *, suffix: str, prepare=None
):
    """A failed job with a retained trial; *prepare* edits it before it ships."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source.litellm_key = "plaintext-platform-key-must-not-be-replayed"
    trial_name = f"widget__{suffix}"
    trial_dir = local_trial_dir(
        tmp_path / f"grading-source-{suffix}", source, trial_name
    )
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    if prepare is not None:
        prepare(trial_dir)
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
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        exception_type="VerifierTimeoutError",
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(trial)
    await session.flush()
    return source, trial, trial_dir


async def test_trial_read_projects_judge_selectors_from_source_job_env(
    client, api_app, session, users, task, tmp_path
) -> None:
    """430: `TrialRead.judge` reads the trial's own job `JobEnv` rows the same
    way `grading_source_judge` does one job at a time -- the reviewed selectors
    a submission or a regrade actually admitted, never the current registry."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-projection"
    )
    source.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="codex"),
        JobEnv(name="REWARDKIT_MODEL", value="gpt-5.4"),
    ]
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    listed = await client.get(
        "/trials",
        params={"job_id": str(source.job_id)},
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["judge"] == {
        "backend": "codex",
        "model": "gpt-5.4",
        "effort": None,
    }
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["judge"] == {
        "backend": "codex",
        "model": "gpt-5.4",
        "effort": None,
    }


async def test_trial_read_projects_the_level_under_the_judges_own_selector(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A codex judge's stored level is read back, not only agy's (2026-11-10)."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-level-projection"
    )
    source.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="codex"),
        JobEnv(name="REWARDKIT_MODEL", value="gpt-5.4"),
        JobEnv(name="CODEX_MODEL_EFFORT", value="ultra"),
    ]
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["judge"] == {
        "backend": "codex",
        "model": "gpt-5.4",
        "effort": "ultra",
    }


async def test_trial_read_judge_is_null_when_the_job_ran_no_judge(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A programmatically-verified trial's job carries no `REWARDKIT_JUDGE`
    row, and the projection must say so rather than inventing a backend."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="no-judge"
    )

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["judge"] is None


async def test_grading_retry_refuses_when_the_task_is_no_longer_visible(
    client, api_app, session, users, task, tmp_path
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="hidden"
    )
    task.contributor_id = "dev-reviewer"
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == f"no task {task.task_id}"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def _task_version(session, bundle_storage, tmp_path, *, label: str, steps: str):
    """Another version of `acme/widget`, its task.toml extended with *steps*."""
    root = write_bundle(tmp_path / f"bundle-{label}")
    task_toml = root / "task.toml"
    task_toml.write_text(
        task_toml.read_text().replace(
            'description = "Q3 ledger reconciliation"', f'description = "{label}"'
        )
        + steps
    )
    return (await ingest_bundle(session, bundle_storage, CONTRIBUTOR, root)).task


_SHARED_STEP = (
    '\n[[steps]]\nname = "phase-one"\n[steps.verifier]\nenvironment_mode = "shared"\n'
)
_SEPARATE_STEP = '\n[[steps]]\nname = "phase-one"\n'


async def _reship(api_app, session, trial: Trial) -> None:
    """Ship the trial's job folder again after a test reshaped it, as the worker
    ships a finished run (457): a regrade reads only the shipped tree."""
    source = await session.get(JobSubmission, trial.job_id)
    assert source is not None
    await ship_local_run(session, source, api_app.state.services.storage)


def _as_multi_step_tree(trial_dir: Path) -> None:
    """Move a recorded trial's agent outputs under `steps/phase-one/`, where Harbor
    writes them for a multi-step trial (Nemotron 9936ea3f: no top-level agent/)."""
    step = trial_dir / "steps" / "phase-one"
    step.mkdir(parents=True)
    (trial_dir / "agent").rename(step / "agent")
    (trial_dir / "artifacts").rename(step / "artifacts")


_STEP_PAYLOAD = {
    "agent_result": None,
    "step_results": [{"step_name": "phase-one", "agent_result": {"completed": True}}],
}


async def test_a_shared_step_with_its_container_record_is_regradable(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Harbor rebuilds a shared step's container from the trial's record, so a trial
    that kept one is offered and queued like any other (2026-10-15)."""
    root = write_bundle(tmp_path / "shared-recorded-bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + _SHARED_STEP)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="shared-recorded"
    )
    _as_multi_step_tree(trial_dir)
    # Harbor's own writer, from a tar shaped like the container's changed paths.
    answer = tmp_path / "answer.txt"
    answer.write_text("42\n")
    archive = tmp_path / "changed.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(answer, arcname="app/answer.txt")
    write_record(
        archive, trial_dir / "steps" / "phase-one" / "state", [], time=1760550000
    )
    trial.harbor_payload = {
        "agent_result": None,
        "step_results": [
            {
                "step_name": "phase-one",
                "agent_result": {"completed": True},
                "container_state": {"path": "steps/phase-one/state", "entries": 1},
            }
        ],
    }
    await _reship(api_app, session, trial)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.json()["grading_retryable"] is True, detail.text
    assert response.status_code == 202, response.text


async def test_grading_retry_accepts_a_shared_step_without_a_record(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """A shared step from a trial with no container state record (every trial before
    2026-10-15, e.g. 9936ea3f) regrades: Harbor keeps its recorded verdict."""
    root = write_bundle(tmp_path / "multi-step-bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + _SHARED_STEP)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="multi-step-shared"
    )
    _as_multi_step_tree(trial_dir)
    trial.harbor_payload = _STEP_PAYLOAD
    await _reship(api_app, session, trial)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is True
    assert detail.json()["grading_retry_reason"] is None
    assert response.status_code == 202, response.text


async def test_a_multi_step_trial_with_separate_steps_is_regradable(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Harbor records multi-step agent results per step; none is missing."""
    root = write_bundle(tmp_path / "multi-step-bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + _SEPARATE_STEP)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="multi-step-ok"
    )
    _as_multi_step_tree(trial_dir)
    trial.harbor_payload = _STEP_PAYLOAD
    await _reship(api_app, session, trial)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is True
    assert response.status_code == 202, response.text


async def test_grading_retry_targets_another_version_of_the_task(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """The latest visible version of the same task grades the trial; the job runs it."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="cross-version"
    )
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")
    assert (newer.org, newer.name) == (task.org, task.name)
    assert newer.version > task.version

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(newer.task_id)},
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert [
        (v["task_id"], v["default"]) for v in detail.json()["grading_task_versions"]
    ] == [(str(newer.task_id), True), (str(task.task_id), False)]
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert retry.task_id == newer.task_id
    assert retry.harbor_job_config["tasks"] == [{"path": f"cas:{newer.archive_digest}"}]
    # Batch ingest binds the grader's task to exactly the version this job names.
    from ge_api.services.results import _configured_task_digests

    assert await _configured_task_digests(session, retry.job_id, bundle_storage) == {
        newer.digest
    }


async def test_a_regrade_keeps_its_version_after_an_update_moves_its_manifest(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """A fork Update may store a version's modes onto another manifest after a regrade
    named the first; Batch ingest still binds the grader to that version."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="moved-manifest"
    )
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(newer.task_id)},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    named = newer.archive_digest
    # The Update's re-point: the same files, stored again with a script's mode flipped.
    script = tmp_path / "bundle-v2" / "tests" / "test.sh"
    script.chmod(0o644 if script.stat().st_mode & 0o111 else 0o755)
    moved = await bundle_storage.put_dir_layered(tmp_path / "bundle-v2")
    newer.archive_digest = moved.digest
    await session.flush()
    assert retry.harbor_job_config["tasks"] == [{"path": f"cas:{named}"}]
    assert moved.digest != named
    from ge_api.services.results import _configured_task_digests

    assert await _configured_task_digests(session, retry.job_id, bundle_storage) == {
        newer.digest
    }


async def test_a_newer_version_takes_over_from_a_shared_own_version(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Nemotron 9936ea3f: its own shared-step version can regrade, and a counted
    regrade still takes the newer one with nothing named."""
    root = write_bundle(tmp_path / "shared-own")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + _SHARED_STEP)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="default-newest"
    )
    _as_multi_step_tree(trial_dir)
    trial.harbor_payload = _STEP_PAYLOAD
    newer = await _task_version(
        session, bundle_storage, tmp_path, label="fixed", steps=_SEPARATE_STEP
    )
    await _reship(api_app, session, trial)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    unnamed = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.json()["grading_retryable"] is True
    (default,) = [v for v in detail.json()["grading_task_versions"] if v["default"]]
    assert default["task_id"] == str(newer.task_id)
    (offered,) = [
        v
        for v in detail.json()["grading_task_versions"]
        if v["task_id"] == str(newer.task_id)
    ]
    assert offered["refusal"] is None
    assert unnamed.status_code == 202, unnamed.text
    latest = await session.get(JobSubmission, unnamed.json()["job_id"])
    assert latest is not None
    assert latest.task_id == newer.task_id


async def test_a_latest_version_with_other_steps_refuses_the_regrade(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Harbor replays the recorded steps by name, so a latest version whose steps
    differ refuses up front, and the regrade never falls back to an older version."""
    root = write_bundle(tmp_path / "shared-own-steps")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + _SHARED_STEP)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="other-steps"
    )
    trial.harbor_payload = _STEP_PAYLOAD
    renamed = await _task_version(
        session,
        bundle_storage,
        tmp_path,
        label="renamed",
        steps='\n[[steps]]\nname = "phase-two"\n',
    )
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.json()["grading_retryable"] is False
    assert "differ from the recorded trial" in detail.json()["grading_retry_reason"]
    assert response.status_code == 409, response.text
    (newer,) = [
        v
        for v in detail.json()["grading_task_versions"]
        if v["task_id"] == str(renamed.task_id)
    ]
    assert "differ from the recorded trial" in newer["refusal"]


async def test_an_unreadable_latest_version_holds_the_regrade(
    client, api_app, session, users, task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A latest version whose bundle cannot be read is listed as such, and the regrade
    waits for it instead of grading against an older version."""
    from ge_api.services import regrade

    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="sibling-down"
    )
    sibling = await _task_version(
        session, bundle_storage, tmp_path, label="v2", steps=""
    )
    original = regrade.stored_task_regrade_reasons

    async def flaky(target, **kwargs):
        """The sibling's bundle read fails; every other read is real."""
        if target.task_id == sibling.task_id:
            raise regrade.RegradeEligibilityUnavailable("store hiccup")
        return await original(target, **kwargs)

    monkeypatch.setattr(regrade, "stored_task_regrade_reasons", flaky)
    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.json()["grading_retryable"] is False, detail.text
    (listed,) = [
        v
        for v in detail.json()["grading_task_versions"]
        if v["task_id"] == str(sibling.task_id)
    ]
    assert "temporarily unavailable" in listed["refusal"]


async def test_a_counted_regrade_grades_the_latest_version_whatever_it_names(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Principal, 2026-10-31: a counted regrade picks the latest, no matter what."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="default-own"
    )
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(task.task_id)},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert retry.task_id == newer.task_id


async def test_a_same_version_grading_retry_takes_its_images_from_the_shared_helper(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """A grading retry recomputes its images and hold like every other replacement,
    so a list frozen by an older image index never reaches the regrade."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="shared-images"
    )
    collector = "reg/apex-swe-collector@sha256:" + "c" * 64
    held = {"wait_reason": "image_publish", "last_error": "waiting for image publish"}

    async def recomputed(_session, source, **_kwargs):
        """The shared helper's answer: one recomputed image and a publish hold."""
        assert source.job_id is not None
        return [
            JobSandboxImage(
                reference="apex-swe-collector:0.1.0", registry_reference=collector
            )
        ], held

    monkeypatch.setattr("ge_api.services.jobs.replacement_images", recomputed)
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    await session.refresh(retry, ["sandbox_images"])
    assert [row.registry_reference for row in retry.sandbox_images] == [collector]
    assert retry.wait_reason == "image_publish"


async def test_another_version_is_admitted_on_the_lane_like_a_fresh_run(
    client, api_app, session, users, task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Security review: the source's image admission was for its own version, so
    another version's images and approved bases are resolved again for the lane."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="admit-other"
    )
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")
    admitted: list[object] = []

    async def resolve(selection, *, task, **_kwargs):
        """The lane admission a fresh run of *task* would get."""
        admitted.append((selection.provider, task.task_id))
        return "docker", {
            "source_build_images": {
                "python:3.13-slim": "reg/python@sha256:" + "a" * 64
            },
            "images": {"python:3.13-slim": "reg/python@sha256:" + "a" * 64},
        }

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", resolve)
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(newer.task_id)},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert admitted == [("docker", newer.task_id)]
    assert retry.harbor_job_config["environment"] == {
        "type": "docker",
        "kwargs": {
            "source_build_images": {"python:3.13-slim": "reg/python@sha256:" + "a" * 64}
        },
    }
    assert [row.reference for row in retry.sandbox_images] == ["python:3.13-slim"]


async def test_another_version_on_the_same_lane_takes_its_own_grader_resources(
    client, api_app, session, users, task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A fix that gives its grader a GPU regrades with that GPU: on the source's lane,
    the newer version's admission sets the grader machine, not the old run's sandbox."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="admit-gpu"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = _remote_ref(source.job_id)
    source.sandbox_project_id = "ge-sandbox"
    source.sandbox_region = "us-central1"
    source.sandbox_machine_type = "g2-standard-8"
    source.sandbox_disk_gib = 120
    source.sandbox_gpus = JobSandboxGpu.rows({"agent": {"count": 1, "types": ["T4"]}})
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 1,
    }
    await session.flush()
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")
    asked: list[dict[str, object]] = []

    async def resolve(selection, *, task, **_kwargs):
        """The newer version's gcpbatch admission, its verifier on a leased L4."""
        asked.append(selection.model_dump(exclude_none=True))
        return "gcpbatch", {
            "project_id": selection.project_id,
            "region": selection.region,
            "machine_type": selection.machine_type,
            "disk_gb": selection.disk_gb,
            "gpus": {"verifier": {"count": 1, "types": ["L4"]}},
        }

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", resolve)
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(newer.task_id)},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert [entry["provider"] for entry in asked] == ["gcpbatch"]
    assert retry.environment == "gcpbatch"
    assert (retry.sandbox_project_id, retry.sandbox_region) == (
        "ge-sandbox",
        "us-central1",
    )
    assert (retry.sandbox_machine_type, retry.sandbox_disk_gib) == (
        "g2-standard-8",
        120,
    )
    assert JobSandboxGpu.kwarg(retry.sandbox_gpus) == {
        "verifier": {"count": 1, "types": ["L4"]}
    }


async def test_another_version_waits_on_the_publish_its_admission_started(
    client, api_app, session, users, task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Random Bench bart v2: an unpublished image refused the regrade with a command
    only an operator can run; it now waits on the publish like a fresh admin run."""
    from ge_api.services.sandbox import ImagePublishPending

    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="hold-other"
    )
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")
    kept = "reg/kept@sha256:" + "a" * 64
    published: list[object] = []

    async def pending(_selection, *, image_publisher, **_kwargs):
        """A version whose own image has no row yet, as `resolve_sandbox` raises it."""
        published.append(image_publisher)
        raise ImagePublishPending(
            dataset="example",
            workflow_id="dataset-images/plain/example",
            run_id="run-1",
            environment_kwargs={"images": {"kept:1": kept}},
            environment="docker",
        )

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", pending)
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(newer.task_id)},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert len(published) == 1
    assert retry.wait_reason == "image_publish"
    assert retry.last_error == "waiting for image publish dataset-images/plain/example"
    assert [row.reference for row in retry.sandbox_images] == ["kept:1"]


async def test_a_pinned_regrade_never_moves_to_another_version(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """A run-group slot is one round's version: its regrade stays there even when
    only a newer version could grade it (here the own version's steps differ)."""
    root = write_bundle(tmp_path / "shared-own-pinned")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + '\n[[steps]]\nname = "phase-two"\n')
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="pinned"
    )
    trial.harbor_payload = _STEP_PAYLOAD
    await _task_version(
        session, bundle_storage, tmp_path, label="fixed", steps=_SEPARATE_STEP
    )
    await session.flush()
    services = api_app.state.services

    with pytest.raises(JobSubmissionRefused, match="differ from the recorded trial"):
        await retry_grading_job(
            session,
            trial.trial_id,
            meter=services.meter,
            principal=CONTRIBUTOR,
            storage=services.storage,
            task_id=trial.task_id,
            may_spend_owner_keys=False,
        )


async def test_a_private_sibling_version_is_neither_listed_nor_graded_against(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Review: visibility bounds the latest; another author's private version of the
    same task is not listed, and a regrade that names it grades the newest visible."""
    from ge_api.db.tables.tasks import TaskVisibility

    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="private-sibling"
    )
    hidden = await _task_version(
        session, bundle_storage, tmp_path, label="hidden", steps=""
    )
    hidden.contributor_id = "dev-admin"
    hidden.visibility = TaskVisibility.PRIVATE
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(hidden.task_id)},
        headers=as_user("dev-contributor"),
    )

    listed = {v["task_id"] for v in detail.json()["grading_task_versions"]}
    assert str(hidden.task_id) not in listed
    assert str(task.task_id) in listed
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert retry.task_id == task.task_id


async def test_a_version_only_viewable_never_grades_the_regrade(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """A View grant reads a version but cannot run it, so a regrade stays on the newest
    version its owner may run, and that author's verifier never gets the owner's key."""
    from ge_api.db.tables import CustomBenchmark
    from ge_api.db.tables.custom_benchmarks import (
        CustomBenchmarkShare,
        CustomBenchmarkTask,
    )
    from ge_api.db.tables.tasks import TaskVisibility

    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="view-only"
    )
    viewed = await _task_version(
        session, bundle_storage, tmp_path, label="viewed", steps=""
    )
    viewed.contributor_id = "dev-admin"
    viewed.visibility = TaskVisibility.PRIVATE
    benchmark = CustomBenchmark(
        owner_id="dev-admin",
        name="Shared successor",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    session.add_all(
        [
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=viewed.task_id,
                task_digest=viewed.digest,
            ),
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id="dev-contributor",
                granted_by="dev-admin",
                can_edit=False,
            ),
        ]
    )
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert [
        (row["task_id"], row["default"])
        for row in detail.json()["grading_task_versions"]
    ] == [(str(viewed.task_id), False), (str(task.task_id), True)]
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert retry.task_id == task.task_id


async def test_a_counted_regrade_never_grades_against_another_task(
    client, api_app, session, users, task, bundle_storage, tmp_path
) -> None:
    """Naming another task changes nothing: its own task's latest version grades it."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="other-task"
    )
    other = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "other", name="acme/gadget"),
        )
    ).task

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"task_id": str(other.task_id)},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert retry.task_id == task.task_id


async def test_trial_detail_survives_an_unreachable_task_store(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Review (PR 846): the regrade read now raises the store outage for submits; the
    trial page still renders with eligibility marked temporarily unavailable."""
    import requests
    from google.auth.exceptions import TransportError

    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="store-unreachable"
    )

    async def unreachable(*_args):
        """The store's token refresh lost its route."""
        raise TransportError(requests.exceptions.ConnectionError("No route to host"))

    monkeypatch.setattr("ge_api.services.regrade.read_bundle_files", unreachable)
    # Production's store is GCS; the test store answers as it would.
    monkeypatch.setattr(
        api_app.state.services.storage,
        "is_transient",
        lambda error: isinstance(error, TransportError),
    )

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.status_code == 200, detail.text
    assert (
        detail.json()["grading_retry_reason"]
        == "grading retry eligibility is temporarily unavailable"
    )


async def test_trial_detail_survives_unavailable_regrade_eligibility(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="eligibility-unavailable"
    )

    class UnavailableStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise OSError("object store unavailable")

    services = api_app.state.services
    unavailable_settings = services.settings.model_copy(
        update={"data_dir": tmp_path / "unavailable-store"}
    )
    api_app.state.services = replace(
        services,
        settings=unavailable_settings,
        storage=UnavailableStorage(),
    )
    warning = Mock()
    monkeypatch.setattr("ge_api.services.trial_projection.logger.warning", warning)

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["trial_id"] == str(trial.trial_id)
    assert detail.json()["harbor_payload"] == {"agent_result": {"completed": True}}
    assert detail.json()["grading_retryable"] is False
    assert (
        detail.json()["grading_retry_reason"]
        == "grading retry eligibility is temporarily unavailable"
    )
    warning.assert_called_once_with(
        "grading retry eligibility unavailable for trial %s",
        trial.trial_id,
        exc_info=True,
    )

    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as strict_client:
        retry = await strict_client.post(
            f"/trials/{trial.trial_id}/retry-grading",
            headers=as_user("dev-contributor"),
        )

    assert retry.status_code == 500
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


@pytest.mark.parametrize("unsupported_kind", [GATE_KIND, TRIAL_ANALYZE_KIND])
async def test_grading_retry_excludes_non_harbor_source_kinds_consistently(
    client, api_app, session, users, task, tmp_path, unsupported_kind
) -> None:
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix=unsupported_kind
    )
    source.kind = unsupported_kind
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    expected = "grader-only retry requires an ordinary Harbor run"
    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == expected
    assert response.status_code == 409
    assert response.json()["detail"] == expected
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_grader_transport_failure_regrades_retained_agent_evidence_once(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=1.0)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source_dir = tmp_path / "source-job"
    trial_id = uuid4()
    trial_name = "widget__grader-failed"
    trial_dir = local_trial_dir(source_dir, source, trial_name)
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    await ship_local_run(session, source, api_app.state.services.storage)
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=source.job_id,
            trial_name=trial_name,
            task_id=task.task_id,
            task_name=task.name,
            task_digest=task.digest,
            agent_name="nop",
            credential_source=CredentialSource.UNKNOWN,
            exception_type="VerifierTimeoutError",
            harbor_payload={"agent_result": {"completed": True}},
            submitted_by="dev-contributor",
        )
    )
    await session.flush()

    responses = [
        await client.post(
            f"/trials/{trial_id}/retry-grading",
            headers=as_user("dev-contributor"),
        )
        for _ in range(2)
    ]

    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json()["job_id"] == responses[1].json()["job_id"]
    retry = await session.get(JobSubmission, responses[0].json()["job_id"])
    assert retry is not None
    assert retry.retry_of_trial_id == trial_id
    assert retry.source_evidence_digest == tree_digest(trial_dir)
    assert retry.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": None}
    ]
    assert retry.harbor_job_config["n_attempts"] == 1
    assert retry.estimated_usd == 0.0
    assert retry.litellm_key is None
    assert retry.credentials == []
    trial_read = await client.get(
        f"/trials/{trial_id}", headers=as_user("dev-contributor")
    )
    assert trial_read.json()["grading_retry_job_id"] == str(retry.job_id)
    assert trial_read.json()["grading_retry_job_status"] == "pending"

    await prepare_grading_retry(
        session,
        retry,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=api_app.state.services.storage,
    )
    from harbor.models.job.config import JobConfig

    validated = JobConfig.model_validate(retry.harbor_job_config)
    assert validated.is_regrade
    assert validated.source_jobs[0].path is not None

    (trial_dir / "agent" / "trajectory.json").write_text("changed")
    await _reship(api_app, session, await session.get(Trial, trial_id))
    with pytest.raises(JobSubmissionRefused, match="source evidence changed"):
        await prepare_grading_retry(
            session,
            retry,
            bundle_root=api_app.state.services.settings.bundle_root,
            storage=api_app.state.services.storage,
        )
    assert retry.status is RunStatus.PENDING
    assert retry.harbor_job_config["source_jobs"][0]["path"] is not None


async def test_grading_retry_enforces_the_retained_source_estimate(
    client, api_app, session, users, task, tmp_path
) -> None:
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="spend-ceiling"
    )
    source.estimated_usd = 500.0
    _with_meter(api_app, tmp_path, max_job_usd=1.0)
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 402
    assert "exceeds the per-job ceiling" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_grading_retry_refuses_incomplete_outputs_without_mutating_history(
    client, api_app, session, users, task, tmp_path
) -> None:
    source, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="incomplete"
    )
    original_payload = dict(trial.harbor_payload)
    original_status = source.status
    (trial_dir / "result.json").unlink()
    await _reship(api_app, session, trial)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "retained agent outputs are incomplete"
    assert trial.harbor_payload == original_payload
    assert source.status is original_status
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_grading_retry_refuses_a_trial_path_outside_the_source(
    client, api_app, session, users, task, tmp_path
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="path"
    )
    trial.trial_name = "../outside"
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "retained trial path leaves its source job"


async def test_grading_retry_uses_worker_recorded_digest_when_api_path_is_absent(
    client, api_app, session, users, task, tmp_path
) -> None:
    source, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="separate-api"
    )
    trial.artifacts_digest = tree_digest(trial_dir)
    source.output_dir = str(tmp_path / "worker-only" / "source")
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.source_evidence_digest == trial.artifacts_digest

    restored_trial_dir = Path(source.output_dir) / trial.trial_name
    restored_trial_dir.parent.mkdir(parents=True)
    shutil.copytree(trial_dir, restored_trial_dir)
    await prepare_grading_retry(
        session,
        replacement,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=api_app.state.services.storage,
    )
    assert replacement.harbor_job_config["source_jobs"][0]["path"] is not None


async def test_failed_grading_replacement_can_be_retried_without_losing_history(
    client, api_app, session, users, task, tmp_path
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="replacement-failed"
    )
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert first.status_code == 202, first.text
    failed = await session.get(JobSubmission, first.json()["job_id"])
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.failure_stage = "grader"
    failed.failure_reason = "grader_transport"
    failed.failure_retryable = True
    failed.finished_at = datetime.now(UTC)
    await session.flush()

    retryable_detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert retryable_detail.json()["grading_retry_job_id"] == first.json()["job_id"]
    assert retryable_detail.json()["grading_retry_job_status"] == "failed"
    assert retryable_detail.json()["grading_retryable"] is True
    assert retryable_detail.json()["grading_retry_reason"] is None

    second = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert second.status_code == 202, second.text
    assert second.json()["job_id"] != first.json()["job_id"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 2
    )
    await session.refresh(failed)
    assert failed.status is RunStatus.FAILED
    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert detail.json()["grading_retry_job_id"] == second.json()["job_id"]
    assert detail.json()["grading_retry_job_status"] == "pending"


async def test_a_succeeded_regrade_names_the_trial_it_graded(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Pages showing the source trial find the regrade's grading through this id;
    a replacement that has not succeeded names none."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="replacement-succeeded"
    )
    retry = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert retry.status_code == 202, retry.text
    pending = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert pending.json()["grading_retry_trial_id"] is None

    replacement = await session.get(JobSubmission, retry.json()["job_id"])
    assert replacement is not None
    session.add(Job(job_id=replacement.job_id, harbor_payload={}, n_total_trials=1))
    regraded = Trial(
        trial_id=uuid4(),
        job_id=replacement.job_id,
        trial_name=trial.trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
        finished_at=datetime.now(UTC),
    )
    session.add(regraded)
    await session.flush()
    # A succeeded regrade records its grade, as ingest does.
    session.add(TrialReward(trial_id=regraded.trial_id, dimension="reward", value=0.5))
    replacement.status = RunStatus.SUCCEEDED
    replacement.finished_at = datetime.now(UTC)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.json()["grading_retry_job_status"] == "succeeded"
    assert detail.json()["grading_retry_trial_id"] == str(regraded.trial_id)
    # Only the original attempt names its regrade; a regrade's own page shows itself.
    own = await client.get(
        f"/trials/{regraded.trial_id}", headers=as_user("dev-contributor")
    )
    assert own.json()["grading_retry_trial_id"] is None

    # A later regrade still running or failed does not hide the succeeded one.
    newer = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert newer.status_code == 202, newer.text
    while_newer_runs = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert while_newer_runs.json()["grading_retry_job_id"] == newer.json()["job_id"]
    assert while_newer_runs.json()["grading_retry_trial_id"] == str(regraded.trial_id)

    # Batch ingestion gives sibling regrades the agent phase's window, so the
    # newer one wins on its job, not on a tied trial finished_at.
    newer_job = await session.get(JobSubmission, newer.json()["job_id"])
    assert newer_job is not None
    session.add(Job(job_id=newer_job.job_id, harbor_payload={}, n_total_trials=1))
    newest = Trial(
        trial_id=uuid4(),
        job_id=newer_job.job_id,
        trial_name=trial.trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
        finished_at=regraded.finished_at,
    )
    session.add(newest)
    await session.flush()
    session.add(TrialReward(trial_id=newest.trial_id, dimension="reward", value=0.7))
    newer_job.status = RunStatus.SUCCEEDED
    newer_job.finished_at = replacement.finished_at
    # Separate requests in production; one test transaction gives both one now().
    newer_job.submitted_at = replacement.submitted_at + timedelta(seconds=1)
    await session.flush()
    both = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert both.json()["grading_retry_trial_id"] == str(newest.trial_id)

    # A purged regrade's grades are gone, so the older retained one is shown.
    newer_job.purged_at = datetime.now(UTC)
    await session.flush()
    after_purge = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert after_purge.json()["grading_retry_trial_id"] == str(regraded.trial_id)

    # A regrade whose job succeeded but whose grader gave up replaces nothing: the
    # page keeps the last complete grade, as the counts do (PR 1135).
    errored = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert errored.status_code == 202, errored.text
    errored_job = await session.get(JobSubmission, errored.json()["job_id"])
    assert errored_job is not None
    session.add(Job(job_id=errored_job.job_id, harbor_payload={}, n_total_trials=1))
    gave_up = Trial(
        trial_id=uuid4(),
        job_id=errored_job.job_id,
        trial_name=trial.trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
        finished_at=datetime.now(UTC),
    )
    session.add(gave_up)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=gave_up.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="judge timed out",
            kind="aggregate",
            attempts=3,
        )
    )
    errored_job.status = RunStatus.SUCCEEDED
    errored_job.submitted_at = newer_job.submitted_at + timedelta(seconds=1)
    await session.flush()
    after_error = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert after_error.json()["grading_retry_trial_id"] == str(regraded.trial_id)


async def test_a_nonretryable_grading_replacement_no_longer_blocks_a_new_regrade(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Principal, 2026-09-15: anything is regradable. A replacement that failed
    for good under one judge is history, not a lock; only an active one blocks."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="replacement-nonretryable"
    )
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert first.status_code == 202, first.text
    failed = await session.get(JobSubmission, first.json()["job_id"])
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.failure_stage = "grader"
    failed.failure_reason = "invalid_task_configuration"
    failed.failure_retryable = False
    failed.finished_at = datetime.now(UTC)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.json()["grading_retry_job_id"] == first.json()["job_id"]
    assert detail.json()["grading_retry_job_status"] == "failed"
    assert detail.json()["grading_retryable"] is True
    assert detail.json()["grading_retry_reason"] is None
    assert response.status_code == 202, response.text
    assert response.json()["job_id"] != first.json()["job_id"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 2
    )


async def test_an_active_grading_replacement_is_returned_not_duplicated(
    client, api_app, session, users, task, tmp_path
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="replacement-active"
    )
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert first.status_code == 202, first.text
    running = await session.get(JobSubmission, first.json()["job_id"])
    assert running is not None
    running.status = RunStatus.RUNNING
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    again = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == "grading replacement is active"
    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == first.json()["job_id"]


async def test_a_trial_the_judge_refused_for_good_is_still_regradable(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Job fc49424d: `ModelNotFoundError`-class failures are not retryable as
    submitted, but the user may regrade with another judge. The failure itself
    stays visible on the trial so the choice is informed."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-refused"
    )
    trial.exception_type = "ModelNotFoundError"
    trial.harbor_payload = {
        **trial.harbor_payload,
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "phase": "verifier",
            "code": "judge_model_unsupported",
            "message": "The 'gpt-5.4-mini' model is not supported",
            "retryable": False,
        },
    }
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is True
    assert detail.json()["grading_retry_reason"] is None
    assert detail.json()["attempt_failure"]["code"] == "judge_model_unsupported"
    assert detail.json()["attempt_failure"]["retryable"] is False
    assert response.status_code == 202, response.text


async def test_grading_retry_applies_requested_judge_selectors(
    client, api_app, session, users, task, tmp_path
) -> None:
    """The regrade may change the judge: reviewed selectors replace the
    source's rows through the same `build_job_env` gate a submission uses."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-selectors"
    )
    from ge_api.db.tables import JobEnv

    source.env = [JobEnv(name="REWARDKIT_JUDGE", value="codex")]
    await session.flush()
    credential = await _openai_key(client)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.4"},
            "judge_credential_id": credential,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    # A regrade that picks a judge naming no level runs it at medium (2026-11-10).
    assert {row.name: row.value for row in replacement.env} == {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.4",
        "CODEX_MODEL_EFFORT": "medium",
    }
    assert {row.name: row.value for row in source.env} == {"REWARDKIT_JUDGE": "codex"}
    assert replacement.credential_for(CredentialRole.JUDGE) == UUID(credential)

    refused = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_MODEL": "gpt-5.4"}, "judge_credential_id": None},
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 202, refused.text  # active replacement returned
    assert refused.json()["job_id"] == response.json()["job_id"]


async def test_picking_a_backend_default_clears_the_source_model_and_effort(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 395 r2: the picker sends `REWARDKIT_JUDGE=codex` alone for the
    CLI default model; merging over the source would keep the refused model."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-default"
    )
    source.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="codex"),
        JobEnv(name="REWARDKIT_MODEL", value="gpt-5.4-mini"),
    ]
    await session.flush()
    credential = await _openai_key(client, "judge_default_key")

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "codex"}, "judge_credential_id": credential},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert {row.name: row.value for row in replacement.env} == {
        "REWARDKIT_JUDGE": "codex"
    }


async def test_grading_retry_refuses_an_unreviewed_judge_selector(
    client, api_app, session, users, task, tmp_path
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-selector-bad"
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "not-a-judge"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "REWARDKIT_JUDGE" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_grading_retry_refuses_a_judge_credential_from_another_provider(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A codex judge with an OpenRouter key fails inside rewardkit as
    `Missing credentials`; the registry row says so before spend."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-provider"
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "router",
            "secret": "sk-or-v1-router-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": {"REWARDKIT_JUDGE": "codex"},
            "judge_credential_id": created.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "judge credential provider openrouter cannot serve REWARDKIT_JUDGE=codex "
        "(openai required)"
    )


async def test_a_named_judge_regrades_beside_many_stored_credentials(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Round completion names the judge; selection then hunted an agent
    credential among the rest, found no default and returned a 500."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="judge-many-credentials"
    )
    judge = await _openai_key(client, "judge")
    for body in (
        {
            "provider": "openai",
            "kind": "api_key",
            "label": "second_openai",
            "secret": "sk-proj-" + "T2nW8vB" * 7,
        },
        {
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "claude",
            "secret": "sk-ant-oat01-" + "A9x_Kd3" * 8,
        },
        {
            "provider": "openrouter",
            "kind": "api_key",
            "label": "router",
            "secret": "sk-or-v1-router-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8Ex2m",
        },
    ):
        stored = await client.post(
            "/settings/credentials", json=body, headers=as_user("dev-contributor")
        )
        assert stored.status_code == 201, stored.text
    designated = await client.put(
        f"/settings/credentials/{judge}/default", headers=as_user("dev-contributor")
    )
    assert designated.status_code == 200, designated.text

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "codex"}, "judge_credential_id": judge},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    await session.refresh(replacement, ["credentials"])
    assert [(row.role, str(row.credential_id)) for row in replacement.credentials] == [
        (CredentialRole.JUDGE, judge)
    ]


async def _openai_key(client, label: str = "openai_key") -> str:
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": label,
            "secret": "sk-proj-" + "R7mQ4xZ" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


async def _google_key(client, label: str = "google_key") -> str:
    """Store a Google API key for the contributor; returns its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": label,
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


_GOOGLE_NAMED_SELECTOR_REFUSAL = (
    "google credentials can judge only when the job names no judge selector"
)


@pytest.mark.parametrize(
    ("source_selector", "status"),
    [(None, 202), ("claude-code", 409)],
    ids=["no_selector", "inherited_selector"],
)
async def test_a_regrade_takes_a_google_judge_key_only_when_it_inherits_no_selector(
    client, api_app, session, users, task, tmp_path, source_selector, status
) -> None:
    """The regrade's effective env decides: a Google key judges the task's own judge,
    and is refused beside a selector the regrade inherits from its source."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="google-judge"
    )
    if source_selector is not None:
        source.env = [JobEnv(name="REWARDKIT_JUDGE", value=source_selector)]
    judge = await _google_key(client, "gemini")

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"judge_credential_id": judge},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == status, response.text
    if status == 409:
        assert _GOOGLE_NAMED_SELECTOR_REFUSAL in response.json()["detail"]
    else:
        replacement = await session.get(JobSubmission, response.json()["job_id"])
        assert replacement is not None
        await session.refresh(replacement, ["credentials"])
        assert [
            (row.role, str(row.credential_id)) for row in replacement.credentials
        ] == [(CredentialRole.JUDGE, judge)]


@pytest.mark.parametrize(
    ("source_selector", "status"),
    [(None, 202), ("claude-code", 409)],
    ids=["no_selector", "stored_selector"],
)
async def test_an_agent_retry_keeps_a_google_judge_key_only_with_no_stored_selector(
    client, api_app, session, users, task, tmp_path, source_selector, status
) -> None:
    """An agent retry replays the stored env, so a stored Google judge key stays only
    when that env names no judge selector."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    judge = await _google_key(client, "gemini")
    source.credentials[:] = [
        JobCredential(role=CredentialRole.JUDGE, credential_id=UUID(judge))
    ]
    if source_selector is not None:
        source.env = [JobEnv(name="REWARDKIT_JUDGE", value=source_selector)]
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == status, response.text
    if status == 409:
        assert _GOOGLE_NAMED_SELECTOR_REFUSAL in response.json()["detail"]
    else:
        replacement = await session.get(JobSubmission, response.json()["job_id"])
        assert replacement is not None
        await session.refresh(replacement, ["credentials"])
        assert [
            (row.role, str(row.credential_id)) for row in replacement.credentials
        ] == [(CredentialRole.JUDGE, judge)]


async def _compute_token(client, monkeypatch, secret_suffix: str) -> str:
    """Store a Hugging Face token without calling Hugging Face; returns its id."""

    async def accept(provider, kind, secret, store):
        """Stand in for the provider's identity check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "huggingface",
            "kind": "api_key",
            "secret": "hf_" + "Tq4Zx9Lm" * 5 + secret_suffix,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


async def test_an_exact_target_run_refuses_a_compute_credential_as_its_judge(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """A token that starts machines cannot be the judge on the exact-target path."""
    _with_meter(api_app, tmp_path, max_job_usd=10)
    api_app.state.services = replace(
        api_app.state.services, model_gateway=_PreparedOpenRouterGateway()
    )
    await _store_openrouter_list(session)
    route_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-compute-judge-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert route_key.status_code == 201, route_key.text
    compute = await _compute_token(client, monkeypatch, "ExactTarget")

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "credential_id": route_key.json()["credential_id"],
            "judge_credential_id": compute,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "compute credential" in response.json()["detail"]


@pytest.mark.parametrize(
    ("selector", "status"),
    [(None, 202), ("claude-code", 409)],
    ids=["no_selector", "named_selector"],
)
async def test_an_exact_target_run_takes_a_google_judge_key_only_with_no_selector(
    client, api_app, session, task, tmp_path, selector, status
) -> None:
    """A Google key judges an exact-target run only when no judge selector is named;
    this branch admits its judge on its own."""
    _with_meter(api_app, tmp_path, max_job_usd=10)
    api_app.state.services = replace(
        api_app.state.services, model_gateway=_PreparedOpenRouterGateway()
    )
    await _store_openrouter_list(session)
    route_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-google-judge-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert route_key.status_code == 201, route_key.text
    judge = await _google_key(client, "gemini")
    body = {
        "task_id": str(task.task_id),
        "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
        "credential_id": route_key.json()["credential_id"],
        "judge_credential_id": judge,
    }
    if selector is not None:
        body["env"] = {"REWARDKIT_JUDGE": selector}

    response = await client.post("/jobs", json=body, headers=as_user("dev-contributor"))

    assert response.status_code == status, response.text
    if status == 409:
        assert _GOOGLE_NAMED_SELECTOR_REFUSAL in response.json()["detail"]
    else:
        job = await session.get(JobSubmission, response.json()["job_id"])
        assert job is not None
        await session.refresh(job, ["credentials"])
        assert {row.role: str(row.credential_id) for row in job.credentials} == {
            CredentialRole.AGENT: route_key.json()["credential_id"],
            CredentialRole.JUDGE: judge,
        }


async def test_a_gateway_run_refuses_a_compute_credential_as_its_judge(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """The same refusal on the gateway path, which selects no agent credential."""
    _with_meter(api_app, tmp_path, max_job_usd=100.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    compute = await _compute_token(client, monkeypatch, "Gateway")

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "judge_credential_id": compute,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "compute credential" in response.json()["detail"]


async def test_a_cli_judge_without_any_credential_is_refused_before_enqueue(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 394 r1: a credentialless source plus REWARDKIT_JUDGE=codex with
    no judge_credential_id would enqueue a grader that cannot authenticate."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="cli-judge-nocred"
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "codex"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "REWARDKIT_JUDGE=codex needs a judge credential (openai)"
    )


async def test_a_provider_route_judge_is_paired_with_its_provider_credential(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 394 r1: `openrouter/<model>` resolves to the openrouter row by
    its route prefix, so an OpenAI key is refused and no key at all is refused."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="route-judge"
    )
    openai_key = await _openai_key(client, "route_openai")

    mismatched = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": {"REWARDKIT_JUDGE": "openrouter/x-ai/grok-4"},
            "judge_credential_id": openai_key,
        },
        headers=as_user("dev-contributor"),
    )
    missing = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "openrouter/x-ai/grok-4"}},
        headers=as_user("dev-contributor"),
    )

    assert mismatched.status_code == 409, mismatched.text
    assert mismatched.json()["detail"] == (
        "judge credential provider openai cannot serve "
        "REWARDKIT_JUDGE=openrouter/x-ai/grok-4 (openrouter required)"
    )
    assert missing.status_code == 409, missing.text
    assert missing.json()["detail"] == (
        "REWARDKIT_JUDGE=openrouter/x-ai/grok-4 needs a judge credential (openrouter)"
    )


async def test_a_regrade_switches_to_a_cheaperinference_judge_on_its_own_route(
    client, api_app, session, users, task, tmp_path
) -> None:
    """445 reverses 425's refusal: the source had no gateway route, so the
    replacement gets one built for the judge alone (own key, judge-only allowlist)."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="ci-judge-switch"
    )
    assert source.gateway_route is None
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert (route.model, route.judge_model) == (
        "cheaperinference/glm-5.3-flash",
        "cheaperinference/glm-5.3-flash",
    )
    assert route.funding_route == "platform" and route.token_id is None
    assert route.key_alias == f"ge-job-{response.json()['job_id']}"
    replacement = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert replacement is not None
    await session.refresh(replacement, ["credentials"])
    assert replacement.credentials == []  # a gateway judge carries no credential


async def test_regrading_an_openrouter_key_run_moves_its_judge_to_the_gateway(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex on PR 1703: a regrade inheriting an `openrouter/...` judge and its key
    grades on the own-key route, so the grader is never handed the key."""
    from ge_api.db.tables import JobEnv
    from ge_core.config import get_settings

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="legacy-router-judge"
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "router_judge",
            "secret": "sk-or-v1-router-shaped-A9x_Kd3Qw8Ex2mQw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    router = UUID(created.json()["credential_id"])
    await session.refresh(source, ["credentials", "env"])
    source.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="openrouter/anthropic/claude-opus-4.7")
    ]
    source.credentials[:] = [
        JobCredential(role=CredentialRole.JUDGE, credential_id=router)
    ]
    await session.flush()
    routing_on = get_settings().model_copy(
        update={"cheaperinference_byok_enabled": True}
    )
    monkeypatch.setattr("ge_api.services.jobs.get_settings", lambda: routing_on)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert replacement is not None
    await session.refresh(replacement, ["env", "credentials"])
    assert {row.name: row.value for row in replacement.env}["REWARDKIT_JUDGE"] == (
        "openai/byok/openrouter/anthropic/claude-opus-4.7"
    )
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.JUDGE, router)
    ]


async def test_a_regrade_to_a_gateway_judge_is_refused_without_a_gateway(
    client, api_app, session, users, task, tmp_path
) -> None:
    """445: no path accepts a switch it cannot serve."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="ci-judge-no-gateway"
    )
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=None
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "a cheaperinference judge requires the platform gateway route"
    )


async def test_a_regrade_to_an_own_key_judge_needs_own_key_routing_on(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A gateway alone is not enough: the launch also needs own-key routing on."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="ci-own-key-off"
    )
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "needs the gateway" in response.json()["detail"]


async def test_a_regrade_to_a_gateway_judge_refuses_a_judge_credential(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Review I3 (445): the credential would replace the gateway verifier channel
    and spend outside the gateway's accounting; refused before anything is queued."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="ci-judge-with-key"
    )
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    openai_key = await _openai_key(client, "ci_judge_with_key")

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
            "judge_credential_id": openai_key,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "a cheaperinference judge grades through the platform gateway; "
        "it cannot be combined with a judge credential"
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_a_regrade_judge_route_refuses_a_byok_funded_source(session) -> None:
    """Review I3 (445): one key carries one funding source; a platform-funded
    judge route is never minted beside a user-funded run (425 Codex rule)."""
    from ge_api.services.jobs import JobSubmissionRefused, _regrade_judge_route

    byok_source = JobGatewayRoute(
        credential_id=uuid4(),
        funding_route="byo_api_key",
        provider=CredentialProvider.DEEPSEEK,
    )

    with pytest.raises(
        JobSubmissionRefused, match="DeepSeek BYOK retries require a fresh"
    ):
        await _regrade_judge_route(
            session,
            byok_source,
            _RecordingGatewayRouteLifecycle(),
            uuid4(),
            user_id="dev-contributor",
            judge_selector="openai/cheaperinference/glm-5.3-flash",
            may_spend_owner_keys=True,
        )


async def test_a_regrade_to_an_unserved_self_hosted_judge_is_refused(
    client, api_app, session, users, task, tmp_path
) -> None:
    """445: the rebuilt route validates the judge the way a fresh submit does."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="self-hosted-judge"
    )
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "openai/sh-0123abcd-judge-7b"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "self-hosted judge is not served by one of your connected endpoints"
    )


async def test_the_latest_finished_grading_replacement_is_the_one_reported(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 394 r1: once every finished replacement allows another, an
    older success must not outrank a newer failure in the trial's projection."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="latest-replacement"
    )
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert first.status_code == 202, first.text
    succeeded = await session.get(JobSubmission, first.json()["job_id"])
    assert succeeded is not None
    succeeded.status = RunStatus.SUCCEEDED
    succeeded.finished_at = datetime.now(UTC) - timedelta(hours=1)
    await session.flush()
    second = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert second.status_code == 202, second.text
    failed = await session.get(JobSubmission, second.json()["job_id"])
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.failure_stage = "grader"
    failed.failure_reason = "grader_transport"
    failed.finished_at = datetime.now(UTC)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert detail.json()["grading_retry_job_id"] == second.json()["job_id"]
    assert detail.json()["grading_retry_job_status"] == "failed"
    assert detail.json()["grading_retryable"] is True


async def test_a_remote_regrade_leaves_its_copied_images_to_the_workers_probe(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A regrade holds for the worker's one probe at claim, as agent and run-group
    retries do, so a frozen image deleted since the source ran fails before launch."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="remote-dead-image"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = _remote_ref(source.job_id)
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 1,
    }
    gone = "us-east1-docker.pkg.dev/p/ge/ds-env@sha256:" + "e" * 64
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.append(
        JobSandboxImage(reference="ds-env:1", registry_reference=gone)
    )
    await session.flush()

    probes: list[set[str]] = []

    async def liveness(refs: set[str]) -> set[str]:
        """Records a probe; the retry must not make one."""
        probes.append(refs)
        return {gone}

    previous = getattr(api_app.state, "image_liveness", None)
    api_app.state.image_liveness = liveness
    try:
        response = await client.post(
            f"/trials/{trial.trial_id}/retry-grading",
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.state.image_liveness = previous

    assert response.status_code == 202, response.text
    assert probes == []
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.wait_reason == "sandbox_preflight"


async def test_a_dead_image_of_the_old_version_does_not_block_another_version(
    client, api_app, session, users, task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review: another version is admitted (and its images probed) afresh, so the
    source version's deleted image is not a reason to refuse it."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="old-image-gone"
    )
    gone = "us-east1-docker.pkg.dev/p/ge/old@sha256:" + "e" * 64
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.append(
        JobSandboxImage(reference="old:1", registry_reference=gone)
    )
    newer = await _task_version(session, bundle_storage, tmp_path, label="v2", steps="")
    await session.flush()

    async def resolve(selection, *, task, **_kwargs):
        """The new version's own admission, with nothing prebuilt."""
        return "docker", {}

    async def liveness(_refs: set[str]) -> set[str]:
        """Only the old version's image is gone."""
        return {gone}

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", resolve)
    previous = getattr(api_app.state, "image_liveness", None)
    api_app.state.image_liveness = liveness
    try:
        response = await client.post(
            f"/trials/{trial.trial_id}/retry-grading",
            json={"task_id": str(newer.task_id)},
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.state.image_liveness = previous

    assert response.status_code == 202, response.text


async def test_a_historical_awsbatch_source_is_refused_as_a_retired_lane(
    client, api_app, session, users, task, tmp_path
) -> None:
    """The AWS Batch lane is retired: a retained awsbatch row reads as not
    regradable and the retry is refused by name, never a 500."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="awsbatch"
    )
    source.environment = "awsbatch"
    source.output_dir = None
    source.retained_output_ref = _remote_ref(source.job_id)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    expected = "the awsbatch lane is retired: no worker runs it"
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == expected
    assert response.status_code == 409
    assert response.json()["detail"] == expected


def _as_the_ec2_lane_wrote_it(source: JobSubmission) -> None:
    """Shape *source* like prod's three ec2 rows (2026-10-03): no GCP estate, a sized
    instance, and an output folder path on the hosted VM's disk, absent here."""
    source.environment = "ec2"
    source.sandbox_project_id = None
    source.sandbox_region = None
    source.sandbox_machine_type = "m7i-flex.xlarge"
    source.sandbox_vcpus = 4
    source.sandbox_memory_mib = 10240
    source.sandbox_disk_gib = 100
    source.output_dir = f"/data/runs/ec2/{source.job_id}/jobs/{source.job_id}"
    source.retained_output_ref = None


async def test_a_historical_ec2_source_is_refused_as_a_retired_lane(
    client, api_app, session, users, task, tmp_path
) -> None:
    """The EC2 lane is retired: a retained ec2 row still reads, shows its lane, and
    its regrade is refused by name, never a 500."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="ec2"
    )
    _as_the_ec2_lane_wrote_it(source)
    await session.flush()
    headers = as_user("dev-contributor")

    listed = await client.get("/runs", headers=headers)
    job = await client.get(f"/jobs/{source.job_id}", headers=headers)
    logs = await client.get(f"/jobs/{source.job_id}/logs", headers=headers)
    detail = await client.get(f"/trials/{trial.trial_id}", headers=headers)
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=headers
    )

    expected = "the ec2 lane is retired: no worker runs it"
    assert listed.status_code == 200, listed.text
    assert job.status_code == 200, job.text
    assert job.json()["environment"] == "ec2"
    # Its output folder lived only on the hosted VM's disk; the page reads without it.
    assert logs.status_code == 200, logs.text
    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == expected
    assert response.status_code == 409
    assert response.json()["detail"] == expected


async def test_an_agent_retry_of_a_historical_ec2_job_is_refused_by_name(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A retry would launch on the retired lane, so it is refused naming `ec2`."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    _as_the_ec2_lane_wrote_it(source)
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "agent_environment_error"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"] == "the ec2 lane is retired: no worker runs it"


async def test_a_gke_source_regrades_like_docker_and_an_unknown_lane_is_refused(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 394 (late P1): a gke deployment records environment=\"gke\",
    which EXECUTION_LANES does not list; the trial page must not 500."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="gke"
    )
    source.environment = "gke"
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is True
    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.environment == "gke"
    assert replacement.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": None}
    ]

    replacement.status = RunStatus.SUCCEEDED
    replacement.finished_at = datetime.now(UTC)
    await session.flush()
    other, other_trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="modal"
    )
    other.environment = "modal"
    await session.flush()

    detail = await client.get(
        f"/trials/{other_trial.trial_id}", headers=as_user("dev-contributor")
    )
    refused = await client.post(
        f"/trials/{other_trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    expected = "the modal lane is retired: no worker runs it"
    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == expected
    assert refused.status_code == 409
    assert refused.json()["detail"] == expected


async def test_regrading_a_replacement_trial_links_to_the_lineage_root(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 397 r1: a regrade of a replacement trial must attach to the
    original attempt, or two successful regrades could both count."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="lineage"
    )
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert first.status_code == 202, first.text
    replacement = await session.get(JobSubmission, first.json()["job_id"])
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.finished_at = datetime.now(UTC)
    session.add(Job(job_id=replacement.job_id, harbor_payload={}, n_total_trials=1))
    regraded = Trial(
        trial_id=uuid4(),
        job_id=replacement.job_id,
        trial_name=trial.trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(regraded)
    await session.flush()

    second = await client.post(
        f"/trials/{regraded.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    detail = await client.get(
        f"/trials/{regraded.trial_id}", headers=as_user("dev-contributor")
    )

    assert second.status_code == 202, second.text
    # Codex PR 397 r4: the response reports the stored edge, not the URL.
    assert second.json()["retry_of_trial_id"] == str(trial.trial_id)
    lineage = await session.get(JobSubmission, second.json()["job_id"])
    assert lineage is not None
    assert lineage.retry_of_trial_id == trial.trial_id
    assert detail.json()["grading_retry_job_id"] == second.json()["job_id"]
    assert detail.json()["grading_retry_reason"] == "grading replacement is active"


async def test_a_regrade_refuses_retained_outputs_over_the_evidence_bound(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 397 security review: the API digests a worker-local tree;
    it must bound the bytes on stat before reading any of them."""
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="oversized"
    )
    (trial_dir / "agent" / "big.bin").write_bytes(b"x" * 64)
    await _reship(api_app, session, trial)
    monkeypatch.setattr("ge_api.services.jobs.REGRADE_EVIDENCE_MAX_BYTES", 32)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "retained agent outputs exceed the regrade evidence bound"
    )


async def test_a_regrade_refuses_retained_outputs_with_too_many_entries(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 397 r2: empty files pass the byte bound, so the entry count
    is bounded too, before the API sorts or lists the tree."""
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="many-entries"
    )
    for index in range(4):
        (trial_dir / "agent" / f"empty-{index}").write_bytes(b"")
    await _reship(api_app, session, trial)
    monkeypatch.setattr("ge_api.services.jobs.REGRADE_EVIDENCE_MAX_ENTRIES", 8)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "retained agent outputs exceed the regrade evidence bound"
    )


async def test_a_regrade_refuses_retained_outputs_with_an_oversized_manifest(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 397 r3: long names on empty files pass the byte and entry
    bounds; the manifest the API would encode is bounded as well."""
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="long-names"
    )
    (trial_dir / "agent" / ("n" * 200)).write_bytes(b"")
    await _reship(api_app, session, trial)
    monkeypatch.setattr(
        "ge_api.services.jobs.REGRADE_EVIDENCE_MAX_MANIFEST_BYTES", 1024
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "retained agent outputs exceed the regrade evidence bound"
    )


def _replacement_trial(task, job_id, trial_name):
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )


async def test_a_long_regrade_lineage_still_resolves_to_its_root(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 397 r5: the root walk must not truncate; a chain of forty
    finished replacements regrades the original attempt, not hop 32."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="long-lineage"
    )
    parent = trial
    shape = (source.kind, source.environment, source.harbor_job_config)
    for hop in range(40):
        job = JobSubmission(
            job_id=uuid4(),
            kind=shape[0],
            submitted_by="dev-contributor",
            task_id=task.task_id,
            retry_of_trial_id=parent.trial_id,
            status=RunStatus.SUCCEEDED,
            finished_at=datetime.now(UTC),
            environment=shape[1],
            harbor_job_config=shape[2],
            estimated_usd=0.0,
            max_attempts=1,
            credential_source=CredentialSource.UNKNOWN,
            credentials=[],
            env=[],
            sandbox_images=[],
            sandbox_gpus=[],
            gateway_route=None,
        )
        session.add(job)
        await session.flush()
        session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
        parent = _replacement_trial(task, job.job_id, f"{trial.trial_name}-{hop}")
        session.add(parent)
    await session.flush()

    response = await client.post(
        f"/trials/{parent.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    assert response.json()["retry_of_trial_id"] == str(trial.trial_id)


async def test_a_cyclic_regrade_lineage_is_refused(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 397 r5: two jobs that regrade each other's trials must be
    refused, on the retry and on the detail, rather than walked forever."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="cycle"
    )
    other = JobSubmission(
        job_id=uuid4(),
        kind=source.kind,
        submitted_by="dev-contributor",
        task_id=task.task_id,
        retry_of_trial_id=trial.trial_id,
        status=RunStatus.SUCCEEDED,
        finished_at=datetime.now(UTC),
        environment=source.environment,
        harbor_job_config=source.harbor_job_config,
        estimated_usd=0.0,
        max_attempts=1,
        credential_source=source.credential_source,
        credentials=[],
        env=[],
        sandbox_images=[],
        sandbox_gpus=[],
        gateway_route=None,
    )
    session.add(other)
    await session.flush()
    session.add(Job(job_id=other.job_id, harbor_payload={}, n_total_trials=1))
    looped = _replacement_trial(task, other.job_id, f"{trial.trial_name}-loop")
    session.add(looped)
    source.retry_of_trial_id = looped.trial_id
    await session.flush()

    response = await client.post(
        f"/trials/{looped.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    detail = await client.get(
        f"/trials/{looped.trial_id}", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "regrade lineage is cyclic; this trial cannot be regraded"
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == (
        "regrade lineage is cyclic; this trial cannot be regraded"
    )


async def test_an_unshipped_gke_trial_is_not_retryable_even_with_a_worker_digest(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A gke row whose tree never reached the bucket says so up front, not 409 on
    POST, and a digest the worker retained does not stand in for the tree."""
    source, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="legacy-gke"
    )
    source.environment = "gke"
    source.provider_phases.clear()
    await session.flush()

    for artifacts_digest in (None, tree_digest(trial_dir)):
        trial.artifacts_digest = artifacts_digest
        await session.flush()
        detail = await client.get(
            f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
        )
        response = await client.post(
            f"/trials/{trial.trial_id}/retry-grading",
            headers=as_user("dev-contributor"),
        )

        assert detail.json()["grading_retryable"] is False
        assert detail.json()["grading_retry_reason"] == GRADING_OUTPUTS_UNAVAILABLE
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == GRADING_OUTPUTS_UNAVAILABLE


async def test_prepare_grading_retry_applies_the_evidence_bounds(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 397 r7: the worker's pre-launch rehash walks the same tree
    under the same bounds as admission."""
    _, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="prepare-bounds"
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    (trial_dir / "agent" / "big.bin").write_bytes(b"x" * 64)
    await _reship(api_app, session, trial)
    monkeypatch.setattr("ge_api.services.jobs.REGRADE_EVIDENCE_MAX_BYTES", 32)

    with pytest.raises(JobSubmissionRefused, match="exceed the regrade evidence bound"):
        await prepare_grading_retry(
            session,
            retry,
            bundle_root=api_app.state.services.settings.bundle_root,
            storage=api_app.state.services.storage,
        )


async def _shipped_grading_source(
    client, api_app, session, task, tmp_path, *, suffix: str
):
    """457: a docker source with the real `LocalHarborRunner` folder shape
    (`local_run_folder`), so `ship_run_folder` uploads it as the worker does."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source.environment = "docker"
    job_dir = tmp_path / f"docker-run-{suffix}" / str(source.job_id)
    output_dir = job_dir / "jobs" / str(source.job_id)
    trial_name = f"widget__{suffix}"
    trial_dir = output_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    output_dir.mkdir(exist_ok=True)
    (output_dir / "result.json").write_text("{}")
    source.output_dir = str(output_dir)
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        trial_name=trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        exception_type="VerifierTimeoutError",
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(trial)
    await session.flush()
    return source, trial, job_dir


async def test_a_regrade_reads_a_shipped_docker_trial_once_the_folder_is_gone(
    client, api_app, session, users, task, tmp_path
) -> None:
    """457: a docker trial's folder is gone but its tree reached the bucket
    (`ship_run_folder`); the regrade launches by rebuilding the trial there."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="shipped"
    )
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    assert shipped.phase == LOCAL_SHIP_PHASE
    record_shipped(source, shipped)
    await session.flush()
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    shutil.rmtree(job_dir)

    await prepare_grading_retry(
        session,
        retry,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=storage,
    )

    path = retry.harbor_job_config["source_jobs"][0]["path"]
    assert path is not None
    link = Path(path) / trial.trial_name
    assert link.is_symlink()
    materialised = link.resolve()
    assert materialised != (job_dir / "jobs" / str(source.job_id) / trial.trial_name)
    assert (materialised / "config.json").is_file()
    assert (materialised / "agent" / "trajectory.json").is_file()


async def test_a_regrade_of_a_trial_whose_folder_was_gone_at_submit_reads_the_bucket(
    client, api_app, session, users, task, tmp_path
) -> None:
    """457, the production order: the folder goes before the regrade is submitted;
    submit accepts on the digest `_record_retained_evidence_digests` wrote."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="gone-first"
    )
    trial_dir = job_dir / "jobs" / str(source.job_id) / trial.trial_name
    trial.artifacts_digest = bounded_tree_digest(trial_dir)
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()
    shutil.rmtree(job_dir)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    await prepare_grading_retry(
        session,
        retry,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=storage,
    )

    link = Path(retry.harbor_job_config["source_jobs"][0]["path"]) / trial.trial_name
    assert (link.resolve() / "agent" / "trajectory.json").is_file()
    assert retry.source_evidence_digest == trial.artifacts_digest


async def test_a_shipped_trial_without_a_retained_digest_regrades_from_its_manifest(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Nemotron 9936ea3f: the folder is gone and no digest was retained, but the
    shipped tree's manifest names the trial's files, so submit digests those."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="no-digest"
    )
    trial_dir = job_dir / "jobs" / str(source.job_id) / trial.trial_name
    expected = bounded_tree_digest(trial_dir)
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()
    shutil.rmtree(job_dir)
    assert trial.artifacts_digest is None

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert detail.json()["grading_retryable"] is True, detail.text
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    assert retry.source_evidence_digest == expected
    await prepare_grading_retry(
        session,
        retry,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=storage,
    )
    link = Path(retry.harbor_job_config["source_jobs"][0]["path"]) / trial.trial_name
    assert (link.resolve() / "agent" / "trajectory.json").is_file()


async def test_a_shipped_trial_missing_a_recorded_unit_is_refused(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Review: a shipped tree without the trial's artifacts manifest cannot be
    replayed, so submit refuses it instead of queueing a regrade that fails."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="ship-partial"
    )
    trial_dir = job_dir / "jobs" / str(source.job_id) / trial.trial_name
    (trial_dir / "artifacts" / "manifest.json").unlink()
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()
    shutil.rmtree(job_dir)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert "incomplete" in response.json()["detail"]


async def test_a_half_built_tree_from_a_crashed_rebuild_is_rebuilt_not_trusted(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Pre-PR review P2: a worker killed mid-materialise leaves a partial tree;
    the next claim trusted it and the rehash failed as 'evidence changed'."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="half-built"
    )
    trial.artifacts_digest = bounded_tree_digest(
        job_dir / "jobs" / str(source.job_id) / trial.trial_name
    )
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()
    shutil.rmtree(job_dir)
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    bundle_root = api_app.state.services.settings.bundle_root
    partial = shipped_regrade_root(bundle_root, retry.job_id)
    stray = partial / "jobs" / str(source.job_id) / trial.trial_name / "config.json"
    stray.parent.mkdir(parents=True)
    stray.write_text("half written")

    await prepare_grading_retry(
        session, retry, bundle_root=bundle_root, storage=storage
    )

    link = Path(retry.harbor_job_config["source_jobs"][0]["path"]) / trial.trial_name
    assert (link.resolve() / "agent" / "trajectory.json").is_file()


async def test_a_regrade_reads_the_shipped_tree_while_a_folder_remains(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A docker regrade reads only the bucket: a folder still on disk is never
    linked, so the grader sees what was shipped, not what the disk holds now."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="still-local"
    )
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()
    trial_dir = job_dir / "jobs" / str(source.job_id) / trial.trial_name
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None

    await prepare_grading_retry(
        session,
        retry,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=storage,
    )

    link = Path(retry.harbor_job_config["source_jobs"][0]["path"]) / trial.trial_name
    assert link.is_symlink()
    assert link.resolve() != trial_dir.resolve()
    assert (link.resolve() / "agent" / "trajectory.json").is_file()


async def test_an_unshipped_docker_run_is_refused_though_its_folder_remains(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A run whose ship never landed is not regraded from disk, even with its
    folder intact and a digest the worker recorded; the bucket is the record."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="never-shipped"
    )
    trial_dir = job_dir / "jobs" / str(source.job_id) / trial.trial_name
    trial.artifacts_digest = bounded_tree_digest(trial_dir)
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == GRADING_OUTPUTS_UNAVAILABLE


async def test_a_shipped_tree_whose_digest_drifted_is_refused(
    client, api_app, session, users, task, tmp_path
) -> None:
    """457: the rehash after materialising from the bucket enforces the same
    drift check the on-disk path already runs."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="drifted"
    )
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    retry.source_evidence_digest = "sha256:" + "f" * 64
    await session.flush()
    shutil.rmtree(job_dir)

    with pytest.raises(JobSubmissionRefused, match="source evidence changed"):
        await prepare_grading_retry(
            session,
            retry,
            bundle_root=api_app.state.services.settings.bundle_root,
            storage=storage,
        )


async def test_regrading_a_replacement_keeps_its_own_judge(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Codex PR 397 r2: a replacement graded by another judge, regraded with
    no override, keeps that judge; only evidence and lineage come from the root."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="own-judge"
    )
    credential = await _openai_key(client, "own_judge_key")
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.4"},
            "judge_credential_id": credential,
        },
        headers=as_user("dev-contributor"),
    )
    assert first.status_code == 202, first.text
    replacement = await session.get(JobSubmission, first.json()["job_id"])
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.finished_at = datetime.now(UTC)
    session.add(Job(job_id=replacement.job_id, harbor_payload={}, n_total_trials=1))
    regraded = Trial(
        trial_id=uuid4(),
        job_id=replacement.job_id,
        trial_name=trial.trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(regraded)
    await session.flush()
    assert {row.name for row in source.env} == set()

    detail = await client.get(
        f"/trials/{regraded.trial_id}", headers=as_user("dev-contributor")
    )
    second = await client.post(
        f"/trials/{regraded.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert detail.json()["grading_source_judge"] == "codex"
    assert second.status_code == 202, second.text
    again = await session.get(JobSubmission, second.json()["job_id"])
    assert again is not None
    assert again.retry_of_trial_id == trial.trial_id
    # The inherited judge keeps the level the replacement stored with it.
    assert {row.name: row.value for row in again.env} == {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.4",
        "CODEX_MODEL_EFFORT": "medium",
    }
    assert again.credential_for(CredentialRole.JUDGE) == UUID(credential)
    assert again.source_evidence_digest == replacement.source_evidence_digest


async def test_trial_detail_reports_whether_the_judge_can_be_switched(
    client, api_app, session, users, task, tmp_path
) -> None:
    """445 reverses PR 395 r3: a regrade rebuilds the route for a switched
    judge, so a gateway-routed source judge can be switched like any other."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="switchable"
    )

    before = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    source.env = [JobEnv(name="REWARDKIT_JUDGE", value="openai/sh-0123abcd-judge-7b")]
    await session.flush()
    after = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )

    assert before.json()["grading_judge_switchable"] is True
    assert before.json()["grading_source_judge"] is None
    assert after.json()["grading_judge_switchable"] is True
    assert after.json()["grading_source_judge"] == "openai/sh-0123abcd-judge-7b"
    listed = await client.get(
        f"/trials?task_id={task.task_id}", headers=as_user("dev-contributor")
    )
    assert listed.status_code == 200, listed.text
    assert all("grading_judge_switchable" not in row for row in listed.json()["items"])


def _remote_ref(job_id: UUID) -> str:
    # Production shape (`gcp_batch_runner` terminal ingest, PR 244 review):
    # `cas:<TypedAgentPhase.output_digest>:<job_id>`, digest `sha256:<hex>`.
    return f"cas:sha256:{'a' * 64}:{job_id}"


async def test_a_remote_trial_regrades_from_its_retained_output(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A gcpbatch trial has no worker-local tree; its evidence is the retained
    CAS output the run-group regrade already uses. Same lane, no agent."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="remote"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = _remote_ref(source.job_id)
    source.sandbox_project_id = "ge-sandbox"
    source.sandbox_region = "us-central1"
    source.sandbox_machine_type = "e2-standard-4"
    source.sandbox_disk_gib = 120
    source.sandbox_gpus = JobSandboxGpu.rows(
        {"agent": {"count": 1, "types": ["T4", "L4"]}}
    )
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 1,
    }
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is True, detail.json()
    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.environment == "gcpbatch"
    assert replacement.retry_of_trial_id == trial.trial_id
    assert replacement.retained_output_ref == source.retained_output_ref
    assert replacement.source_evidence_digest == source.retained_output_ref
    assert replacement.sandbox_project_id == "ge-sandbox"
    assert replacement.sandbox_region == "us-central1"
    assert replacement.sandbox_machine_type == "e2-standard-4"
    assert replacement.sandbox_disk_gib == 120  # CodeRabbit PR 394 r2
    assert JobSandboxGpu.kwarg(replacement.sandbox_gpus) == {
        "agent": {"count": 1, "types": ["T4", "L4"]}
    }
    assert "agents" not in replacement.harbor_job_config
    assert "n_attempts" not in replacement.harbor_job_config
    assert replacement.harbor_job_config["source_jobs"] == [
        {
            "action": "regrade",
            "type": "cas",
            "path": source.retained_output_ref,
            "trial": trial.trial_name,
        }
    ]

    before = deepcopy(replacement.harbor_job_config)
    await prepare_grading_retry(
        session,
        replacement,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=api_app.state.services.storage,
    )
    assert replacement.harbor_job_config == before
    wrapper = api_app.state.services.settings.bundle_root.parent / "regrade-sources"
    assert not (wrapper / str(replacement.job_id)).exists()


async def test_a_remote_trial_of_a_multi_attempt_run_regrades_on_its_own(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A run group packs a task's attempts into one job; one of its trials regrades
    alone, its cas source naming the trial so the grader rebuilds only that one."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="remote-multi"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = _remote_ref(source.job_id)
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 2,
    }
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert detail.json()["grading_retryable"] is True, detail.json()
    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.retry_of_trial_id == trial.trial_id
    assert replacement.harbor_job_config["source_jobs"] == [
        {
            "action": "regrade",
            "type": "cas",
            "path": source.retained_output_ref,
            "trial": trial.trial_name,
        }
    ]


async def test_a_two_phase_trial_regrades_from_its_agent_trial_folder(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A two-phase gcpbatch trial is the grader's regrade trial, which Harbor names
    afresh; the cas source names the agent trial its `source_trial` graded."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="two-phase"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = _remote_ref(source.job_id)
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 2,
    }
    agent_folder = f"{trial.trial_name.split('__')[0]}__AgentPh1"
    # Harbor's regrade trial records `path=trial_dir.resolve()` of the agent trial.
    trial.harbor_payload = {
        **trial.harbor_payload,
        "config": {
            **(trial.harbor_payload.get("config") or {}),
            "source_trial": {
                "action": "regrade",
                "type": "local",
                "trial_id": str(uuid4()),
                "path": f"/work/source/jobs/{source.job_id}/{agent_folder}",
            },
        },
    }
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.harbor_job_config["source_jobs"] == [
        {
            "action": "regrade",
            "type": "cas",
            "path": source.retained_output_ref,
            "trial": agent_folder,
        }
    ]


def _admit_on(monkeypatch, admitted: list[str], kwargs: dict[str, object]) -> None:
    """The retry route's lane admission, recording each lane it was asked for."""

    async def admit(selection, **_kwargs):
        """Admit *selection* as `resolve_sandbox` would, with fixed kwargs."""
        admitted.append(selection.provider)
        return selection.provider, dict(kwargs)

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", admit)

    async def ready(*_args, **_kwargs) -> list[str]:
        """The named lane passes its live readiness check."""
        return []

    monkeypatch.setattr(
        "ge_api.routers.trials.remote_lane_reasons", ready, raising=False
    )


async def test_a_named_lane_that_fails_its_live_check_is_refused(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex review: a named lane passes the live readiness check a fresh run's
    lane does, so an unready GCP Batch is refused at submit, not left to fail."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="lane-not-ready"
    )
    _admit_on(monkeypatch, [], {"project_id": "p", "region": "r"})

    async def unready(provider, *_args, **_kwargs) -> list[str]:
        """GCP Batch fails its contract check."""
        return [f"{provider} runner contract check failed"]

    monkeypatch.setattr(
        "ge_api.routers.trials.remote_lane_reasons", unready, raising=False
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"environment": "gcpbatch"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "gcpbatch runner contract check failed"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_a_local_trial_regrades_on_gcpbatch_from_its_shipped_tree(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """A retry may pick its lane (principal, 2026-10-18): a docker trial regrades on
    gcpbatch from the tree its run shipped, named as that lane's CAS source."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="local-to-remote"
    )
    shipped = shipped_output_digest(source)
    assert shipped is not None
    admitted: list[str] = []
    _admit_on(monkeypatch, admitted, {"project_id": "p", "region": "r"})

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"environment": "gcpbatch"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    ref = f"cas:{shipped}:{source.job_id}"
    assert admitted == ["gcpbatch"]
    assert replacement.environment == "gcpbatch"
    assert replacement.sandbox_project_id == "p"
    assert replacement.sandbox_region == "r"
    assert replacement.source_evidence_digest == ref
    assert "agents" not in replacement.harbor_job_config
    assert replacement.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "cas", "path": ref, "trial": trial.trial_name}
    ]


async def test_a_shipped_trial_with_a_file_link_digests_as_the_worker_rehashes_it(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Review of rb-d: admission reads the shipped entries and the worker rehashes the
    rebuilt folder; a link must read the same to both, or the regrade is refused."""

    def link_a_file(trial_dir: Path) -> None:
        """Leave a relative file link in the trial's artifacts."""
        (trial_dir / "artifacts" / "bin").mkdir()
        (trial_dir / "artifacts" / "bin" / "tool").write_text("#!/bin/sh\n")
        (trial_dir / "artifacts" / "tool").symlink_to("bin/tool")

    _, trial, trial_dir = await _failed_grading_source(
        client,
        api_app,
        session,
        task,
        tmp_path,
        suffix="file-link",
        prepare=link_a_file,
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert replacement.source_evidence_digest == bounded_tree_digest(trial_dir)


async def test_a_local_trial_missing_from_its_shipped_tree_is_refused_on_gcpbatch(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Review (gitar): a docker trial the shipped tree does not hold is refused on
    gcpbatch as on docker, at submit rather than on the Batch VM."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="local-to-remote-missing"
    )
    trial.trial_name = f"{trial.trial_name}-never-shipped"
    await session.flush()
    _admit_on(monkeypatch, [], {"project_id": "p", "region": "r"})

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"environment": "gcpbatch"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "retained agent outputs" in response.json()["detail"]


async def test_a_remote_trial_regrades_on_docker_from_its_retained_tree(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """The other direction: a gcpbatch trial regrades on docker, its trial rebuilt
    from the retained CAS tree the run archived under its own job id."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="remote-to-local"
    )
    shipped = shipped_output_digest(source)
    assert shipped is not None
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = f"cas:{shipped}:{source.job_id}"
    source.provider_phases = []
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 1,
    }
    await session.flush()
    admitted: list[str] = []
    _admit_on(monkeypatch, admitted, {})

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"environment": "docker"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None
    assert admitted == ["docker"]
    assert replacement.environment == "docker"
    assert replacement.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": None}
    ]
    await prepare_grading_retry(
        session,
        replacement,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=api_app.state.services.storage,
    )
    wrapper = Path(replacement.harbor_job_config["source_jobs"][0]["path"])
    assert (wrapper / trial.trial_name / "result.json").is_file()


async def _remote_source_of_shipped_tree(
    client, api_app, session, task, tmp_path, suffix
):
    """A gcpbatch source whose retained output is a real tree in the bucket, so a
    docker regrade can rebuild its trial (the docker run's shipped tree, refiled)."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix=suffix
    )
    shipped = shipped_output_digest(source)
    assert shipped is not None
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = f"cas:{shipped}:{source.job_id}"
    source.provider_phases = []
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 1,
    }
    await session.flush()
    return source, trial


async def test_a_lane_switch_does_not_recheck_the_old_lanes_images(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Review: a regrade moved to another lane runs the images that lane admitted,
    so the old lane's deleted image is no reason to refuse it."""
    source, trial = await _remote_source_of_shipped_tree(
        client, api_app, session, task, tmp_path, "switch-old-image"
    )
    gone = "us-east1-docker.pkg.dev/p/ge/old@sha256:" + "e" * 64
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.append(
        JobSandboxImage(reference="old:1", registry_reference=gone)
    )
    await session.flush()
    _admit_on(monkeypatch, [], {})

    async def liveness(_refs: set[str]) -> set[str]:
        """Only the old lane's image is gone."""
        return {gone}

    previous = getattr(api_app.state, "image_liveness", None)
    api_app.state.image_liveness = liveness
    try:
        response = await client.post(
            f"/trials/{trial.trial_id}/retry-grading",
            json={"environment": "docker"},
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.state.image_liveness = previous

    assert response.status_code == 202, response.text


async def test_a_cross_lane_regrade_retried_stays_on_its_own_lane(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Review: retrying the trial a gcpbatch regrade of a docker run produced keeps
    that regrade's lane and placement, never the root run's lane."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="cross-lane-again"
    )
    _admit_on(monkeypatch, [], {"project_id": "p", "region": "r"})
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"environment": "gcpbatch"},
        headers=as_user("dev-contributor"),
    )
    assert first.status_code == 202, first.text
    regrade = await session.get(JobSubmission, first.json()["job_id"])
    assert regrade is not None
    regrade.status = RunStatus.FAILED
    session.add(Job(job_id=regrade.job_id, harbor_payload={}, n_total_trials=1))
    regraded = Trial(
        trial_id=uuid4(),
        job_id=regrade.job_id,
        trial_name=trial.trial_name,
        task_id=trial.task_id,
        task_name=trial.task_name,
        task_digest=trial.task_digest,
        agent_name=trial.agent_name,
        credential_source=CredentialSource.UNKNOWN,
        exception_type="VerifierTimeoutError",
        harbor_payload=trial.harbor_payload,
        submitted_by=trial.submitted_by,
    )
    session.add(regraded)
    await session.flush()

    again = await client.post(
        f"/trials/{regraded.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert again.status_code == 202, again.text
    replacement = await session.get(JobSubmission, again.json()["job_id"])
    assert replacement is not None
    assert replacement.environment == "gcpbatch"
    assert replacement.sandbox_project_id == "p"
    assert replacement.harbor_job_config["source_jobs"][0]["type"] == "cas"


async def test_a_lane_that_is_not_a_launch_lane_is_refused(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Review: a named lane must be one a fresh run could launch on; gke has no lane
    row, so it is refused with a reason rather than failing as a 500."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="unknown-lane"
    )

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"environment": "gke"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "gke" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 0
    )


async def test_a_remote_trial_without_retained_output_is_refused_with_the_reason(
    client, api_app, session, users, task, tmp_path
) -> None:
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="remote-unretained"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = None
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    expected = "retained agent outputs are unavailable"
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == expected
    assert response.status_code == 409
    assert response.json()["detail"] == expected


async def test_cancelled_grading_replacement_allows_another_attempt(
    client, api_app, session, users, task, tmp_path
) -> None:
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="replacement-cancelled"
    )
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert first.status_code == 202, first.text
    cancelled = await session.get(JobSubmission, first.json()["job_id"])
    assert cancelled is not None
    cancelled.status = RunStatus.CANCELLED
    cancelled.finished_at = datetime.now(UTC)
    await session.flush()

    detail = await client.get(
        f"/trials/{trial.trial_id}", headers=as_user("dev-contributor")
    )
    assert detail.json()["grading_retry_job_id"] == first.json()["job_id"]
    assert detail.json()["grading_retry_job_status"] == "cancelled"
    assert detail.json()["grading_retryable"] is True
    assert detail.json()["grading_retry_reason"] is None

    second = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )
    assert second.status_code == 202, second.text
    assert second.json()["job_id"] != first.json()["job_id"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial.trial_id)
        )
        == 2
    )


async def test_grading_retry_refuses_while_an_unrelated_task_run_is_active(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source_dir = tmp_path / "active-conflict-source"
    trial_id = uuid4()
    trial_name = "widget__active-conflict"
    trial_dir = local_trial_dir(source_dir, source, trial_name)
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    await ship_local_run(session, source, api_app.state.services.storage)
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=source.job_id,
            trial_name=trial_name,
            task_id=task.task_id,
            task_name=task.name,
            task_digest=task.digest,
            agent_name="nop",
            credential_source=CredentialSource.UNKNOWN,
            exception_type="VerifierTimeoutError",
            harbor_payload={"agent_result": {"completed": True}},
            submitted_by="dev-contributor",
        )
    )
    await session.flush()
    newer = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert newer.status_code == 202, newer.text

    response = await client.post(
        f"/trials/{trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409
    assert "active job" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_trial_id == trial_id)
        )
        == 0
    )


async def test_submission_uses_pinned_credential_mapping_without_harbor_agents(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """Admission reads Harbor's task models, but known agents queue on the pinned
    credential map, never on Harbor's agent factory."""
    from ge_api.adapters.harbor_roster import clear_native_agent_cache

    _with_meter(api_app, tmp_path, max_job_usd=None)
    secret = json.dumps(
        {
            "tokens": {
                "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                "refresh_token": "rt_" + "G7vQm4x" * 6,
            }
        }
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "oauth_subscription",
            "label": "codex_subscription",
            "secret": secret,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    original_import = builtins.__import__
    attempted_factory_imports = 0

    def no_harbor(name, globals=None, locals=None, fromlist=(), level=0):
        nonlocal attempted_factory_imports
        # Harbor's task models are a required dependency that admission reads; its
        # agent factory is what the pinned credential mapping must not need.
        if name == "harbor.agents" or name.startswith("harbor.agents."):
            if name == "harbor.agents.factory":
                attempted_factory_imports += 1
            raise ImportError("Harbor's agent factory is intentionally absent")
        return original_import(name, globals, locals, fromlist, level)

    clear_native_agent_cache()
    monkeypatch.setattr(builtins, "__import__", no_harbor)
    try:
        responses = [
            await client.post(
                "/jobs",
                json={"task_id": str(task.task_id), "agents": ["codex"]},
                headers=as_user("dev-contributor"),
            )
            for _ in range(2)
        ]
    finally:
        clear_native_agent_cache()

    assert attempted_factory_imports == 1
    assert all(response.status_code == 202 for response in responses)
    assert all(secret not in response.text for response in responses)
    for response in responses:
        binding = await session.scalar(
            sa.select(JobCredential).where(
                JobCredential.job_id == response.json()["job_id"]
            )
        )
        assert binding is not None
        assert str(binding.credential_id) == created.json()["credential_id"]


@pytest.mark.parametrize("explicit", [False, True])
async def test_submission_binds_codex_credential_with_spendless_sibling(
    client, api_app, session, task, tmp_path, explicit
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex_api",
            "secret": "sk-proj-" + "Nr6Wx3p" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    payload: dict[str, object] = {
        "task_id": str(task.task_id),
        "agents": ["nop", "codex"],
    }
    if explicit:
        payload["credential_id"] = credential_id

    response = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    binding = await session.scalar(
        sa.select(JobCredential).where(
            JobCredential.job_id == response.json()["job_id"]
        )
    )
    assert binding is not None
    assert str(binding.credential_id) == credential_id


async def test_submission_rejects_model_outside_exact_credential_catalog(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "oauth_subscription",
            "label": "codex_subscription",
            "secret": json.dumps(
                {
                    "tokens": {
                        "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                        "refresh_token": "rt_" + "K7mQ3xV" * 6,
                    }
                }
            ),
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    await _listed_codex(
        session, created.json()["credential_id"], slugs=["gpt-5.4-mini"]
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "credential_id": created.json()["credential_id"],
            "models": ["anthropic/claude-sonnet-4-6"],
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "not allowed" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


def _catalog_service():
    """The catalog service with no fakes: codex reads the sign-in's stored rows."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service

    return build_model_catalog_service(object())


async def _listed_codex(
    session, credential_id, *, slugs: list, version: str = "0.159.3"
) -> None:
    """The codex models the main VM listed for this sign-in at `version`."""
    from ge_api.testing import seed_cli_listing

    credential = await session.get(UserCredential, UUID(str(credential_id)))
    await seed_cli_listing(
        session, credential, harness="codex", version=version, slugs=slugs
    )


async def test_shared_submission_service_requires_exact_credential_model_catalog(
    client, api_app, session, task, tmp_path
) -> None:
    """The API and CLI share this boundary, so neither may bypass validation."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "shared_service_codex_api",
            "secret": "sk-proj-" + "R6mV3xQ" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = UUID(created.json()["credential_id"])
    await _listed_codex(session, credential_id, slugs=["gpt-5.4-mini"])
    submit = {
        "meter": api_app.state.services.meter,
        "model_catalogs": ApiSettings().credential_model_catalogs,
        "catalogs": _catalog_service(),
        "agents": ["codex"],
        "credential_id": credential_id,
        "submitted_by": "dev-contributor",
    }

    with pytest.raises(JobSubmissionRefused, match="not allowed"):
        await submit_task_job(
            session,
            task,
            models=["anthropic/claude-sonnet-4-6"],
            **submit,
            may_spend_owner_keys=False,
        )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )

    job = await submit_task_job(
        session,
        task,
        models=["openai/gpt-5.4-mini"],
        **submit,
        may_spend_owner_keys=False,
    )
    assert job.harbor_job_config["agents"] == [
        {"name": "codex", "model_name": "openai/gpt-5.4-mini"}
    ]
    assert {binding.credential_id for binding in job.credentials} == {credential_id}


async def test_submission_persists_allowed_model_with_exact_credential(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    del fake_catalogs  # codex lists are seeded rows
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex_api",
            "secret": "sk-proj-" + "Q4mZ7pL" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    await _listed_codex(
        session, created.json()["credential_id"], slugs=["gpt-5.4-mini"]
    )
    credential_id = created.json()["credential_id"]

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "credential_id": credential_id,
            "models": ["openai/gpt-5.4-mini"],
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "codex", "model_name": "openai/gpt-5.4-mini"}
    ]
    binding = await session.get(JobCredential, (job.job_id, CredentialRole.AGENT))
    assert binding is not None
    assert str(binding.credential_id) == credential_id


async def test_a_cursor_api_key_launches_its_listed_model(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """A direct cursor/<slug> launch uses the key; the gateway route stays closed."""
    from ge_api.testing import seed_cli_listing

    _with_meter(api_app, tmp_path, max_job_usd=None)
    del fake_catalogs
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "cursor",
            "kind": "api_key",
            "label": "cursor_api",
            "secret": "crsr_" + "Q4mZ7pL" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential = await session.get(
        UserCredential, UUID(created.json()["credential_id"])
    )
    await seed_cli_listing(
        session,
        credential,
        harness="cursor-cli",
        version="*",
        slugs=["grok-4.7-high-fast"],
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["cursor-cli"],
            "credential_id": created.json()["credential_id"],
            "models": ["cursor/grok-4.7-high-fast"],
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {"name": "cursor-cli", "model_name": "cursor/grok-4.7-high-fast"}
    ]


def test_launch_option_kwargs_admit_generic_options_and_the_effort_alias() -> None:
    """Launch options (layer 2): kwargs are admitted against the pinned agent's
    declared options; `model_effort` is an alias for the row's effort kwarg."""
    from ge_api.services.jobs import LaunchOptionAdmission, launch_option_kwargs
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogModel

    codex = MODEL_PROVIDERS["codex"]
    claude = MODEL_PROVIDERS["claude-code"]
    spark = CatalogModel(
        provider_model_id="gpt-5.3-codex-spark",
        harbor_model_name="openai/gpt-5.3-codex-spark",
        display_name="Spark",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
    )
    astra = CatalogModel(
        provider_model_id="gpt-6-astra",
        harbor_model_name="openai/gpt-6-astra",
        display_name="Astra",
        efforts=("low", "medium", "high", "xhigh", "max", "ultra"),
    )
    tierless = CatalogModel(
        provider_model_id="gpt-basic",
        harbor_model_name="openai/gpt-basic",
        display_name="Basic",
    )

    def kwargs(row, agent, options=None, **extra):
        return launch_option_kwargs(
            row, agent=agent, agent_options=options or {}, **extra
        )

    assert kwargs(codex, "codex", catalog_models=[spark]) == {}
    # The alias and the generic key land on the same Harbor kwarg.
    assert kwargs(
        codex, "codex", model_effort="xhigh", catalog_models=[spark, astra]
    ) == {"reasoning_effort": "xhigh"}
    assert kwargs(
        codex,
        "codex",
        {"reasoning_effort": "xhigh", "web_search": "live"},
        catalog_models=[spark],
    ) == {"reasoning_effort": "xhigh", "web_search": "live"}
    # No catalog match (runtime-default model): the row vocabulary is the only rule.
    assert kwargs(codex, "codex", model_effort="ultra") == {"reasoning_effort": "ultra"}
    with pytest.raises(JobSubmissionRefused, match="disagrees with agent_options"):
        kwargs(codex, "codex", {"reasoning_effort": "low"}, model_effort="high")
    # Every fanned-out model must offer a catalog-bound value; no tiers means none.
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(
            codex, "codex", {"reasoning_effort": "ultra"}, catalog_models=[astra, spark]
        )
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(codex, "codex", model_effort="high", catalog_models=[tierless])
    with pytest.raises(JobSubmissionRefused, match="reasoning_effort does not accept"):
        kwargs(codex, "codex", model_effort="turbo")
    with pytest.raises(
        JobSubmissionRefused, match="does not accept launch option test_cmd"
    ):
        kwargs(codex, "codex", {"test_cmd": "make test"})
    with pytest.raises(
        JobSubmissionRefused, match="claude-code does not accept a model"
    ):
        kwargs(claude, "claude-code", model_effort="high")
    with pytest.raises(
        JobSubmissionRefused, match="nop does not accept a model effort"
    ):
        kwargs(None, "nop", model_effort="high")
    # Declared kinds coerce JSON strings; policy-denied names never admit.
    assert kwargs(
        claude, "claude-code", {"max_turns": "12", "reasoning_effort": "max"}
    ) == {"max_turns": 12, "reasoning_effort": "max"}
    assert kwargs(None, "aider", {"cache_prompts": "true"}) == {"cache_prompts": True}
    with pytest.raises(JobSubmissionRefused, match="launch option max_budget_usd"):
        kwargs(claude, "claude-code", {"max_budget_usd": 3})
    # A pass-through effort's only vocabulary is a catalog model's tiers: with none
    # in hand (a native route these agents have no row for), it is refused.
    assert kwargs(
        None, "mini-swe-agent", {"reasoning_effort": "high"}, catalog_models=[spark]
    ) == {"reasoning_effort": "high"}
    for agent in ("mini-swe-agent", "swe-agent", "aider"):
        with pytest.raises(
            JobSubmissionRefused, match="not offered for the picked model"
        ):
            kwargs(None, agent, {"reasoning_effort": "bogus value"})

    grok = MODEL_PROVIDERS["grok"]
    grok_47 = CatalogModel(
        provider_model_id="grok-4.7",
        harbor_model_name="xai/grok-4.7",
        display_name="Grok 4.7",
        context_length=256_000,
        context_windows=(256_000, 500_000),
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
    )
    assert kwargs(grok, "grok-build", catalog_models=[grok_47]) == {}
    assert kwargs(
        grok,
        "grok-build",
        {"reasoning_effort": "high", "context_window": 500_000},
        catalog_models=[grok_47],
    ) == {"reasoning_effort": "high", "context_window": 500_000}
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(
            grok,
            "grok-build",
            {"reasoning_effort": "high", "context_window": 300_000},
            catalog_models=[grok_47],
        )
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(
            grok,
            "grok-build",
            {"context_window": 256_000},
            admission=LaunchOptionAdmission.EXACT_TARGET,
        )
    # A fresh native submission with no picked model is fail-closed.
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(grok, "grok-build", {"context_window": 256_000})
    # Harbor Checks re-admits a saved native pick, already validated when saved.
    assert kwargs(
        grok,
        "grok-build",
        {"context_window": 256_000},
        admission=LaunchOptionAdmission.SAVED_PICK,
    ) == {"context_window": 256_000}
    # Only the current-catalog admission carries catalog rows.
    with pytest.raises(ValueError, match="only the current-catalog admission"):
        kwargs(
            grok,
            "grok-build",
            {"context_window": 256_000},
            admission=LaunchOptionAdmission.SAVED_PICK,
            catalog_models=[grok_47],
        )
    with pytest.raises(ValueError, match="only the current-catalog admission"):
        kwargs(
            grok,
            "grok-build",
            {"context_window": 256_000},
            admission=LaunchOptionAdmission.EXACT_TARGET,
            catalog_models=[grok_47],
        )


async def test_submission_carries_the_model_effort_as_a_harbor_agent_kwarg(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """Agent model effort (2026-09-14): a codex run's effort lands on Harbor's
    `agents[].kwargs`; an unknown level and a target matrix are refused."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    del fake_catalogs  # codex lists are seeded rows
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex_api",
            "secret": "sk-proj-" + "E7fRt2K" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    await _listed_codex(
        session,
        created.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )
    credential_id = created.json()["credential_id"]
    body = {
        "task_id": str(task.task_id),
        "agents": ["codex"],
        "credential_id": credential_id,
        "models": ["openai/gpt-5.4-mini"],
    }

    refused = await client.post(
        "/jobs",
        json={**body, "model_effort": "turbo"},
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "launch option reasoning_effort does not accept this value" in refused.text
    unlisted = await client.post(
        "/jobs",
        json={**body, "model_effort": "ultra"},
        headers=as_user("dev-contributor"),
    )
    assert unlisted.status_code == 409, unlisted.text
    assert "reasoning_effort is not offered for the picked model" in unlisted.text
    # One exact target may carry options since PR 388's walkthrough; two cannot.
    malformed = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "codex", "provider_model_id": "openai/gpt-4.1"},
                {"harness": "aider", "provider_model_id": "openai/gpt-4.1"},
            ],
            "model_effort": "high",
        },
        headers=as_user("dev-contributor"),
    )
    assert malformed.status_code == 422, malformed.text
    # Codex / CodeRabbit (PR 384): native-only, one model.
    for extra in (
        {"gateway": "litellm"},
        {"models": ["openai/gpt-5.4-mini", "openai/gpt-5.4"]},
    ):
        rejected = await client.post(
            "/jobs",
            json={**body, **extra, "model_effort": "high"},
            headers=as_user("dev-contributor"),
        )
        assert rejected.status_code == 422, rejected.text

    response = await client.post(
        "/jobs",
        json={**body, "model_effort": "xhigh"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {
            "name": "codex",
            "model_name": "openai/gpt-5.4-mini",
            "kwargs": {"reasoning_effort": "xhigh"},
        }
    ]


async def test_submission_admits_generic_agent_options_against_the_declared_schema(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """Launch options (layer 2): `agent_options` ride to Harbor kwargs through the
    pinned agent's declared schema and the policy; the effort alias shares the kwarg."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    del fake_catalogs  # codex lists are seeded rows
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex_options",
            "secret": "sk-proj-" + "Q2wLm7Z" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    await _listed_codex(
        session,
        created.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )
    body = {
        "task_id": str(task.task_id),
        "agents": ["codex"],
        "credential_id": created.json()["credential_id"],
        "models": ["openai/gpt-5.4-mini"],
    }

    for options, needle in (
        ({"test_cmd": "make test"}, "codex does not accept launch option test_cmd"),
        ({"web_search": "sometimes"}, "launch option web_search does not accept"),
        ({"reasoning_effort": "ultra"}, "not offered for the picked model"),
    ):
        refused = await client.post(
            "/jobs",
            json={**body, "agent_options": options},
            headers=as_user("dev-contributor"),
        )
        assert refused.status_code == 409, refused.text
        assert needle in refused.text, refused.text
    disagree = await client.post(
        "/jobs",
        json={
            **body,
            "agent_options": {"reasoning_effort": "low"},
            "model_effort": "high",
        },
        headers=as_user("dev-contributor"),
    )
    assert disagree.status_code == 409, disagree.text
    assert "disagrees with agent_options" in disagree.text
    for extra in (
        {"agents": ["codex", "aider"]},
        {"gateway": "litellm"},
        {"models": ["openai/gpt-5.4-mini", "openai/gpt-5.4"]},
    ):
        malformed = await client.post(
            "/jobs",
            json={**body, **extra, "agent_options": {"web_search": "live"}},
            headers=as_user("dev-contributor"),
        )
        assert malformed.status_code == 422, malformed.text

    response = await client.post(
        "/jobs",
        json={**body, "agent_options": {"web_search": "live"}, "model_effort": "xhigh"},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {
            "name": "codex",
            "model_name": "openai/gpt-5.4-mini",
            "kwargs": {"reasoning_effort": "xhigh", "web_search": "live"},
        }
    ]


async def test_a_launch_option_loader_failure_refuses_instead_of_500(
    client, api_app, task, tmp_path, monkeypatch
) -> None:
    """Devin / Codex (PR 387 r3): a Harbor import or descriptor failure while
    admitting options is a 409 refusal, never an internal server error."""
    from ge_api.services import jobs as jobs_service

    _with_meter(api_app, tmp_path, max_job_usd=None)

    def broken(*args, **kwargs):
        raise ImportError("harbor.agents.factory is not importable")

    monkeypatch.setattr(jobs_service, "admit_launch_options", broken)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "agent_options": {"web_search": "live"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "launch options are unavailable for codex" in response.text


async def test_an_exact_single_target_carries_agent_options(
    client, api_app, session, task, tmp_path
) -> None:
    """UI walkthrough (PR 388): an OpenRouter-routed harness is submitted as one
    exact target, so its launch options must ride that path too; two targets and
    a gateway route still refuse."""
    _with_meter(api_app, tmp_path, max_job_usd=10)
    gateway = _PreparedOpenRouterGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-production-shaped-B7y_Ld4Rx9Fy3nRx9Fy3n",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    body = {
        "task_id": str(task.task_id),
        "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
        "credential_id": created.json()["credential_id"],
        "n_attempts": 1,
    }

    for extra in (
        {
            "targets": [
                {"harness": "aider", "provider_model_id": "openai/gpt-4.1"},
                {"harness": "goose", "provider_model_id": "openai/gpt-4.1"},
            ]
        },
        {"gateway": "litellm"},
    ):
        refused = await client.post(
            "/jobs",
            json={**body, **extra, "agent_options": {"map_tokens": 1024}},
            headers=as_user("dev-contributor"),
        )
        assert refused.status_code == 422, refused.text
    undeclared = await client.post(
        "/jobs",
        json={**body, "agent_options": {"test_cmd": "make"}},
        headers=as_user("dev-contributor"),
    )
    assert undeclared.status_code == 409, undeclared.text
    assert "aider does not accept launch option test_cmd" in undeclared.text
    # Devin / Codex (PR 387 r3): no catalog evidence rides an exact target, so a
    # catalog-bound option is refused there instead of taking the vocabulary.
    bound = await client.post(
        "/jobs",
        json={
            **body,
            "targets": [{"harness": "codex", "provider_model_id": "openai/gpt-5.4"}],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user("dev-contributor"),
    )
    assert bound.status_code == 409, bound.text
    assert "reasoning_effort is not offered for the picked model" in bound.text

    response = await client.post(
        "/jobs",
        json={**body, "agent_options": {"map_tokens": "1024", "auto_test": "false"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"] == [
        {
            "name": "aider",
            "model_name": "openrouter/openai/gpt-4.1",
            "kwargs": {"map_tokens": 1024, "auto_test": False},
        }
    ]


async def test_a_direct_target_on_a_model_with_tiers_needs_a_level(
    client, api_app, session, task, tmp_path
) -> None:
    """A direct OpenRouter target follows the launch rule; it says the route cannot
    carry a level, and a model listing no tiers still runs."""

    class TieredGateway(_PreparedOpenRouterGateway):
        """Reports the tiers the key's catalog lists for one model."""

        async def prepare_run(
            self, selection, credential, ceiling, *, spent_usd: float = 0.0
        ):
            """The prepared route, with that model's tiers on its target."""
            route = await super().prepare_run(
                selection, credential, ceiling, spent_usd=spent_usd
            )
            tiered = "openai/gpt-5.4"
            return replace(
                route,
                targets=tuple(
                    replace(
                        target,
                        efforts=(
                            ("low", "high")
                            if target.provider_model_id == tiered
                            else ()
                        ),
                    )
                    for target in route.targets
                ),
            )

    _with_meter(api_app, tmp_path, max_job_usd=10)
    gateway = TieredGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-production-shaped-B7y_Ld4Rx9Fy3nRx9Fy3n",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    body = {
        "task_id": str(task.task_id),
        "credential_id": created.json()["credential_id"],
        "n_attempts": 1,
    }

    refused = await client.post(
        "/jobs",
        json={
            **body,
            "targets": [{"harness": "codex", "provider_model_id": "openai/gpt-5.4"}],
        },
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "a direct OpenRouter target cannot carry one" in refused.text
    assert "one target per job" not in refused.text
    assert len(gateway.finished) == 1

    several = await client.post(
        "/jobs",
        json={
            **body,
            "targets": [
                {"harness": "codex", "provider_model_id": "openai/gpt-5.4"},
                {"harness": "codex", "provider_model_id": "openai/gpt-4.1"},
            ],
        },
        headers=as_user("dev-contributor"),
    )
    assert several.status_code == 409, several.text
    assert "through the gateway, one target per job" in several.text

    tierless = await client.post(
        "/jobs",
        json={
            **body,
            "targets": [{"harness": "codex", "provider_model_id": "openai/gpt-4.1"}],
        },
        headers=as_user("dev-contributor"),
    )
    assert tierless.status_code == 202, tierless.text


@pytest.mark.parametrize("own_key_routing", [True, False])
async def test_an_openrouter_key_keeps_deepseek_ids_on_its_own_route(
    client, api_app, session, task, tmp_path, own_key_routing
) -> None:
    """Review of the own-key branch: OpenRouter lists `deepseek/` ids too, so an
    OpenRouter key on one stays on the direct OpenRouter route, switch on or off."""
    from ge_api.db.tables import JobModelRoute

    _with_meter(api_app, tmp_path, max_job_usd=10)
    api_app.state.services = replace(
        api_app.state.services,
        model_gateway=_PreparedOpenRouterGateway(),
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": own_key_routing}
        ),
    )
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "aider", "provider_model_id": "deepseek/deepseek-flash"}
            ],
            "credential_id": created.json()["credential_id"],
            "n_attempts": 1,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.scalar(
        sa.select(JobModelRoute).where(
            JobModelRoute.job_id == UUID(response.json()["job_id"])
        )
    )
    assert route is not None
    assert route.provider.value == "openrouter"


async def test_openrouter_submission_records_ordered_normalized_route(
    client, api_app, session, task, tmp_path
) -> None:
    from decimal import Decimal

    from ge_api.db.tables import JobModelRoute

    _with_meter(api_app, tmp_path, max_job_usd=10)
    gateway = _PreparedOpenRouterGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "route_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "aider", "provider_model_id": "openai/gpt-4.1"},
                {"harness": "hermes", "provider_model_id": "openai/gpt-4.1"},
            ],
            "credential_id": created.json()["credential_id"],
            "n_attempts": 1,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    route = await session.scalar(
        sa.select(JobModelRoute).where(
            JobModelRoute.job_id == UUID(response.json()["job_id"])
        )
    )
    assert route is not None
    assert route.provider.value == "openrouter"
    assert route.credential_source is CredentialSource.BYO_API_KEY
    assert route.total_estimated_usd == Decimal("0.600000000000000000")
    assert [target.ordinal for target in route.targets] == [0, 1]
    assert [target.harness_name for target in route.targets] == ["aider", "hermes"]
    assert {target.provider_model_id for target in route.targets} == {"openai/gpt-4.1"}
    assert {target.harbor_model_name for target in route.targets} == {
        "openrouter/openai/gpt-4.1"
    }
    assert all(
        target.input_usd_per_token == Decimal("0.000001") for target in route.targets
    )
    assert gateway.selections[0].token_bound == 100_000


async def test_duplicate_openrouter_submission_reuses_active_snapshot(
    client, api_app, session, task, tmp_path
) -> None:
    from ge_core.ports.model_gateway import UsageDisposition

    _with_meter(api_app, tmp_path, max_job_usd=10)
    gateway = _PreparedOpenRouterGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "idempotent_route_key",
            "secret": "sk-or-v1-idempotent-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    payload = {
        "task_id": str(task.task_id),
        "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
        "credential_id": created.json()["credential_id"],
    }

    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    second = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert first.status_code == second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    assert len(gateway.selections) == 2
    assert len(gateway.finished) == 1
    assert (
        gateway.finished[0][1].disposition is UsageDisposition.ABANDONED_BEFORE_ENQUEUE
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_duplicate_cheaperinference_submission_reuses_active_gateway_intent(
    client, api_app, session, task, tmp_path
) -> None:
    catalog_calls: list[object] = []
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        catalog_calls=catalog_calls,
        fail_catalog_after=1,
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }

    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert first.status_code == replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]
    assert len(catalog_calls) == 1
    route = await session.get(JobGatewayRoute, UUID(first.json()["job_id"]))
    assert route is not None
    assert route.request_cost == 0
    assert route.cache_read_input_token_cost == 0.00000001
    assert route.cache_creation_input_token_cost == 0.00000002
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_cheaperinference_replay_rehydrates_after_the_active_job_terminalizes(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    import ge_api.services.jobs as jobs_service

    catalog_calls: list[object] = []
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        catalog_calls=catalog_calls,
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    first_id = UUID(first.json()["job_id"])
    first_route = await session.get(JobGatewayRoute, first_id)
    assert first_route is not None

    original_lock = jobs_service._lock_submission_scope

    async def terminalize_before_locked_lookup(*args, **kwargs):
        await original_lock(*args, **kwargs)
        locked_session = args[0]
        await locked_session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == first_id)
            .values(status=RunStatus.SUCCEEDED)
        )

    monkeypatch.setattr(
        jobs_service, "_lock_submission_scope", terminalize_before_locked_lookup
    )
    rerun = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))

    assert rerun.status_code == 202, rerun.text
    rerun_id = UUID(rerun.json()["job_id"])
    assert rerun_id != first_id
    rerun_route = await session.get(JobGatewayRoute, rerun_id)
    assert rerun_route is not None
    # Both runs are served from the login's one entry and name the real model.
    assert rerun_route.deployment_alias == first_route.deployment_alias
    assert rerun_route.model == first_route.model
    assert not rerun_route.model.startswith("ge-")
    assert rerun_route.catalog_observed_at is not None
    assert len(catalog_calls) == 2


async def test_a_pre_deploy_own_key_quote_does_not_replay_a_missing_request_fee(
    client, api_app, session, task, tmp_path
) -> None:
    """A fresh legacy quote must re-read the fee before accepting a replay."""
    catalog_calls: list[object] = []
    credential = await _with_cheaperinference_byok(
        api_app, session, tmp_path, catalog_calls=catalog_calls, request_usd="0.01"
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "cheaperinference/gpt-4.1-nano"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job_id = UUID(first.json()["job_id"])
    job = await session.get(JobSubmission, job_id)
    route = await session.get(JobGatewayRoute, job_id)
    assert job is not None and route is not None and job.estimated_usd is not None
    job.estimated_usd -= 0.01
    route.request_cost = None
    await session.commit()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 409, replay.text
    assert len(catalog_calls) == 2
    assert route.token_id is None


async def test_a_fee_free_legacy_replay_saves_its_verified_fee(
    client, api_app, session, task, tmp_path
) -> None:
    """An accepted replay makes the old unminted quote usable by the worker."""
    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "cheaperinference/gpt-4.1-nano"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job_id = UUID(first.json()["job_id"])
    route = await session.get(JobGatewayRoute, job_id)
    assert route is not None and route.request_cost == 0 and route.token_id is None
    route.request_cost = None
    await session.commit()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == str(job_id)
    await session.refresh(route)
    assert route.request_cost == 0


@pytest.mark.parametrize(
    ("expired", "key_replaced"), [(False, False), (True, False), (False, True)]
)
async def test_a_minted_legacy_own_key_replay_keeps_its_running_quote(
    client, api_app, session, task, tmp_path, expired, key_replaced
) -> None:
    """Today's fee cannot turn an identical running-job replay into a conflict."""
    from ge_api.services.credentials import replace_credential_secret

    calls: list[object] = []
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        catalog_calls=calls,
        cache_write_usd_per_token="0.0000005",
        request_usd="0.01",
    )
    settings = get_api_settings().model_copy(
        update={"job_blended_usd_per_million_tokens": 0.01}
    )
    api_app.dependency_overrides[get_api_config] = lambda: settings
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "cheaperinference/gpt-4.1-nano"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    try:
        first = await client.post(
            "/jobs", json=payload, headers=as_user("dev-contributor")
        )
        assert first.status_code == 202, first.text
        assert first.json()["estimated_usd"] == pytest.approx(0.094)
        job_id = UUID(first.json()["job_id"])
        route = await session.get(JobGatewayRoute, job_id)
        job = await session.get(JobSubmission, job_id)
        assert route is not None and job is not None
        route.request_cost = None
        route.token_id = "legacy-minted-token"
        if expired:
            route.catalog_observed_at = datetime.now(UTC) - timedelta(days=2)
        job.estimated_usd = 0.084
        if key_replaced:
            await replace_credential_secret(
                session,
                api_app.state.services.secrets,
                credential_id=credential.credential_id,
                user_id="dev-contributor",
                secret="ci-replaced-legacy-key-Qn4t8rP2b6v5",
                salt="jobs-api-legacy-rotation",
            )
        await session.commit()
        replay = await client.post(
            "/jobs", json=payload, headers=as_user("dev-contributor")
        )
    finally:
        api_app.dependency_overrides.pop(get_api_config)

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == str(job_id)
    assert replay.json()["estimated_usd"] == pytest.approx(0.084)
    assert len(calls) == 1


async def test_a_matching_legacy_reprice_saves_the_full_price(
    client, api_app, session, task, tmp_path
) -> None:
    """A matching floor must not combine a new fee with stale token rates."""
    credential = await _with_cheaperinference_byok(
        api_app, session, tmp_path, request_usd="0.01"
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "cheaperinference/gpt-4.1-nano"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job_id = UUID(first.json()["job_id"])
    route = await session.get(JobGatewayRoute, job_id)
    assert route is not None
    route.request_cost = None
    route.input_cost_per_token = 0.0000001
    route.output_cost_per_token = 0.0000001
    await session.commit()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 202, replay.text
    await session.refresh(route)
    assert route.request_cost == pytest.approx(0.01)
    assert route.input_cost_per_token == pytest.approx(0.000000085)
    assert route.output_cost_per_token == pytest.approx(0.00000034)


async def test_a_cancelled_legacy_route_is_not_repriced_as_launchable(
    client, api_app, session, task, tmp_path
) -> None:
    """A replay cannot make a stopping legacy run look ready to launch."""
    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "cheaperinference/gpt-4.1-nano"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job_id = UUID(first.json()["job_id"])
    route = await session.get(JobGatewayRoute, job_id)
    job = await session.get(JobSubmission, job_id)
    assert route is not None and job is not None
    route.request_cost = None
    job.cancel_requested_at = datetime.now(UTC)
    await session.commit()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 409, replay.text
    await session.refresh(route)
    assert route.request_cost is None


async def test_cheaperinference_active_replay_refreshes_an_expired_price_snapshot(
    client, api_app, session, task, tmp_path
) -> None:
    catalog_calls: list[object] = []
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        catalog_calls=catalog_calls,
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    route = await session.get(JobGatewayRoute, UUID(first.json()["job_id"]))
    assert route is not None
    route.catalog_observed_at = datetime.now(UTC) - timedelta(days=2)
    await session.flush()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]
    assert len(catalog_calls) == 2
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_cheaperinference_replay_after_a_key_edit_refuses_the_pending_job(
    client, api_app, session, task, tmp_path
) -> None:
    """The route records the key it was admitted on. A replay after an in-place
    edit re-admits the new key and refuses the pending job, which cannot launch."""
    from ge_api.services.credentials import replace_credential_secret

    catalog_calls: list[object] = []
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        catalog_calls=catalog_calls,
    )
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    route = await session.get(JobGatewayRoute, UUID(first.json()["job_id"]))
    assert route is not None
    assert route.credential_secret_ref == credential.secret_ref
    await replace_credential_secret(
        session,
        api_app.state.services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret="ci-replacement-key-Zq7_Lm2Rt5Yp8Wn3Hs6J",
        salt="jobs-api-cheaperinference",
    )
    await session.flush()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert len(catalog_calls) == 2
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"] == "active job has incompatible intent: gateway_key"


async def test_cheaperinference_replay_of_a_launched_job_survives_a_key_edit(
    client, api_app, session, task, tmp_path
) -> None:
    """An activated route runs on the key it registered, so an edit after launch
    leaves a duplicate submission answering with the running job."""
    from ge_api.services.credentials import replace_credential_secret

    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    first = await client.post("/jobs", json=payload, headers=as_user("dev-contributor"))
    route = await session.get(JobGatewayRoute, UUID(first.json()["job_id"]))
    assert route is not None
    route.token_id = "hashed-token-id"
    await replace_credential_secret(
        session,
        api_app.state.services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret="ci-replacement-key-Zq7_Lm2Rt5Yp8Wn3Hs6J",
        salt="jobs-api-cheaperinference",
    )
    await session.flush()

    replay = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]


async def test_cheaperinference_budget_uses_the_highest_input_or_cache_rate(
    client, api_app, session, task, tmp_path
) -> None:
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        cache_write_usd_per_token="0.0000005",
    )
    api_settings = get_api_settings().model_copy(
        update={"job_blended_usd_per_million_tokens": 0.01}
    )
    api_app.dependency_overrides[get_api_config] = lambda: api_settings

    try:
        response = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "targets": [
                    {
                        "harness": "goose",
                        "provider_model_id": "cheaperinference/gpt-4.1-nano",
                    }
                ],
                "credential_id": str(credential.credential_id),
                "gateway": "litellm",
            },
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.dependency_overrides.pop(get_api_config)

    assert response.status_code == 202, response.text
    assert response.json()["estimated_usd"] == pytest.approx(0.084)


async def test_cheaperinference_budget_adds_one_request_fee_per_trial(
    client, api_app, session, task, tmp_path
) -> None:
    """A litellm own-key quote adds the catalog's per-request fee once per trial."""
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        cache_write_usd_per_token="0.0000005",
        request_usd="0.01",
    )
    api_settings = get_api_settings().model_copy(
        update={"job_blended_usd_per_million_tokens": 0.01}
    )
    api_app.dependency_overrides[get_api_config] = lambda: api_settings

    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    try:
        response = await client.post(
            "/jobs", json=payload, headers=as_user("dev-contributor")
        )
        assert response.status_code == 202, response.text
        assert response.json()["estimated_usd"] == pytest.approx(0.094)
        route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
        assert route is not None
        assert route.request_cost == pytest.approx(0.01)
        replay = await client.post(
            "/jobs", json=payload, headers=as_user("dev-contributor")
        )
    finally:
        api_app.dependency_overrides.pop(get_api_config)

    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == response.json()["job_id"]
    assert replay.json()["estimated_usd"] == pytest.approx(0.094)


async def test_cheaperinference_budget_adds_the_request_fee_for_every_trial(
    client, api_app, session, task, tmp_path
) -> None:
    """Two attempts each add 100_000 tokens at 0.00000084 plus one 0.01 fee, 0.188."""
    credential = await _with_cheaperinference_byok(
        api_app,
        session,
        tmp_path,
        cache_write_usd_per_token="0.0000005",
        request_usd="0.01",
    )
    api_settings = get_api_settings().model_copy(
        update={"job_blended_usd_per_million_tokens": 0.01}
    )
    api_app.dependency_overrides[get_api_config] = lambda: api_settings

    try:
        response = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "targets": [
                    {
                        "harness": "goose",
                        "provider_model_id": "cheaperinference/gpt-4.1-nano",
                    }
                ],
                "n_attempts": 2,
                "credential_id": str(credential.credential_id),
                "gateway": "litellm",
            },
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.dependency_overrides.pop(get_api_config)

    assert response.status_code == 202, response.text
    assert response.json()["estimated_usd"] == pytest.approx(0.188)


@pytest.mark.parametrize("model", ["gpt-4.1-nano", "cheaperinference/"])
async def test_cheaperinference_requires_canonical_model_route(
    client, api_app, session, task, tmp_path, model
) -> None:
    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": model}],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "CheaperInference model route is invalid"


@pytest.mark.parametrize(
    "price_age",
    [timedelta(days=1, seconds=1), timedelta(minutes=-6)],
    ids=["older-than-platform-window", "beyond-future-skew"],
)
async def test_cheaperinference_requires_a_fresh_provider_price_timestamp(
    client, api_app, session, task, tmp_path, price_age
) -> None:
    credential = await _with_cheaperinference_byok(
        api_app, session, tmp_path, price_age=price_age
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "cheaperinference/gpt-4.1-nano",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "CheaperInference model requires a fresh credential-scoped price"
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_cheaperinference_revalidates_credential_after_submission_lock(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    import ge_api.services.jobs as jobs_service

    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)

    async def revoke_while_submission_waits(locked_session, *, credential_id):
        locked = await locked_session.get(UserCredential, credential_id)
        assert locked is not None
        locked.revoked_at = datetime.now(UTC)
        await locked_session.flush()

    monkeypatch.setattr(
        jobs_service,
        "lock_credential_admission_scope",
        revoke_while_submission_waits,
    )
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "cheaperinference/gpt-4.1-nano",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "CheaperInference credential became unusable before enqueue"
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_cheaperinference_refuses_a_key_edited_while_submission_waits(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    import ge_api.services.jobs as jobs_service

    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)

    async def edit_while_submission_waits(locked_session, *, credential_id):
        locked = await locked_session.get(UserCredential, credential_id)
        assert locked is not None
        locked.secret_ref = "file:edited-in-place"
        await locked_session.flush()

    monkeypatch.setattr(
        jobs_service,
        "lock_credential_admission_scope",
        edit_while_submission_waits,
    )
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "cheaperinference/gpt-4.1-nano",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "CheaperInference credential became unusable before enqueue"
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_cheaperinference_refuses_a_key_edited_during_catalog_admission(
    client, api_app, session, task, tmp_path
) -> None:
    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)
    catalogs = api_app.state.model_catalogs
    fetch = catalogs.catalog

    async def edit_mid_fetch(*args, **kwargs):
        fetched = await fetch(*args, **kwargs)
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential.credential_id)
            .values(secret_ref="file:edited-in-place")
        )
        return fetched

    catalogs.catalog = edit_mid_fetch
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "cheaperinference/gpt-4.1-nano",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "CheaperInference credential became unusable during admission"
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_openrouter_refuses_a_key_edited_during_route_preparation(
    client, api_app, session, task, tmp_path
) -> None:
    from ge_core.ports.model_gateway import UsageDisposition

    _with_meter(api_app, tmp_path, max_job_usd=10)

    class EditingGateway(_PreparedOpenRouterGateway):
        async def prepare_run(
            self, selection, credential, ceiling, *, spent_usd: float = 0.0
        ):
            await session.execute(
                sa.update(UserCredential)
                .where(UserCredential.credential_id == credential.credential_id)
                .values(secret_ref="file:edited-in-place")
            )
            return await super().prepare_run(
                selection, credential, ceiling, spent_usd=spent_usd
            )

    gateway = EditingGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "edited_route_key",
            "secret": "sk-or-v1-edited-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "credential_id": created.json()["credential_id"],
            "n_attempts": 1,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "OpenRouter credential became unusable during route preparation"
    )
    assert [usage.disposition for _, usage in gateway.finished] == [
        UsageDisposition.ABANDONED_BEFORE_ENQUEUE
    ]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_openrouter_refuses_a_key_edited_while_submission_waits(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    import ge_api.services.jobs as jobs_service
    from ge_core.ports.model_gateway import UsageDisposition

    _with_meter(api_app, tmp_path, max_job_usd=10)
    gateway = _PreparedOpenRouterGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "edited_while_waiting",
            "secret": "sk-or-v1-waiting-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    lock_submission = jobs_service._lock_submission_scope

    async def edit_while_submission_waits(locked_session, **kwargs):
        await lock_submission(locked_session, **kwargs)
        await locked_session.execute(
            sa.update(UserCredential)
            .where(
                UserCredential.credential_id == UUID(created.json()["credential_id"])
            )
            .values(secret_ref="file:edited-in-place")
        )

    monkeypatch.setattr(
        jobs_service, "_lock_submission_scope", edit_while_submission_waits
    )
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "credential_id": created.json()["credential_id"],
            "n_attempts": 1,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "OpenRouter credential became unusable before enqueue"
    )
    assert [usage.disposition for _, usage in gateway.finished] == [
        UsageDisposition.ABANDONED_BEFORE_ENQUEUE
    ]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_cheaperinference_gateway_intent_freezes_certified_self_hosted_judge(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    credential = await _with_cheaperinference_byok(api_app, session, tmp_path)
    alias = "sh-deadbeef-judge"
    certified = False

    async def facts(session, *, user_id, aliases, hold_sampling):
        del session, user_id
        # Submission reads the facts it freezes under the sampling lock.
        assert aliases == {alias} and hold_sampling
        return {
            alias: SelfHostedAliasFacts(
                alias=alias,
                model_id="gemma-4-2b",
                endpoint_id=uuid4(),
                endpoint_label="judge endpoint",
                judge_certified=certified,
                quantization="Q4_K_M",
                requires_quantization=False,
                parallel_slots=4,
                loaded=True,
                lane_bearing=True,
            )
        }

    monkeypatch.setattr("ge_api.services.jobs.owned_alias_facts", facts)
    payload = {
        "task_id": str(task.task_id),
        "targets": [
            {
                "harness": "goose",
                "provider_model_id": "cheaperinference/gpt-4.1-nano",
            }
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
        "env": {"REWARDKIT_JUDGE": f"openai/{alias}"},
    }

    refused = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )
    assert refused.status_code == 409, refused.text
    assert "not certified" in refused.json()["detail"]

    certified = True
    accepted = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )
    assert accepted.status_code == 202, accepted.text
    route = await session.get(JobGatewayRoute, UUID(accepted.json()["job_id"]))
    assert route is not None
    assert route.judge_model == alias
    assert route.judge_model_quantization == "Q4_K_M"


async def test_draft_mapping_flush_abandons_prepared_openrouter_route(
    client, api_app, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    from ge_core.ports.model_gateway import UsageDisposition

    _with_meter(api_app, tmp_path, max_job_usd=10)
    gateway = _PreparedOpenRouterGateway()
    api_app.state.services = replace(api_app.state.services, model_gateway=gateway)
    await _store_openrouter_list(session)
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        CONTRIBUTOR,
        org="authoring",
        name="prepared-route-cleanup",
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "draft_route_key",
            "secret": "sk-or-v1-draft-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    real_flush = session.flush

    async def fail_draft_mapping_flush(*args, **kwargs):
        if any(isinstance(row, DraftRevisionRun) for row in session.new):
            raise RuntimeError("draft mapping persistence failed")
        return await real_flush(*args, **kwargs)

    monkeypatch.setattr(session, "flush", fail_draft_mapping_flush)
    with pytest.raises(RuntimeError, match="draft mapping persistence failed"):
        await client.post(
            "/jobs",
            json={
                "draft_id": str(draft.draft_id),
                "expected_revision_id": str(draft.current_revision_id),
                "targets": [
                    {
                        "harness": "aider",
                        "provider_model_id": "openai/gpt-4.1",
                    }
                ],
                "credential_id": created.json()["credential_id"],
            },
            headers=as_user(users["contributor"]),
        )

    assert len(gateway.finished) == 1
    assert (
        gateway.finished[0][1].disposition is UsageDisposition.ABANDONED_BEFORE_ENQUEUE
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_openrouter_submission_checks_remaining_account_balance(
    client, api_app, session, task, tmp_path
) -> None:
    from ge_core.ports.meter import CostRecord, SpendCeiling

    _with_meter(api_app, tmp_path, max_job_usd=None)
    meter = NoopCostMeter(
        ceilings={
            "dev-contributor": SpendCeiling(user_id="dev-contributor", balance_usd=0.5)
        }
    )
    await meter.record(
        CostRecord(trial_id=uuid4(), user_id="dev-contributor", cost_usd=0.3)
    )
    api_app.state.services = replace(
        api_app.state.services,
        meter=meter,
        model_gateway=_PreparedOpenRouterGateway(),
    )
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "remaining_balance_key",
            "secret": "sk-or-v1-balance-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "credential_id": created.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 402, response.text
    assert "remaining balance of $0.20" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


@pytest.mark.parametrize(
    ("gateway_type", "max_job_usd", "second_model", "expected_status"),
    [
        (_PreparedOpenRouterGateway, 0.1, "openai/gpt-4.1", 402),
        (_ValidatingOpenRouterGateway, 10.0, "missing/model", 409),
    ],
)
async def test_openrouter_matrix_refusal_is_atomic_and_zero_row(
    client,
    api_app,
    session,
    task,
    tmp_path,
    gateway_type,
    max_job_usd,
    second_model,
    expected_status,
) -> None:
    from ge_api.db.tables import CostAttribution, JobModelRoute, JobModelTarget

    _with_meter(api_app, tmp_path, max_job_usd=max_job_usd)
    api_app.state.services = replace(
        api_app.state.services, model_gateway=gateway_type()
    )
    await _store_openrouter_list(session)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "refusal_key",
            "secret": "sk-or-v1-refusal-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "aider", "provider_model_id": "openai/gpt-4.1"},
                {"harness": "hermes", "provider_model_id": second_model},
            ],
            "credential_id": created.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == expected_status, response.text
    for table in (JobSubmission, JobModelRoute, JobModelTarget, CostAttribution):
        assert await session.scalar(sa.select(sa.func.count()).select_from(table)) == 0


async def test_submission_does_not_replace_stale_selected_credential(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)

    async def register(label: str, refresh: str):
        return await client.post(
            "/settings/credentials",
            json={
                "provider": "openai",
                "kind": "oauth_subscription",
                "label": label,
                "secret": json.dumps(
                    {
                        "tokens": {
                            "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                            "refresh_token": refresh,
                        }
                    }
                ),
            },
            headers=as_user("dev-contributor"),
        )

    original = await register("original", "rt_" + "F8wLm2q" * 6)
    assert original.status_code == 201, original.text
    credential_id = original.json()["credential_id"]
    roster = await client.get("/agents", headers=as_user("dev-contributor"))
    codex = next(item for item in roster.json()["items"] if item["name"] == "codex")
    assert codex["satisfying_credential_id"] == credential_id

    revoked = await client.delete(
        f"/settings/credentials/{credential_id}",
        headers=as_user("dev-contributor"),
    )
    assert revoked.status_code == 200, revoked.text
    replacement = await register("replacement", "rt_" + "V9pXc4n" * 6)
    assert replacement.status_code == 201, replacement.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "credential_id": credential_id,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_explicit_non_secret_environment_is_preserved(
    client, api_app, session, users, task, tmp_path
) -> None:
    """An intentional selector uses job_env, not the worker's ambient env."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": {"REWARDKIT_JUDGE": "codex"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert response.json()["env"] == {"REWARDKIT_JUDGE": "codex"}
    row = await session.get(JobEnv, (job_id, "REWARDKIT_JUDGE"))
    assert row is not None
    assert row.value == "codex"


async def test_explicit_codex_judge_effort_is_preserved(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A selected Codex model may override its catalog default effort."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    env = {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.6-sol",
        "CODEX_MODEL_EFFORT": "ultra",
    }

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": env,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["env"] == env
    rows = {
        row.name: row.value
        for row in (
            await session.scalars(
                sa.select(JobEnv).where(JobEnv.job_id == response.json()["job_id"])
            )
        )
    }
    assert rows == env


@pytest.mark.parametrize(
    ("judge", "selector"),
    [
        (
            {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-opus-5-5"},
            "CLAUDE_CODE_MODEL_EFFORT",
        ),
        (
            {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.6-sol"},
            "CODEX_MODEL_EFFORT",
        ),
        ({"REWARDKIT_JUDGE": "openrouter/openai/gpt-6-luna"}, "REWARDKIT_JUDGE_EFFORT"),
    ],
)
async def test_a_judge_that_names_no_level_launches_at_medium(
    client, api_app, session, users, task, tmp_path, judge, selector
) -> None:
    """Every judge runs at a level: one the launch names no level for gets medium."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": judge,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["env"] == {**judge, selector: "medium"}
    row = await session.get(JobEnv, (response.json()["job_id"], selector))
    assert row is not None and row.value == "medium"


async def test_claude_selector_is_accepted_and_returned(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": {"REWARDKIT_JUDGE": "claude-code"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["env"] == {"REWARDKIT_JUDGE": "claude-code"}


async def test_legacy_unapproved_environment_is_never_echoed_on_read(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Rolling deploy reads remain safe until the data sweep has completed."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    opaque = "legacy-opaque-value-that-must-not-be-served"

    # Recreate a pre-remediation row inside the fixture's rolled-back outer
    # transaction.  Production head rejects it; this preserves coverage for a
    # new API process briefly reading an old database during migration rollout.
    await session.execute(
        sa.text("ALTER TABLE job_env DROP CONSTRAINT ck_job_env_exact_selector")
    )
    session.add(JobEnv(job_id=job_id, name="LEGACY_SELECTOR", value=opaque))
    await session.flush()
    # The new process reads afresh; the suite's shared session must not serve
    # the job's env collection cached by the submit response.
    session.expire_all()

    read_back = await client.get(f"/jobs/{job_id}", headers=as_user("dev-contributor"))

    assert read_back.status_code == 200
    assert read_back.json()["env"] == {}
    assert read_back.json()["refused_env_names"] == ["LEGACY_SELECTOR"]
    assert read_back.json()["refused_env_count"] == 1
    assert opaque not in read_back.text


async def test_api_persistence_reaches_the_worker_jobspec(
    client, api_app, session, users, task, tmp_path
) -> None:
    """HTTP -> job_env rows -> worker boundary, before Harbor consumes it."""
    from datetime import UTC, datetime

    from ge_core.ports.runner import RunHandle, RunStatus
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    class CapturingRunner:
        def __init__(self) -> None:
            self.specs = []

        async def submit(self, spec):
            self.specs.append(spec)
            return RunHandle(
                job_id=spec.job_id,
                status=RunStatus.RUNNING,
                external_ref="captured",
                started_at=datetime.now(UTC),
            )

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": {
                "REWARDKIT_JUDGE": "codex",
                "REWARDKIT_MODEL": "gpt-5.6-sol",
                "CODEX_MODEL_EFFORT": "ultra",
            },
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    runner = CapturingRunner()
    services = replace(api_app.state.services, runner=runner)
    worker = JobService(
        lambda: session,
        services,
        WorkerSettings(max_attempts=1),
    )

    await launch_next(worker, session)

    assert runner.specs[0].extra_env == {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.6-sol",
        "CODEX_MODEL_EFFORT": "ultra",
    }


def test_openapi_selector_input_lists_only_complete_safe_variants(api_app) -> None:
    schemas = api_app.openapi()["components"]["schemas"]
    selector = schemas["JobEnvSelectors"]
    union_name = selector["$ref"].rsplit("/", 1)[-1]
    variants = {
        reference["$ref"].rsplit("/", 1)[-1]
        for reference in schemas[union_name]["anyOf"]
    }

    # Derived from the union itself rather than restated. This list already
    # existed in three places (the shared registry, the database CHECK, and the
    # request schema) and a fourth copy here is what turns "add a judge" into
    # four edits, three of which pass their own tests while the fourth 422s.
    # What this test is actually for is the `additionalProperties: false` line
    # below -- that every published variant is closed -- plus the guarantee
    # that the union is non-empty.
    import typing

    from ge_api.schemas import JobEnvSelectorVariant

    assert variants == {
        member.__name__ for member in typing.get_args(JobEnvSelectorVariant.__value__)
    }
    assert variants
    for name in variants:
        assert schemas[name]["additionalProperties"] is False

    read_schema = schemas["JobSubmissionRead"]
    assert read_schema["properties"]["task_id"]["anyOf"][0] == {
        "format": "uuid",
        "type": "string",
    }
    assert read_schema["properties"]["terminal_status"]["anyOf"][0] == {
        "type": "string"
    }
    assert read_schema["properties"]["terminalization_attempts"]["default"] == 0
    assert read_schema["properties"]["cancel_requested_at"]["anyOf"][0] == {
        "format": "date-time",
        "type": "string",
    }
    assert read_schema["properties"]["refused_env_names"]["items"] == {"type": "string"}
    assert read_schema["properties"]["refused_env_count"]["minimum"] == 0


@pytest.mark.parametrize(
    "env",
    [
        {"REWARDKIT_MODEL": "gpt-5.2"},
        {
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
    ],
)
async def test_model_selector_requires_codex_before_any_environment_is_persisted(
    client, api_app, session, users, task, tmp_path, env
) -> None:
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    count = sa.select(sa.func.count()).select_from(JobEnv)
    before = await session.scalar(count)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": env,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert "REWARDKIT_MODEL" in response.text
    assert all(value not in response.text for value in env.values())
    assert await session.scalar(count) == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REWARDKIT_MODEL", "ghp_" + "c" * 36),
        ("REWARDKIT_MODEL", "AKIAIOSFODNN7EXAMPLE"),
        ("REWARDKIT_MODEL", "Bearer " + "f" * 40),
        ("REWARDKIT_MODEL", _PRIVATE_KEY),
        ("REWARDKIT_MODEL", "opaque-renewable-material-4f72c9a8"),
        ("REWARDKIT_JUDGE", "anthropic/claude-sonnet-4-6"),
    ],
)
async def test_unapproved_selector_values_are_never_persisted(
    client, api_app, session, users, task, tmp_path, name, value
) -> None:
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {name: value},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert name in response.text
    assert value not in response.text
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobEnv).where(JobEnv.value == value)
        )
        == 0
    )


async def test_secret_named_environment_is_refused_without_echoing_its_value(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Intentional job_env is non-secret configuration, never a second vault."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    value = "short-opaque-password"
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {"AWS_SECRET_ACCESS_KEY": value},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert "AWS_SECRET_ACCESS_KEY" in response.text
    assert value not in response.text


@pytest.mark.parametrize("name", ["PATH", "PGPASSWORD", "HARMLESS_NAME"])
async def test_non_selector_environment_is_refused_at_submission(
    client, api_app, session, users, task, tmp_path, name
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    value = "opaque-value-that-does-not-look-like-a-token"

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {name: value},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert name in response.text
    assert value not in response.text


async def test_over_ceiling_is_refused_before_enqueue(
    client, api_app, session, users, task, tmp_path
) -> None:
    """`SpendRefused` reaches the caller, and nothing is enqueued.

    402 rather than 400: the request was well-formed and the caller was
    authorized. What was missing is budget, which is the one thing a client can
    act on.
    """
    _with_meter(api_app, tmp_path, max_job_usd=1.00)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 500.0},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 402, response.text
    assert response.json()["detail"] == (
        "estimated $500.00 exceeds the per-job ceiling of $1.00"
    )

    # The half that matters: a refusal that had enqueued would leave a job
    # somebody has to notice and cancel.
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 0


async def test_run_on_an_invisible_task_is_404(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Visibility decides, and it decides with the same 404 every other route
    gives -- so "does not exist" and "is not yours" stay indistinguishable."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-reviewer"),
    )
    assert response.status_code == 404, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 0


async def test_a_job_needs_at_least_one_agent(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Rejected by the schema, not by the service.

    `agents` is Harbor's fan-out dimension and an empty one asks for zero
    trials, which is a request nobody means to make. 422 is right: the body is
    malformed, unlike the 402 and 409 cases where it is not.
    """
    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": []},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 422, response.text


async def test_agent_retry_keeps_the_platform_gateway_route(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None and source.gateway_route is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retried.status_code == 202, retried.text
    route = await session.get(JobGatewayRoute, UUID(retried.json()["job_id"]))
    assert route is not None
    assert route.gateway_id == source.gateway_route.gateway_id
    assert route.model == source.gateway_route.model
    assert route.judge_model is None
    assert route.protocol == source.gateway_route.protocol
    assert route.key_alias == f"ge-job-{route.job_id}"
    assert route.secret_ref == lifecycle.secret_ref(route.job_id)
    assert route.token_id is None


@pytest.mark.parametrize("override", [False, True])
async def test_agent_retry_keeps_a_credential_backed_judge_on_a_gateway_run(
    client, api_app, session, task, tmp_path, override: bool
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    headers = as_user("dev-contributor")

    async def judge_credential(label: str) -> str:
        created = await client.post(
            "/settings/credentials",
            json={
                "provider": "openrouter",
                "kind": "api_key",
                "label": label,
                "secret": f"sk-or-v1-{label}-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        return created.json()["credential_id"]

    first = await judge_credential("judge_one")
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "judge_credential_id": first,
        },
        headers=headers,
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None and source.gateway_route is not None
    assert source.credential_for(CredentialRole.JUDGE) == UUID(first)
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    expected = await judge_credential("judge_two") if override else first
    body = {"judge_credential_id": expected} if override else {}
    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", json=body, headers=headers
    )
    assert retried.status_code == 202, retried.text
    replacement = await session.get(JobSubmission, UUID(retried.json()["job_id"]))
    assert replacement is not None
    assert replacement.credential_for(CredentialRole.JUDGE) == UUID(expected)
    assert replacement.credential_for(CredentialRole.AGENT) is None
    assert replacement.gateway_route is not None
    assert replacement.gateway_route.model == source.gateway_route.model


async def test_agent_retry_keeps_a_google_judge_key_on_a_gateway_run(
    client, api_app, session, task, tmp_path
) -> None:
    """A gateway run takes a Google judge key at submit and keeps it on retry while
    the run names no judge selector."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    headers = as_user("dev-contributor")
    judge = await _google_key(client, "gemini")
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "judge_credential_id": judge,
        },
        headers=headers,
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None and source.gateway_route is not None
    assert source.credential_for(CredentialRole.JUDGE) == UUID(judge)
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    retried = await client.post(f"/jobs/{source.job_id}/retry-agent", headers=headers)

    assert retried.status_code == 202, retried.text
    replacement = await session.get(JobSubmission, UUID(retried.json()["job_id"]))
    assert replacement is not None
    assert replacement.credential_for(CredentialRole.JUDGE) == UUID(judge)


async def test_agent_retry_refuses_when_the_gateway_route_cannot_be_rebuilt(
    client, api_app, session, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=None
    )

    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert refused.status_code == 409, refused.text
    assert "gateway route is unavailable" in refused.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source.job_id)
        )
        == 0
    )


async def test_grading_retry_keeps_the_platform_gateway_route(
    client, api_app, session, users, task, tmp_path
) -> None:
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="gateway-judge"
    )
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    source.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{source.job_id}",
        model="openrouter/openai/gpt-4.1",
        judge_model=None,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(source.job_id),
    )
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    route = await session.get(JobGatewayRoute, UUID(response.json()["job_id"]))
    assert route is not None
    assert route.judge_model is None
    assert route.model == "openrouter/openai/gpt-4.1"
    assert route.key_alias == f"ge-job-{route.job_id}"
    assert route.secret_ref == lifecycle.secret_ref(route.job_id)


async def test_a_credentialed_judge_regrades_a_self_hosted_run_without_its_model(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A credentialed judge cloned the self-hosted agent's route, so a stale endpoint
    refused the regrade though grading never calls the agent's model."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="self-hosted-agent"
    )
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    # No endpoint serves this alias any more: re-admitting it would refuse.
    source.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{source.job_id}",
        model="sh-1a2b3c4d-nemotron",
        judge_model=None,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(source.job_id),
    )
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    assert await session.get(JobGatewayRoute, UUID(response.json()["job_id"])) is None


async def test_a_credentialed_judge_regrades_a_hosted_run_without_its_gateway(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A judge credential replaces the verifier's gateway env, so a
    kept codex judge needs no clone of the hosted agent route, nor a gateway."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="hosted-agent-codex-judge"
    )
    lifecycle = _RecordingGatewayRouteLifecycle()
    source.env = [JobEnv(name="REWARDKIT_JUDGE", value="codex")]
    source.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{source.job_id}",
        model="openrouter/openai/gpt-4.1",
        judge_model=None,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(source.job_id),
    )
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=None
    )
    credential = await _openai_key(client)

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"judge_credential_id": credential},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert await session.get(JobGatewayRoute, UUID(response.json()["job_id"])) is None


@pytest.mark.parametrize(
    ("link", "target"),
    [
        # PinchBench codebase-navigation: `npm install` leaves node_modules/.bin links.
        ("node_modules/.bin/_mocha", "../mocha/bin/_mocha"),
        ("host", "/etc"),
    ],
)
async def test_a_workspace_holding_a_link_ships_and_its_regrade_rebuilds_it(
    client, api_app, session, users, task, tmp_path, link, target
) -> None:
    """An in-tree file link ships as a link and any other link is left out, so the
    run keeps its tree and the rebuilt trial re-hashes to its digest."""
    source, trial, job_dir = await _shipped_grading_source(
        client, api_app, session, task, tmp_path, suffix="workspace-link"
    )
    workspace = job_dir / "jobs" / str(source.job_id) / trial.trial_name / "artifacts"
    (workspace / "node_modules" / "mocha" / "bin").mkdir(parents=True)
    (workspace / "node_modules" / "mocha" / "bin" / "_mocha").write_text("#!/bin/sh\n")
    (workspace / link).parent.mkdir(parents=True, exist_ok=True)
    (workspace / link).symlink_to(target)
    storage = api_app.state.services.storage
    shipped = await ship_run_folder(source, storage)
    assert shipped is not None
    record_shipped(source, shipped)
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    retry = await session.get(JobSubmission, response.json()["job_id"])
    assert retry is not None
    shutil.rmtree(job_dir)
    await prepare_grading_retry(
        session,
        retry,
        bundle_root=api_app.state.services.settings.bundle_root,
        storage=storage,
    )

    path = retry.harbor_job_config["source_jobs"][0]["path"]
    rebuilt = (Path(path) / trial.trial_name).resolve() / "artifacts" / link
    if target.startswith("/"):
        assert not rebuilt.is_symlink()
        assert not rebuilt.exists()
    else:
        assert os.readlink(rebuilt) == target
        assert rebuilt.read_text() == "#!/bin/sh\n"


async def test_qwen_coder_submission_validates_against_the_live_openai_catalog(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """Devin, PR 262: `qwen-coder` has no harness row; its models must be checked
    against the `openai` credential-path row, not refused for lack of a source."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    fake_catalogs(openai=["gpt-5.4"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "qwen_api",
            "secret": "sk-proj-" + "Q4mZ7pL" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["qwen-coder"],
            "credential_id": credential_id,
            "models": ["openai/gpt-5.4"],
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text

    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["qwen-coder"],
            "credential_id": credential_id,
            "models": ["openai/gpt-5.4-mini"],
        },
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "openai/gpt-5.4-mini" in refused.json()["detail"]


async def test_every_agent_in_a_run_must_admit_every_requested_model(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """Devin, PR 262: a union across agents let codex's catalog vouch for
    qwen-coder's model and vice versa; each agent is checked on its own."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    fake_catalogs(openai=["gpt-5.4"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "mixed_run",
            "secret": "sk-proj-" + "Q4mZ7pL" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    await _listed_codex(session, credential_id, slugs=["gpt-5.4-mini"])

    for model, blamed in (
        ("openai/gpt-5.4", "codex"),
        ("openai/gpt-5.4-mini", "qwen-coder"),
    ):
        response = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "agents": ["codex", "qwen-coder"],
                "credential_id": credential_id,
                "models": [model],
            },
            headers=as_user("dev-contributor"),
        )
        assert response.status_code == 409, response.text
        assert f"with agent {blamed}" in response.json()["detail"]


async def test_a_static_list_cannot_readmit_a_model_the_live_catalog_dropped(
    client, api_app, session, task, tmp_path
) -> None:
    """Devin, PR 262: the live catalog is authoritative; a legacy static entry
    only applies when no provider row serves the agent."""
    from ge_api.settings import CredentialModelCatalog
    from ge_core.models.credential import CredentialKind, CredentialProvider

    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "legacy_list",
            "secret": "sk-proj-" + "R6mV3xQ" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    await _listed_codex(
        session, created.json()["credential_id"], slugs=["gpt-5.4-mini"]
    )
    submit = {
        "meter": api_app.state.services.meter,
        "model_catalogs": [
            CredentialModelCatalog(
                provider=CredentialProvider.OPENAI,
                kind=CredentialKind.API_KEY,
                choices=["openai/gpt-5.4"],
            )
        ],
        "catalogs": _catalog_service(),
        "agents": ["codex"],
        "credential_id": UUID(created.json()["credential_id"]),
        "submitted_by": "dev-contributor",
    }

    with pytest.raises(JobSubmissionRefused, match="not allowed"):
        await submit_task_job(
            session,
            task,
            models=["openai/gpt-5.4"],
            **submit,
            may_spend_owner_keys=False,
        )


async def test_submit_task_job_holds_a_pending_image_publish(
    api_app, session, task, tmp_path
) -> None:
    """422: a held submission is queued (not failed), waiting on its publish,
    with the workflow id echoed in `last_error`."""
    from ge_core.ports.runner import RunStatus

    job = await submit_task_job(
        session,
        task,
        meter=api_app.state.services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="gcpbatch",
        environment_kwargs={"project_id": "p", "region": "r"},
        image_publish_workflow_id="dataset-images/plain/example",
        may_spend_owner_keys=False,
    )

    assert job.status is RunStatus.PENDING
    assert job.last_error == "waiting for image publish dataset-images/plain/example"
    assert job.wait_reason == "image_publish"


async def test_a_replay_during_an_image_publish_hold_returns_the_held_job(
    api_app, session, task
) -> None:
    """The held job stores only the images frozen at submit, so a replay whose images
    now resolve in full is the same request, not an incompatible sandbox."""
    frozen = "docker.io/acme/env@sha256:" + "e" * 64
    published = "us-east1-docker.pkg.dev/p/ge/x@sha256:" + "a" * 64
    submit = dict(
        meter=api_app.state.services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="docker",
    )
    held = await submit_task_job(
        session,
        task,
        environment_kwargs={"images": {frozen: frozen}},
        image_publish_workflow_id="dataset-images/plain/example",
        **submit,
        may_spend_owner_keys=False,
    )

    replay = await submit_task_job(
        session,
        task,
        environment_kwargs={"images": {frozen: frozen, "x:1": published}},
        **submit,
        may_spend_owner_keys=False,
    )

    assert replay.job_id == held.job_id


async def test_a_replay_during_a_hold_cannot_change_a_frozen_digest(
    api_app, session, task
) -> None:
    """Only image references the held job lacks may be added; a changed digest it
    already froze is a different sandbox."""
    from ge_api.services.jobs import JobSubmissionRefused

    frozen = "docker.io/acme/env@sha256:" + "e" * 64
    other = "docker.io/acme/env@sha256:" + "f" * 64
    submit = dict(
        meter=api_app.state.services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="docker",
    )
    await submit_task_job(
        session,
        task,
        environment_kwargs={"images": {frozen: frozen}},
        image_publish_workflow_id="dataset-images/plain/example",
        **submit,
        may_spend_owner_keys=False,
    )

    with pytest.raises(JobSubmissionRefused, match="sandbox"):
        await submit_task_job(
            session,
            task,
            environment_kwargs={"images": {frozen: other}},
            **submit,
            may_spend_owner_keys=False,
        )


async def test_a_gcpbatch_job_keeps_its_tasks_declared_gpus(
    api_app, session, task
) -> None:
    """The runner reads the GPUs back from the row; dropping them would place
    a GPU task on a CPU shape."""
    gpus = {"agent": {"count": 1, "types": ["T4", "L4"]}}
    job = await submit_task_job(
        session,
        task,
        meter=api_app.state.services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="gcpbatch",
        environment_kwargs={"project_id": "p", "region": "r", "gpus": gpus},
        may_spend_owner_keys=False,
    )

    assert JobSandboxGpu.kwarg(job.sandbox_gpus) == gpus
    assert job.environment_kwargs["gpus"] == gpus
    # A replayed submission compares what the row stores, GPUs included.
    from ge_api.services.jobs import stored_sandbox_kwargs

    stored = stored_sandbox_kwargs("gcpbatch", {"project_id": "p", "gpus": gpus})
    assert stored["gpus"] == gpus


async def test_a_submitted_job_is_stamped_with_this_stacks_deployment(
    api_app, session, task, monkeypatch
) -> None:
    """The stack that accepted a job owns it; its dispatcher is the one
    that starts it, whichever stacks share the database."""
    from ge_core.config import get_settings

    monkeypatch.setenv("GE_DEPLOYMENT_NAME", "local-djb")
    get_settings.cache_clear()

    job = await submit_task_job(
        session,
        task,
        meter=api_app.state.services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await session.flush()

    stored = await session.scalar(
        sa.select(JobSubmission.deployment).where(JobSubmission.job_id == job.job_id)
    )
    assert stored == "local-djb"


async def test_submit_task_job_without_a_pending_publish_is_not_held(
    api_app, session, task, tmp_path
) -> None:
    """An ordinary submission is not held."""
    job = await submit_task_job(
        session,
        task,
        meter=api_app.state.services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )

    assert job.wait_reason is None
    assert job.last_error is None


async def test_explicit_api_key_launch_enumerates_with_the_selected_key(
    client, api_app, session, task, tmp_path
) -> None:
    """Codex P1, PR 262: with two runnable keys and no platform key, the key the
    job selected is the enumeration key, not the user's default."""
    from ge_api.deps import get_model_catalogs
    from ge_core.adapters.model_catalogs import build_model_catalog_service
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

    _with_meter(api_app, tmp_path, max_job_usd=None)
    seen: list[str] = []
    row = MODEL_PROVIDERS["openai"]

    class _Recording:
        def __init__(self, provider, secret_store, *, refresh_seconds, platform_key):
            del provider, secret_store, refresh_seconds, platform_key

        async def list_models(self, credential, freshness) -> ModelCatalog:
            del freshness
            seen.append(str(credential.credential_id) if credential else "none")
            return ModelCatalog(
                provider=row.credential_provider,
                credential_id=None,
                endpoint="fake",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="gpt-5.4",
                        harbor_model_name="openai/gpt-5.4",
                        display_name="gpt-5.4",
                    ),
                ),
                observed_at=None,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    service = build_model_catalog_service(
        object(), secret_store=object(), http_adapters={"openai": _Recording}
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        ids = []
        for n in (1, 2):
            created = await client.post(
                "/settings/credentials",
                json={
                    "provider": "openai",
                    "kind": "api_key",
                    "label": f"key_{n}",
                    "secret": "sk-proj-" + f"K{n}mZ7pL" * 7,
                },
                headers=as_user("dev-contributor"),
            )
            assert created.status_code == 201, created.text
            ids.append(created.json()["credential_id"])
        response = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "agents": ["qwen-coder"],
                "credential_id": ids[1],
                "models": ["openai/gpt-5.4"],
            },
            headers=as_user("dev-contributor"),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 202, response.text
    assert seen == [ids[1]]


async def test_a_credentialless_agent_does_not_inherit_its_siblings_catalog(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """Codex P1, PR 262: `nop` consumes no model, so it must not be required to
    admit codex's explicit model through the direct OpenAI row."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    del fake_catalogs  # codex lists are seeded rows
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex_with_nop",
            "secret": "sk-proj-" + "Q4mZ7pL" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    await _listed_codex(
        session, created.json()["credential_id"], slugs=["gpt-5.4-mini"]
    )
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex", "nop"],
            "credential_id": created.json()["credential_id"],
            "models": ["openai/gpt-5.4-mini"],
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text


_ANTHROPIC_UNSCOPED_KEY_REFUSAL = (
    b'{"type":"error","error":{"type":"invalid_request_error","message":"This API '
    b"key is not scoped to a workspace, so this request must include the "
    b'anthropic-workspace-id header with the ID of the workspace."}}'
)


def _anthropic_catalog_by_kind(request: httpx.Request) -> httpx.Response:
    """Anthropic's answers as recorded 2026-09-27: an organization-level key is
    refused with 400, and an OAuth subscription token lists its models."""
    if "x-api-key" in request.headers:
        return httpx.Response(400, content=_ANTHROPIC_UNSCOPED_KEY_REFUSAL)
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "type": "model",
                    "id": "claude-sonnet-5",
                    "display_name": "Claude Sonnet 5",
                    "created_at": "2026-08-01T00:00:00Z",
                }
            ],
            "has_more": False,
            "first_id": "claude-sonnet-5",
            "last_id": "claude-sonnet-5",
        },
    )


async def test_a_job_whose_publish_started_is_held_not_refused(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """422 router wiring: `ImagePublishPending` from the pre-flight becomes a
    held PENDING row. Red before: it subclasses the refusal and surfaced as 409."""
    from ge_api.services.sandbox import ImagePublishPending

    _with_meter(api_app, tmp_path, max_job_usd=None)

    async def pending(*_a, **_k):
        raise ImagePublishPending(
            dataset="example",
            workflow_id="dataset-images/plain/example",
            run_id="run-7",
            environment_kwargs={"project_id": "p", "region": "r"},
        )

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", pending)
    monkeypatch.setattr("ge_api.routers.jobs.remote_lane_reasons", _lane_ready)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "sandbox": {"provider": "gcpbatch", "project_id": "p", "region": "r"},
        },
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.status is RunStatus.PENDING
    assert job.environment == "gcpbatch"
    assert job.environment_kwargs == {"project_id": "p", "region": "r"}
    assert job.wait_reason == "image_publish"
    assert job.last_error == "waiting for image publish dataset-images/plain/example"


async def test_a_docker_job_whose_publish_started_is_held_on_the_docker_lane(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """The held row keeps the lane and the images the pending exception carries."""
    from ge_api.services.sandbox import ImagePublishPending

    _with_meter(api_app, tmp_path, max_job_usd=None)
    frozen = "docker.io/acme/env@sha256:" + "e" * 64

    async def pending(*_a, **_k):
        raise ImagePublishPending(
            dataset="example",
            workflow_id="dataset-images/plain/example",
            run_id="run-7",
            environment_kwargs={"images": {frozen: frozen}},
            environment="docker",
        )

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", pending)
    monkeypatch.setattr("ge_api.routers.jobs.remote_lane_reasons", _lane_ready)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "sandbox": {"provider": "docker"},
        },
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.environment == "docker"
    assert job.environment_kwargs == {"images": {frozen: frozen}}
    assert job.wait_reason == "image_publish"


async def test_a_cheaperinference_regrade_refusal_names_its_own_provider(
    client, api_app, session, users, task, tmp_path
) -> None:
    """CodeRabbit outside-diff on PR 431: the regrade refusal said
    "self-hosted" for every gateway-routed judge, CheaperInference included."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source_dir = tmp_path / "grading-source-ci-judge"
    trial_name = "widget__ci-judge"
    trial_dir = local_trial_dir(source_dir, source, trial_name)
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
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
        credential_source=CredentialSource.UNKNOWN,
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
        headers=as_user("dev-contributor"),
    )
    assert stored.status_code == 201, stored.text

    refused = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"judge_credential_id": stored.json()["credential_id"]},
        headers=as_user("dev-contributor"),
    )

    assert refused.status_code == 409, refused.text
    assert "cannot be combined with a judge credential" in refused.text
    assert "cheaperinference" in refused.text
    assert "self-hosted" not in refused.text


async def test_a_single_job_freezes_the_newest_harness_release(
    client, api_app, session, users, task, tmp_path
) -> None:
    from dataclasses import replace as _replace

    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    now = datetime.now(UTC)
    for version, days_old in (("0.156.1", 1), ("0.155.0", 6)):
        session.add(
            HarnessReleaseRow(
                harness="codex",
                version=version,
                published_at=now - timedelta(days=days_old),
                source="npm",
                first_seen_at=now,
                last_seen_at=now,
            )
        )
    await session.flush()
    services = api_app.state.services
    api_app.state.services = _replace(
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )

    newest = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["codex"]},
        headers=as_user("dev-contributor"),
    )
    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "harness_versions": {"codex": "9.9.9"},
        },
        headers=as_user("dev-contributor"),
    )

    assert newest.status_code == 202, newest.text
    job = await session.get(JobSubmission, newest.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.156.1"}
    assert refused.status_code == 409, refused.text
    assert "not a cataloged codex release" in refused.text


async def test_an_agy_job_carries_its_release_digests_or_is_refused(
    client, api_app, session, users, task
) -> None:
    """Harbor's agy installer checks the pinned download against these digests."""
    from dataclasses import replace as _replace

    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    x64 = "sha256:074ff4f732a750ad727aeed5fc82ed34b1fb72fda2a6ceba6c8e652ffd0a94b0"
    arm = "sha256:789420d2937393498eb158c4af8321d78c387e31c861db0c79627879509aa8a8"
    now = datetime.now(UTC)
    # The artifact shape adapters/github_releases._artifact records.
    recorded = {
        "url": "https://github.com/google-antigravity/antigravity-cli/releases/"
        "download/1.1.28/agy_cli_linux_x64.tar.gz",
        "digest": x64,
        "member": "antigravity",
        "platform_digests": {"linux_x64": x64, "linux_arm64": arm},
    }
    for version, days_old, artifact in (("1.1.28", 1, recorded), ("1.0.4", 30, None)):
        session.add(
            HarnessReleaseRow(
                harness="antigravity-cli",
                version=version,
                published_at=now - timedelta(days=days_old),
                source="github",
                first_seen_at=now,
                last_seen_at=now,
                artifact=artifact,
            )
        )
    await session.flush()
    services = api_app.state.services
    api_app.state.services = _replace(
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )

    newest = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["antigravity-cli"]},
        headers=as_user("dev-contributor"),
    )
    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["antigravity-cli"],
            "harness_versions": {"antigravity-cli": "1.0.4"},
        },
        headers=as_user("dev-contributor"),
    )

    assert newest.status_code == 202, newest.text
    job = await session.get(JobSubmission, newest.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"][0]["kwargs"] == {
        "version": "1.1.28",
        "version_digests": f"linux_arm64={arm},linux_x64={x64}",
    }
    assert refused.status_code == 409, refused.text
    assert "no recorded release digests" in refused.text


async def test_a_refused_version_pick_never_resolves_the_sandbox(
    client, session, users, task, monkeypatch
) -> None:
    """Codex, PR 490: a request that must be refused starts no image publish."""
    calls: list[object] = []

    async def resolve(*args, **kwargs):
        calls.append(args)
        raise AssertionError("resolve_sandbox ran before the pick was refused")

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", resolve)

    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "harness_versions": {"codex": "0.156.1"},
        },
        headers=as_user("dev-contributor"),
    )

    assert refused.status_code == 409, refused.text
    assert "not enabled" in refused.text
    assert calls == []


async def test_an_active_job_replays_its_frozen_default_after_a_newer_release(
    client, api_app, session, users, task
) -> None:
    """Codex, PR 490: an omitted pick replays the active job's release."""
    from dataclasses import replace as _replace

    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    now = datetime.now(UTC)

    def release(version: str, days_old: int) -> HarnessReleaseRow:
        return HarnessReleaseRow(
            harness="codex",
            version=version,
            published_at=now - timedelta(days=days_old),
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
        )

    session.add(release("0.156.1", 1))
    await session.flush()
    services = api_app.state.services
    api_app.state.services = _replace(
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )
    request = {"task_id": str(task.task_id), "agents": ["codex"]}

    first = await client.post("/jobs", json=request, headers=as_user("dev-contributor"))
    session.add(release("0.157.0", 0))
    await session.flush()
    replay = await client.post(
        "/jobs", json=request, headers=as_user("dev-contributor")
    )
    changed = await client.post(
        "/jobs",
        json={**request, "harness_versions": {"codex": "0.157.0"}},
        headers=as_user("dev-contributor"),
    )

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]
    assert changed.status_code == 409, changed.text


#: The estate a GCP Batch admission names, as `resolve_sandbox` returns it.
_BATCH_KWARGS = {
    "project_id": "general-envs-poc-20260824",
    "region": "us-east1",
    "machine_type": "e2-standard-4",
    "disk_gb": 100,
}


async def _lane_ready(*_args, **_kwargs) -> list[str]:
    """A lane whose readiness has no refusal: for tests about other refusals."""
    return []


@pytest.mark.parametrize(
    ("allowed", "lane", "accepted"),
    [
        (frozenset({"gcpbatch"}), "docker", False),
        (frozenset({"gcpbatch"}), "gcpbatch", True),
        (None, "docker", True),
        (None, "gcpbatch", True),
    ],
)
async def test_the_lane_allowlist_refuses_a_job_on_any_other_lane(
    client,
    api_app,
    session,
    users,
    task,
    tmp_path,
    monkeypatch,
    allowed,
    lane,
    accepted,
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    services = api_app.state.services
    runner = services.settings.runner.model_copy(update={"allowed_lanes": allowed})
    api_app.state.services = replace(
        services, settings=services.settings.model_copy(update={"runner": runner})
    )
    kwargs = {"project_id": "p", "region": "r"} if lane == "gcpbatch" else {}

    async def resolved(*_a, **_k):
        return lane, kwargs

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", resolved)
    monkeypatch.setattr("ge_api.routers.jobs.remote_lane_reasons", _lane_ready)
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 0.0},
        headers=as_user("dev-admin"),
    )

    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    if accepted:
        assert response.status_code == 202, response.text
        assert after == before + 1
    else:
        assert response.status_code == 409
        assert response.json()["detail"] == (
            "this deployment launches trials only on gcpbatch, not docker"
        )
        assert after == before


@pytest.mark.parametrize("local_oidc", [False, True])
async def test_a_non_owner_cannot_regrade_onto_a_platform_billed_judge(
    client, api_app, session, users, task, tmp_path, local_oidc
) -> None:
    """Review of the invite-friends branch (P1): the judge switch minted a
    platform-funded route with no owner check, bypassing the picker's gate."""
    _, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="hosted-judge-switch"
    )
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _hosted(api_app)
    if local_oidc:
        _local_oidc(api_app)
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"}},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == OWNER_KEYS_SPEND_REFUSAL
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


@pytest.mark.parametrize("local_oidc", [False, True])
async def test_a_non_owner_cannot_regrade_keeping_a_platform_billed_judge(
    client, api_app, session, users, task, tmp_path, local_oidc
) -> None:
    """A kept billed judge takes `_regrade_source_judge_route`, which
    needs the same owner check as a switch to one."""
    from ge_api.db.tables import JobEnv

    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="hosted-judge-kept"
    )
    lifecycle = _RecordingGatewayRouteLifecycle()
    api_app.state.services = replace(
        api_app.state.services, gateway_route_lifecycle=lifecycle
    )
    source.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="openai/cheaperinference/glm-5.3-flash")
    ]
    source.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{source.job_id}",
        model="cheaperinference/glm-5.3-flash",
        judge_model="cheaperinference/glm-5.3-flash",
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(source.job_id),
    )
    await session.flush()
    _hosted(api_app)
    if local_oidc:
        _local_oidc(api_app)
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == OWNER_KEYS_SPEND_REFUSAL
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


@pytest.mark.parametrize("local_oidc", [False, True])
async def test_a_non_owner_cannot_retry_an_owner_keys_agent_attempt(
    client, api_app, session, task, tmp_path, local_oidc
) -> None:
    """Review P1, second path: an agent retry clones the source's platform route."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None and source.gateway_route is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    _hosted(api_app)
    if local_oidc:
        _local_oidc(api_app)

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"] == OWNER_KEYS_SPEND_REFUSAL


async def test_a_regrade_of_a_docker_trial_is_refused_off_the_allowed_lanes(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Review P2: retries cloned the source's lane past the hosted allowlist."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="lane-regrade"
    )
    assert source.environment == "docker"
    allow_only_lanes(api_app, "gcpbatch")

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user("dev-contributor")
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )


async def test_an_agent_retry_of_a_docker_job_is_refused_off_the_allowed_lanes(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None and source.environment == "docker"
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    allow_only_lanes(api_app, "gcpbatch")

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )


async def test_an_agent_retry_keeps_its_sources_deployment(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A hosted job retried through another stack stays the hosted stack's."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.deployment = "prod"
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None and replacement.deployment == "prod"


async def test_an_agent_retry_keeps_grading_in_place(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A retry of a job graded in place must grade in place too; without the flag
    its agent phase would disable the verifier and a grader would try a regrade."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.sandbox_graded_in_place = True
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None and replacement.sandbox_graded_in_place


async def test_a_grading_retry_keeps_its_sources_deployment(
    client, api_app, session, users, task, tmp_path
) -> None:
    source, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="deployment"
    )
    trial.artifacts_digest = tree_digest(trial_dir)
    source.deployment = "prod"
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    replacement = await session.get(JobSubmission, response.json()["job_id"])
    assert replacement is not None and replacement.deployment == "prod"


# -- each sign-in's own stored list (plan U7, KTD2) ---------------------------
# Admission once listed with whichever credential the roster preferred (PRs
# 262/264/391); each sign-in now has its own list, read at the launch's version.

_SIGN_INS = {
    ("anthropic", "api_key"): "sk-ant-api03-" + "Q4mZ7pLx" * 8,
    ("anthropic", "oauth_subscription"): "sk-ant-oat01-" + "A9x_Kd3" * 8,
    ("openai", "api_key"): "sk-proj-" + "S1bL1ngK" * 6,
    ("openai", "oauth_subscription"): json.dumps(
        {
            "tokens": {
                "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                "refresh_token": "rt_" + "S1bL1ng" * 6,
            }
        }
    ),
}


async def _register_sign_in(
    client, provider: str, kind: str, label: str, n: int = 0
) -> str:
    """Register one sign-in through Settings; `n` makes its secret distinct."""
    secret = _SIGN_INS[(provider, kind)]
    if n:
        secret = secret.replace("S1bL1ng", f"S{n}bL1ng").replace("A9x_", f"A{n}x_")
        secret = secret.replace("Q4mZ7pLx", f"Q{n}mZ7pLx")
    created = await client.post(
        "/settings/credentials",
        json={"provider": provider, "kind": kind, "label": label, "secret": secret},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


async def _listed(session, credential_id, *, harness: str, slugs: list) -> None:
    """The list the main VM recorded for this sign-in (Claude's is unversioned)."""
    from ge_api.testing import seed_cli_listing

    credential = await session.get(UserCredential, UUID(str(credential_id)))
    version = "*" if harness == "claude-code" else "0.159.3"
    await seed_cli_listing(
        session, credential, harness=harness, version=version, slugs=slugs
    )


async def _launch(client, task, credential_id, *, agent: str, model: str):
    """POST one job for `agent` and `model` on the given sign-in."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": [agent],
            "credential_id": str(credential_id),
            "models": [model],
            **(
                {"agent_options": {"reasoning_effort": "high"}}
                if agent == "claude-code"
                else {}
            ),
        },
        headers=as_user("dev-contributor"),
    )


@pytest.mark.parametrize(
    ("agent", "provider", "sibling_kind", "launcher_kind", "prefix"),
    [
        ("claude-code", "anthropic", "api_key", "oauth_subscription", "anthropic"),
        (
            "claude-code",
            "anthropic",
            "oauth_subscription",
            "oauth_subscription",
            "anthropic",
        ),
        ("codex", "openai", "api_key", "oauth_subscription", "openai"),
        ("codex", "openai", "oauth_subscription", "api_key", "openai"),
    ],
)
async def test_a_launch_is_admitted_only_by_its_own_sign_ins_list(
    client,
    api_app,
    session,
    task,
    tmp_path,
    agent,
    provider,
    sibling_kind,
    launcher_kind,
    prefix,
) -> None:
    """Admission reads the launching sign-in's stored list, never a sibling's."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    sibling = await _register_sign_in(client, provider, sibling_kind, "sibling", n=1)
    launcher = await _register_sign_in(client, provider, launcher_kind, "launcher", n=2)
    await _listed(session, sibling, harness=agent, slugs=["only-the-sibling-lists"])
    await _listed(session, launcher, harness=agent, slugs=["the-launcher-lists"])

    borrowed = await _launch(
        client, task, launcher, agent=agent, model=f"{prefix}/only-the-sibling-lists"
    )
    own = await _launch(
        client, task, launcher, agent=agent, model=f"{prefix}/the-launcher-lists"
    )

    assert borrowed.status_code == 409, borrowed.text
    assert "not allowed" in borrowed.json()["detail"]
    assert f"{prefix}/only-the-sibling-lists" in borrowed.json()["detail"]
    assert own.status_code == 202, own.text


@pytest.mark.parametrize(
    ("agent", "provider", "model"),
    [
        ("claude-code", "anthropic", "claude-sonnet-5"),
        ("codex", "openai", "gpt-5.4-mini"),
    ],
)
async def test_a_native_api_key_launch_stays_native_with_own_key_routing_on(
    client, api_app, session, task, tmp_path, agent, provider, model
) -> None:
    """Review of the own-key branch (P1): with the switch on, a harness that takes
    its provider's key itself must not be frozen onto an own-key gateway route."""
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.models.model_providers import MODEL_PROVIDERS

    _with_meter(api_app, tmp_path, max_job_usd=None)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness=agent)
    # Production always serves catalogs; the own-key intent is skipped without them.
    api_app.state.model_catalogs = ModelCatalogService({}, MODEL_PROVIDERS)
    launcher = await _register_sign_in(client, provider, "api_key", "own_key")
    await _listed(session, launcher, harness=agent, slugs=[model])

    # A run group sends one gateway choice for every child, native ones included.
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": [agent],
            "credential_id": str(launcher),
            "models": [f"{provider}/{model}"],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    # Main's answer for a native key sent to the gateway, never an own-key route.
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "platform gateway routing cannot be combined with another agent key"
    )
    assert (await session.execute(sa.select(JobGatewayRoute))).first() is None


async def test_a_siblings_failed_listing_never_hides_the_launchers_list(
    client, api_app, session, task, tmp_path
) -> None:
    """A sibling sign-in's failed listing leaves the launcher's own list admitting."""
    from ge_api.testing import seed_cli_listing

    _with_meter(api_app, tmp_path, max_job_usd=None)
    refused = await _register_sign_in(
        client, "anthropic", "api_key", "unscoped_org_key"
    )
    launcher = await _register_sign_in(client, "anthropic", "oauth_subscription", "sub")
    await seed_cli_listing(
        session,
        refused,
        harness="claude-code",
        version="*",
        slugs=[],
        reason="credential_unusable",
    )
    await _listed(session, launcher, harness="claude-code", slugs=["claude-sonnet-5"])

    response = await _launch(
        client, task, launcher, agent="claude-code", model="anthropic/claude-sonnet-5"
    )

    assert response.status_code == 202, response.text


async def test_a_launch_whose_own_listing_failed_is_refused_by_name(
    client, api_app, session, task, tmp_path
) -> None:
    """A failed own listing refuses the launch naming the CLI, release and sign-in."""
    from ge_api.testing import seed_cli_listing

    _with_meter(api_app, tmp_path, max_job_usd=None)
    launcher = await _register_sign_in(
        client, "openai", "oauth_subscription", "main_sub"
    )
    await _listed(session, launcher, harness="codex", slugs=["gpt-5.4-mini"])
    await seed_cli_listing(
        session,
        launcher,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="credential_unusable",
    )

    response = await _launch(
        client, task, launcher, agent="codex", model="openai/gpt-5.4-mini"
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "codex 0.159.3" in detail and "'main_sub'" in detail
    assert "credential_unusable" in detail


#: agy's token-file shape, stored verbatim by the vault; values are fake.
_AGY_SIGN_IN = json.dumps(
    {
        "token": {
            "access_token": "fake-access",
            "token_type": "Bearer",
            "refresh_token": "fake-refresh",
            "expiry": "2026-09-30T20:00:00Z",
        },
        "auth_method": "fake",
        "id_token": "fake.id.token",
    }
)


async def _agy_sign_in_listing(client, session) -> str:
    """An Antigravity sign-in whose stored list holds one folded base and a Claude
    slug, as `parse_tab_separated` records them (2026-10-02)."""
    from ge_api.testing import seed_cli_listing

    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "antigravity",
            "kind": "oauth_subscription",
            "label": "agy",
            "secret": _AGY_SIGN_IN,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="antigravity-cli",
        version="1.2.14",
        slugs=[("gemini-3.8-flash", ["high", "medium", "low"]), "claude-sonnet-4-6"],
    )
    return credential_id


async def _launch_agy(client, task, credential_id, model: str, **body):
    """POST one agy job for `model` on the given sign-in."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["antigravity-cli"],
            "credential_id": credential_id,
            "models": [model],
            **body,
        },
        headers=as_user("dev-contributor"),
    )


async def test_an_agy_base_launches_with_its_tier_as_effort(
    client, api_app, session, task, tmp_path
) -> None:
    """Probe 2026-10-02: `--model gemini-3.8-flash --effort high`, priced by base."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    credential_id = await _agy_sign_in_listing(client, session)

    bare = await _launch_agy(
        client, task, credential_id, "antigravity/gemini-3.8-flash"
    )
    tiered = await _launch_agy(
        client,
        task,
        credential_id,
        "antigravity/gemini-3.8-flash",
        agent_options={"reasoning_effort": "high"},
    )

    assert bare.status_code == 409, bare.text
    assert "reasoning effort" in bare.json()["detail"]
    assert tiered.status_code == 202, tiered.text
    job = await session.get(JobSubmission, tiered.json()["job_id"])
    assert job is not None
    agent = job.harbor_job_config["agents"][0]
    assert agent["model_name"] == "antigravity/gemini-3.8-flash"
    assert agent["kwargs"]["reasoning_effort"] == "high"


async def test_a_multi_model_agy_job_names_its_tiers_in_the_slugs(
    client, api_app, session, task, tmp_path
) -> None:
    """L7 review #1: options fit one model, so several bases are refused with the way
    out; tier-suffixed slugs still carry each model's own tier."""
    from ge_api.testing import seed_cli_listing

    _with_meter(api_app, tmp_path, max_job_usd=None)
    credential_id = await _agy_sign_in_listing(client, session)
    await seed_cli_listing(
        session,
        credential_id,
        harness="antigravity-cli",
        version="1.2.14",
        slugs=[
            ("gemini-3.8-flash", ["high", "medium", "low"]),
            ("gemini-3.1-pro", ["high", "low"]),
        ],
    )

    bases = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["antigravity-cli"],
            "credential_id": credential_id,
            "models": ["antigravity/gemini-3.8-flash", "antigravity/gemini-3.1-pro"],
        },
        headers=as_user("dev-contributor"),
    )
    suffixed = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["antigravity-cli"],
            "credential_id": credential_id,
            "models": [
                "antigravity/gemini-3.8-flash-low",
                "antigravity/gemini-3.1-pro-high",
            ],
        },
        headers=as_user("dev-contributor"),
    )

    assert bases.status_code == 409, bases.text
    assert "one model per job" in bases.json()["detail"]
    assert "gemini-3.8-flash-<tier>" in bases.json()["detail"]
    assert suffixed.status_code == 202, suffixed.text


async def test_an_earlier_runs_suffixed_agy_slug_still_admits(
    client, api_app, session, task, tmp_path
) -> None:
    """A retry or replay of a run launched before the fold keeps its stored slug."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    credential_id = await _agy_sign_in_listing(client, session)

    listed = await _launch_agy(
        client, task, credential_id, "antigravity/gemini-3.8-flash-low"
    )
    unlisted = await _launch_agy(
        client, task, credential_id, "antigravity/gemini-3.8-flash-max"
    )

    assert listed.status_code == 202, listed.text
    assert unlisted.status_code == 409, unlisted.text


async def test_a_launch_with_no_list_yet_is_refused_and_asks_for_nothing(
    client, api_app, session, task, tmp_path
) -> None:
    """With no list yet the launch is refused by name and queues nothing, while the
    main VM holds the listing the key's registration asked for."""
    from ge_api.db.tables import HarnessReleaseRow
    from ge_api.services.user_cli_models import claim_listings, read_listing

    _with_meter(api_app, tmp_path, max_job_usd=None)
    now = datetime.now(UTC)
    session.add(
        HarnessReleaseRow(
            harness="codex",
            version="0.159.3",
            published_at=now,
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    await session.flush()
    launcher = await _register_sign_in(client, "openai", "api_key", "fresh_key")
    # Leased, so a second ask would queue its own request instead of joining this one.
    await claim_listings(session, lease=timedelta(minutes=5), limit=10)
    row = await read_listing(session, user_id="dev-contributor", harness="codex")
    assert row is not None
    [held] = row.requested
    assert (held["kind"], held["asked"], held["version"]) == (
        "api_key",
        [launcher],
        "0.159.3",
    )
    assert held["claimed_until"] is not None

    response = await _launch(
        client, task, launcher, agent="codex", model="openai/gpt-5.4-mini"
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "codex 0.159.3 models for credential 'fresh_key'" in detail
    assert "being listed" in detail
    row = await read_listing(session, user_id="dev-contributor", harness="codex")
    assert row is not None
    assert row.requested == [held]


async def test_a_single_remote_job_is_refused_while_the_lane_is_not_ready(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 618: run groups check a lane's live readiness before writing jobs;
    a single job must too, or an unready lane queues jobs that fail at launch."""
    _with_meter(api_app, tmp_path, max_job_usd=None)

    async def resolved(*_a, **_k):
        """A GCP Batch admission, as `resolve_sandbox` returns it."""
        return "gcpbatch", dict(_BATCH_KWARGS)

    async def unready(*_a, **_k) -> list[str]:
        """The lane's readiness refusal, as `remote_lane_reasons` returns it."""
        return ["GE_GCPBATCH__PROJECT is not set"]

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", resolved)
    monkeypatch.setattr("ge_api.routers.jobs.remote_lane_reasons", unready)
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 0.0},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 409, response.text
    assert "GE_GCPBATCH__PROJECT is not set" in response.json()["detail"]
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


async def test_an_active_remote_replay_returns_the_same_job(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 618: a fresh resolution carries an empty `images` map the row stores
    as no rows; comparing raw kwargs refused every replay as a sandbox change."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    kwargs = {**_BATCH_KWARGS, "images": {}}

    async def resolved(*_a, **_k):
        """A GCP Batch admission whose task froze no image."""
        return "gcpbatch", dict(kwargs)

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", resolved)
    monkeypatch.setattr("ge_api.routers.jobs.remote_lane_reasons", _lane_ready)
    body = {"task_id": str(task.task_id), "agents": ["nop"]}
    headers = as_user("dev-contributor")

    first = await client.post("/jobs", json=body, headers=headers)
    replay = await client.post("/jobs", json=body, headers=headers)

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]


async def test_a_single_job_on_a_lane_without_readiness_is_accepted(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 618 (P1): gke has no execution-lane row, so the readiness check must
    leave it as before rather than raise `KeyError` and answer 500."""
    _with_meter(api_app, tmp_path, max_job_usd=None)

    async def resolved(*_a, **_k):
        """A default-gke submission, as `resolve_sandbox` returns it."""
        return "gke", {}

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", resolved)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 0.0},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text


async def test_a_zero_cost_agent_cannot_fan_out_attempts(
    client, api_app, session, users, task, tmp_path, monkeypatch
) -> None:
    """Codex PR 618: `nop` is estimated at $0, so extra attempts would buy unmetered
    trial VMs; only the form stopped it, now the server does too."""
    _with_meter(api_app, tmp_path, max_job_usd=None)

    async def resolved(*_a, **_k):
        """A GCP Batch admission: each attempt would start a trial VM."""
        return "gcpbatch", dict(_BATCH_KWARGS)

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", resolved)
    monkeypatch.setattr("ge_api.routers.jobs.remote_lane_reasons", _lane_ready)
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "n_attempts": 50},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "n_attempts" in response.json()["detail"]
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


async def test_a_retry_after_a_relogin_keeps_its_groups_list_while_it_relists(
    client, api_app, session, task, tmp_path
) -> None:
    """AE3: a re-login keeps its group's list, so the retry at the frozen version is
    admitted while the re-login's relisting at that version tries its sign-in first."""
    from ge_api.services.user_cli_models import read_listing
    from ge_core.ports.runner import RunStatus

    _with_meter(api_app, tmp_path, max_job_usd=None)
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )
    launcher = await _register_sign_in(client, "openai", "api_key", "retry_key")
    await _listed(session, launcher, harness="codex", slugs=["gpt-5.4-mini"])
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "credential_id": launcher,
            "models": ["openai/gpt-5.4-mini"],
            "harness_versions": {"codex": "0.159.3"},
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    relogin = await client.patch(
        f"/settings/credentials/{launcher}",
        json={"secret": "sk-proj-" + "R3l0g1nK" * 6},
        headers=as_user("dev-contributor"),
    )
    assert relogin.status_code == 200, relogin.text

    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    row = await read_listing(session, user_id="dev-contributor", harness="codex")
    assert row is not None
    assert [(r["kind"], r["asked"], r["version"]) for r in row.requested] == [
        ("api_key", [launcher], "0.159.3")
    ]


async def test_a_claude_oauth_launch_is_admitted_from_its_unversioned_list(
    client, api_app, session, task, tmp_path
) -> None:
    """192's OAuth-only caller: the main VM lists Claude over the models API once
    per sign-in, and that one list admits every claude-code version."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    launcher = await _register_sign_in(client, "anthropic", "oauth_subscription", "sub")
    await _listed(session, launcher, harness="claude-code", slugs=["claude-sonnet-5"])

    response = await _launch(
        client, task, launcher, agent="claude-code", model="anthropic/claude-sonnet-5"
    )

    assert response.status_code == 202, response.text


async def _own_key_group(client, session, credential, *, key: str, **run):
    """Submit a two-task Local Docker group on the submitter's DeepSeek key."""
    from run_groups_api_support import _benchmark

    dataset_id, tasks = await _benchmark(session, count=2)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks],
            },
            "idempotency_key": key,
            "run": {
                "targets": [
                    {"harness": "goose", "provider_model_id": "deepseek/deepseek-flash"}
                ],
                "credential_id": str(credential.credential_id),
                "gateway": "litellm",
                "sandbox": {"provider": "docker"},
                **run,
            },
        },
        headers=as_user("dev-contributor"),
    )
    return response, tasks


async def test_a_two_task_launch_on_the_submitters_own_key_is_accepted(
    client, api_app, session, users, tmp_path
) -> None:
    """Every child names the real model and shares the login's one gateway
    entry; one nickname per job made the group's children disagree (PR 733)."""
    credential = await _with_deepseek_byok(api_app, session, tmp_path)

    response, tasks = await _own_key_group(
        client, session, credential, key="own-key-two-tasks"
    )

    assert response.status_code == 202, response.text
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(JobSubmission.task_id.in_([task.task_id for task in tasks]))
            .options(selectinload(JobSubmission.gateway_route))
        )
    )
    assert len(jobs) == 2
    assert {job.harbor_job_config["agents"][0]["model_name"] for job in jobs} == {
        "openai/deepseek/deepseek-flash"
    }
    assert {job.gateway_route.model for job in jobs} == {"deepseek/deepseek-flash"}
    assert {job.gateway_route.deployment_alias for job in jobs} == {
        login_deployment_alias(credential.credential_id, "deepseek/deepseek-flash")
    }


@pytest.mark.parametrize("effort", ["low", "high"])
async def test_openrouter_effort_reaches_harbor_and_survives_replay(
    client,
    api_app,
    session,
    task,
    tmp_path,
    fake_catalogs,
    effort,
) -> None:
    """A gateway launch admits the full provider catalog and freezes its effort."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(
        openrouter=[
            *(f"vendor/model-{i}" for i in range(250)),
            ("anthropic/claude-haiku-5.5", ["low", "high"]),
        ]
    )
    body = {
        "task_id": str(task.task_id),
        "agents": ["codex"],
        "models": ["openrouter/anthropic/claude-haiku-5.5"],
        "gateway": "litellm",
        "agent_options": {"reasoning_effort": effort},
    }
    first = await client.post("/jobs", json=body, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    assert job.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"] == effort
    replay = await client.post("/jobs", json=body, headers=as_user("dev-contributor"))
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]
    changed = await client.post(
        "/jobs",
        json={
            **body,
            "agent_options": {"reasoning_effort": "high" if effort == "low" else "low"},
        },
        headers=as_user("dev-contributor"),
    )
    assert changed.status_code == 409, changed.text
    job.status = RunStatus.FAILED
    job.failure_stage = "agent"
    job.failure_reason = "runner_transport"
    job.failure_retryable = True
    job.finished_at = datetime.now(UTC)
    await session.flush()
    retry = await client.post(
        f"/jobs/{job.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retry.status_code == 202, retry.text
    replacement = await session.get(JobSubmission, UUID(retry.json()["job_id"]))
    assert (
        replacement.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"]
        == effort
    )


@pytest.mark.parametrize(
    "efforts,value", [([], "high"), (["low"], "high"), (["high"], "turbo")]
)
async def test_openrouter_refuses_unavailable_effort(
    client,
    api_app,
    task,
    tmp_path,
    fake_catalogs,
    efforts,
    value,
) -> None:
    """The server checks provider capabilities even when the browser is bypassed."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(openrouter=[("openai/gpt-4.1", efforts)])
    result = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "codex", "provider_model_id": "openai/gpt-4.1"}],
            "gateway": "litellm",
            "agent_options": {"reasoning_effort": value},
        },
        headers=as_user("dev-contributor"),
    )
    assert result.status_code == 409, result.text
    assert "not offered" in result.text


@pytest.mark.parametrize("harness", ["mini-swe-agent", "swe-agent"])
async def test_a_passthrough_effort_takes_the_gateway_models_tiers(
    client, api_app, session, task, tmp_path, fake_catalogs, harness
) -> None:
    """An effort Harbor declares as a free string is admitted from the picked
    model's tiers alone, reaches Harbor, and survives an agent retry."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness=harness)
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(openrouter=[("openai/gpt-4.1", ["minimal", "xhigh"])])
    body = {
        "task_id": str(task.task_id),
        "agents": [harness],
        "models": ["openrouter/openai/gpt-4.1"],
        "gateway": "litellm",
        "agent_options": {"reasoning_effort": "xhigh"},
    }
    first = await client.post("/jobs", json=body, headers=as_user("dev-contributor"))
    assert first.status_code == 202, first.text
    job = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    assert job.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"] == "xhigh"
    job.status = RunStatus.FAILED
    job.failure_stage = "agent"
    job.failure_reason = "runner_transport"
    job.failure_retryable = True
    job.finished_at = datetime.now(UTC)
    await session.flush()
    retry = await client.post(
        f"/jobs/{job.job_id}/retry-agent", headers=as_user("dev-contributor")
    )
    assert retry.status_code == 202, retry.text
    replacement = await session.get(JobSubmission, UUID(retry.json()["job_id"]))
    kwargs = replacement.harbor_job_config["agents"][0]["kwargs"]
    assert kwargs["reasoning_effort"] == "xhigh"
    refused = await client.post(
        "/jobs",
        json={**body, "agent_options": {"reasoning_effort": "high"}},
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 409, refused.text
    assert "not offered" in refused.text


async def test_openrouter_run_group_keeps_effort_in_replayable_intent(
    client,
    api_app,
    session,
    users,
    tmp_path,
    fake_catalogs,
) -> None:
    """Benchmark children and replayable intent retain the selected gateway effort."""
    from run_groups_api_support import _benchmark, _children, _request

    from ge_api.schemas import RunGroupSubmitRequest
    from ge_api.services.run_groups import _canonical_run_intent

    _with_meter(api_app, tmp_path, max_job_usd=None)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(openrouter=[("anthropic/claude-haiku-5.5", ["low", "high"])])
    dataset_id, tasks = await _benchmark(session, count=2)
    body = _request(dataset_id, tasks, key="openrouter-effort")
    body["run"].update(
        agents=["codex"],
        models=["openrouter/anthropic/claude-haiku-5.5"],
        gateway="litellm",
        agent_options={"reasoning_effort": "high"},
    )
    intent = _canonical_run_intent(RunGroupSubmitRequest.model_validate(body))
    assert RunGroupSubmitRequest.model_validate(intent).run.agent_options == {
        "reasoning_effort": "high"
    }
    response = await client.post(
        "/run-groups", json=body, headers=as_user("dev-contributor")
    )
    assert response.status_code == 202, response.text
    children = await _children(session, response)
    assert len(children) == 2
    assert all(
        job.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"] == "high"
        for job in children
    )
    replay = await client.post(
        "/run-groups", json=body, headers=as_user("dev-contributor")
    )
    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == response.json()["group_id"]


async def test_gateway_effort_admission_uses_the_option_provider_registry(
    client, api_app, session, task, tmp_path, fake_catalogs, monkeypatch
) -> None:
    """A provider added to the option registry needs no second admission gate."""
    from ge_core.harbor.launch_options import GATEWAY_OPTION_PROVIDERS

    monkeypatch.setitem(
        GATEWAY_OPTION_PROVIDERS, "reasoning_effort", ("openrouter", "cheaperinference")
    )
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(cheaperinference=[("gpt-5.4-mini", ["high"])])
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "models": ["cheaperinference/gpt-5.4-mini"],
            "gateway": "litellm",
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"] == "high"


@pytest.mark.parametrize(
    "failure_name", ["ImportError", "ValueError", "LaunchOptionRefused"]
)
async def test_gateway_option_discovery_failure_is_submission_refusal(
    client, api_app, task, tmp_path, fake_catalogs, monkeypatch, failure_name
):
    """Unavailable Harbor option discovery returns a refusal instead of HTTP 500."""
    from ge_api.services import jobs
    from ge_core.harbor.launch_options import LaunchOptionRefused

    failure = {
        "ImportError": ImportError,
        "ValueError": ValueError,
        "LaunchOptionRefused": LaunchOptionRefused,
    }[failure_name]
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(openrouter=[("openai/gpt-4.1", ["high"])])

    def unavailable(_agent):
        """Model a failed pinned Harbor import or option descriptor."""
        raise failure("option discovery unavailable")

    monkeypatch.setattr(jobs, "user_facing_launch_options", unavailable)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "models": ["openrouter/openai/gpt-4.1"],
            "gateway": "litellm",
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 409, response.text
    expected = (
        "option discovery unavailable"
        if failure is LaunchOptionRefused
        else "launch options are unavailable for codex"
    )
    assert expected in response.text


@pytest.mark.parametrize(
    "catalog_state", ["stale", "unavailable", "removed", "disabled"]
)
async def test_gateway_effort_refuses_changed_catalog_before_creating_job(
    client, api_app, session, task, tmp_path, fake_catalogs, monkeypatch, catalog_state
):
    """Require fresh capabilities and a model still offered at admission."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    catalogs = fake_catalogs(openrouter=[("openai/gpt-4.1", ["high"])])
    original_catalog = catalogs.catalog

    async def changed_catalog(provider_id, **kwargs):
        """Return the provider's changed capability state at admission."""
        catalog = await original_catalog(provider_id, **kwargs)
        if catalog_state in {"stale", "unavailable"}:
            return replace(catalog, freshness=CatalogFreshness(catalog_state))
        models = (
            ()
            if catalog_state == "removed"
            else tuple(
                replace(
                    model,
                    availability_reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
                )
                for model in catalog.models
            )
        )
        return replace(catalog, models=models)

    monkeypatch.setattr(catalogs, "catalog", changed_catalog)
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "models": ["openrouter/openai/gpt-4.1"],
            "gateway": "litellm",
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 409, response.text
    expected = (
        "Gateway capabilities are unavailable"
        if catalog_state in {"stale", "unavailable"}
        else "no longer offered"
    )
    assert expected in response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
        == before
    )


def test_jobs_never_imports_the_sandbox_service() -> None:
    """Review: sandbox imports jobs, so a jobs -> sandbox edge, even a lazy one,
    is a cycle; the route injects lane admission instead."""
    import ast
    import inspect

    import ge_api.services.jobs as jobs_module

    tree = ast.parse(inspect.getsource(jobs_module))
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "ge_api.services.sandbox" not in imported


async def test_operator_cancel_does_not_disclose_private_job(client, session, users):
    """Admins can stop private spend without obtaining the job read projection."""
    job = JobSubmission(
        submitted_by="dev-contributor",
        harbor_job_config={
            "skill_overlay": {"owner_only": True},
            "private": "hidden instructions",
        },
        status=RunStatus.RUNNING,
        last_error="hidden details",
    )
    session.add(job)
    await session.flush()
    path = f"/jobs/{job.job_id}"
    assert (await client.get(path, headers=as_user("dev-admin"))).status_code == 404
    denied = await client.post(
        path + "/operator-cancel", headers=as_user("dev-reviewer")
    )
    assert denied.status_code == 403
    assert job.cancel_requested_at is None
    response = await client.post(
        path + "/operator-cancel", headers=as_user("dev-admin")
    )
    assert response.status_code == 202, response.text
    assert response.json() == {"accepted": True}
    await session.refresh(job)
    assert job.cancel_requested_at is not None
    assert (await client.get(path, headers=as_user("dev-admin"))).status_code == 404


async def test_an_exact_gateway_target_admits_its_catalog_bound_effort(
    client, api_app, session, task, tmp_path, fake_catalogs
) -> None:
    """One exact target on the gateway carries catalog rows, so its catalog-bound
    effort is admitted against them rather than refused as a native one is."""
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    fake_catalogs(openrouter=[("anthropic/claude-haiku-5.5", ["low", "high"])])
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {
                    "harness": "codex",
                    "provider_model_id": "openrouter/anthropic/claude-haiku-5.5",
                }
            ],
            "gateway": "litellm",
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"] == "high"
