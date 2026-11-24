# ruff: noqa: F811  (task is an imported fixture, named as a test argument)
"""1610: an installed CLI on an OpenRouter key takes the own-key gateway route."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_jobs_api import (  # noqa: F401  (task is a fixture)
    _PreparedOpenRouterGateway,
    _RecordingGatewayRouteLifecycle,
    _store_openrouter_list,
    _with_gateway_registry,
    _with_meter,
    task,
)

from ge_api.db.tables import (
    JobGatewayRoute,
    JobModelRoute,
    JobSubmission,
    UserCredential,
)
from ge_api.deps import get_harness_registry
from ge_api.services.credentials import register_credential
from ge_api.services.jobs import JobSubmissionRefused, _own_key_gateway_model
from ge_api.services.sandbox import gateway_when_reachable
from ge_api.testing import as_user
from ge_core.adapters.model_catalogs import GatewayCatalogSource, ModelCatalogService
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelPrice,
    ModelTarget,
)

MODEL = "openai/gpt-4.1"


class _KeyScopedGateway:
    """OpenRouter's catalog as the key's own listing, which prices the own-key route."""

    def __init__(
        self,
        efforts: tuple[str, ...],
        priced: bool = True,
        request_usd: Decimal | None = None,
    ) -> None:
        """Name the levels offered, whether it is priced, and its request charge."""
        self.efforts = efforts
        self.priced = priced
        self.request_usd = request_usd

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
                    provider_model_id=MODEL,
                    harbor_model_name=f"openrouter/{MODEL}",
                    display_name="OpenAI: GPT-4.1",
                    efforts=self.efforts,
                    price=None
                    if not self.priced
                    else ModelPrice(
                        input_usd_per_token=Decimal("0.000001"),
                        output_usd_per_token=Decimal("0.000002"),
                        input_cache_read_usd_per_token=None,
                        input_cache_write_usd_per_token=None,
                        request_usd=self.request_usd,
                        observed_at=now,
                    ),
                ),
            ),
            observed_at=now,
            fresh_until=None,
            stale_until=None,
            provider_total=1,
        )


async def _own_key(
    api_app,
    session,
    tmp_path,
    *,
    switch: bool = True,
    efforts=("low", "high"),
    priced=True,
    max_job_usd: float = 10.0,
    request_usd: Decimal | None = None,
):
    """An OpenRouter key, the own-key gateway wired (goose carries the smoke proof),
    and the direct route's double beside it, so either route can answer a launch."""
    _with_meter(api_app, tmp_path, max_job_usd=max_job_usd)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": switch}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
        model_gateway=_PreparedOpenRouterGateway(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    await _store_openrouter_list(session)
    row = MODEL_PROVIDERS["openrouter"]
    api_app.state.model_catalogs = ModelCatalogService(
        {
            "openrouter": GatewayCatalogSource(
                row, _KeyScopedGateway(efforts, priced, request_usd)
            )
        },
        {"openrouter": row},
    )
    return await register_credential(
        session,
        api_app.state.services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="openrouter",
        secret="sk-or-v1-own-key-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="direct-cli-gateway",
    )


async def _routes(
    session, response
) -> tuple[JobGatewayRoute | None, JobModelRoute | None]:
    """The gateway route and the direct route a submitted job stored."""
    job_id = UUID(response.json()["job_id"])
    return (
        await session.get(JobGatewayRoute, job_id),
        await session.scalar(
            sa.select(JobModelRoute).where(JobModelRoute.job_id == job_id)
        ),
    )


async def _submit(client, task, credential, targets: list[tuple[str, str]], **extra):
    """POST /jobs for exact targets on this key, naming no gateway."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": harness, "provider_model_id": model}
                for harness, model in targets
            ],
            "credential_id": str(credential.credential_id),
            "n_attempts": 1,
            **extra,
        },
        headers=as_user("dev-contributor"),
    )


async def test_an_installed_cli_on_an_openrouter_key_takes_the_gateway_route(
    client, api_app, session, task, tmp_path
) -> None:
    """goose names no gateway and still runs on the own-key route, so its serving
    provider is recorded and the user's key stays off the runner."""
    credential = await _own_key(api_app, session, tmp_path)

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert direct is None
    assert gateway is not None
    assert gateway.provider is CredentialProvider.OPENROUTER
    assert gateway.funding_route == "byo_api_key"


@pytest.mark.parametrize(
    ("harness", "why"),
    [
        ("junie", "junie has no base-URL seam, so no gateway route can carry it"),
        ("hermes", "hermes has no retained gateway proof in this registry"),
        ("archipelago-react-toolbelt", "a port records its provider itself"),
    ],
)
async def test_a_harness_the_gateway_cannot_carry_stays_direct(
    client, api_app, session, task, tmp_path, harness: str, why: str
) -> None:
    """The redirect adds no refusal: whatever cannot ride the route runs as before."""
    credential = await _own_key(api_app, session, tmp_path)

    response = await _submit(client, task, credential, [(harness, MODEL)])

    assert response.status_code == 202, f"{why}: {response.text}"
    gateway, direct = await _routes(session, response)
    assert gateway is None, why
    assert direct is not None, why


async def test_only_an_order_one_gateway_job_can_carry_is_taken(
    api_app, session, users, tmp_path
) -> None:
    """One gateway job names one model and one plan; any other order stays direct."""
    await _own_key(api_app, session, tmp_path)
    credential = UserCredential(
        user_id="dev-contributor", provider=CredentialProvider.OPENROUTER
    )
    registry = await api_app.dependency_overrides[get_harness_registry]()

    def takes(*targets: tuple[str, str]) -> bool:
        """Whether the own-key route accepts an order of these pairs."""
        return None is not _own_key_gateway_model(
            [ModelTarget(harness, model) for harness, model in targets],
            credential,
            registry,
            submitted_by="dev-contributor",
        )

    assert takes(("goose", MODEL))
    assert not takes(("goose", MODEL), ("goose", "openai/gpt-4.1-mini"))
    assert not takes(("goose", MODEL), ("hermes", MODEL))
    assert not takes()


async def test_with_own_key_routing_off_the_cli_stays_direct(
    client, api_app, session, task, tmp_path
) -> None:
    """The own-key lane is dark behind its switch, so the run goes as it did."""
    credential = await _own_key(api_app, session, tmp_path, switch=False)

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert gateway is None
    assert direct is not None


async def test_a_catalog_the_gateway_cannot_read_leaves_the_order_direct(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """A refused catalog lookup is the redirect's miss, never a 409 for the order."""

    async def refuse(*_args, **_kwargs):
        """Stand in for a gateway catalog that cannot be read right now."""
        raise JobSubmissionRefused("the gateway catalog cannot be read")

    credential = await _own_key(api_app, session, tmp_path)
    monkeypatch.setattr("ge_api.services.jobs.gateway_option_models", refuse)

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert gateway is None
    assert direct is not None


async def test_an_active_direct_run_is_replayed_not_refused_after_the_switch_on(
    client, api_app, session, task, tmp_path
) -> None:
    """Sending an order again while its direct job runs replays it, never a 409."""
    credential = await _own_key(api_app, session, tmp_path, switch=False)
    order = (client, task, credential, [("goose", MODEL)])
    first = await _submit(*order, agent_options={"reasoning_effort": "high"})
    assert first.status_code == 202, first.text
    services = api_app.state.services
    api_app.state.services = replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )

    again = await _submit(*order, agent_options={"reasoning_effort": "high"})

    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == first.json()["job_id"]


async def test_an_active_gateway_replay_is_answered_when_the_balance_drops(
    client, api_app, session, task, tmp_path
) -> None:
    """A resent order returns its running gateway job: no 409, no second job."""
    credential = await _own_key(api_app, session, tmp_path)
    order = (client, task, credential, [("goose", MODEL)])
    first = await _submit(*order, agent_options={"reasoning_effort": "high"})
    assert first.status_code == 202, first.text
    gateway, _ = await _routes(session, first)
    assert gateway is not None
    services = api_app.state.services
    # api_app is function-scoped, so this meter swap ends with the test.
    meter = MeterSettings(default_max_job_usd=0.5)
    api_app.state.services = replace(services, meter=NoopCostMeter(meter))

    again = await _submit(*order, agent_options={"reasoning_effort": "high"})

    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == first.json()["job_id"]
    for table in (JobSubmission, JobGatewayRoute):
        count = sa.select(sa.func.count()).select_from(table)
        assert await session.scalar(count) == 1


async def test_a_platform_billed_judge_keeps_the_direct_refusal_under_the_redirect(
    client, api_app, session, task, tmp_path
) -> None:
    """The redirect adds no refusal and keeps the direct route's refusal text."""
    credential = await _own_key(api_app, session, tmp_path)

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
        env={"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
    )

    assert response.status_code == 409, response.text
    assert (
        "the CheaperInference judge rides the run's platform gateway" in response.text
    )
    for table in (JobSubmission, JobGatewayRoute):
        count = sa.select(sa.func.count()).select_from(table)
        assert await session.scalar(count) == 0


async def test_a_level_the_gateway_catalog_does_not_list_stays_direct(
    client, api_app, session, task, tmp_path
) -> None:
    """Direct never checked a level against a catalog, so a miss never refuses."""
    credential = await _own_key(api_app, session, tmp_path, efforts=())

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert gateway is None
    assert direct is not None


def test_a_gateway_a_vm_cannot_dial_is_not_taken_unasked() -> None:
    """An order that did not ask for the gateway stays direct where unreachable."""
    lifecycle = _RecordingGatewayRouteLifecycle()
    loopback = MeterSettings(litellm_runtime_base_url="http://127.0.0.1:4000")
    public = MeterSettings(litellm_runtime_base_url="http://34.1.2.3")

    assert gateway_when_reachable(lifecycle, loopback, "gcpbatch") is None
    assert gateway_when_reachable(lifecycle, public, "gcpbatch") is lifecycle


def test_local_docker_dials_the_gateway_at_its_own_host_address() -> None:
    """host.docker.internal is how a local container reaches the gateway."""
    lifecycle = _RecordingGatewayRouteLifecycle()
    docker_only = MeterSettings(
        litellm_runtime_base_url="http://host.docker.internal:4000"
    )

    assert gateway_when_reachable(lifecycle, docker_only, "docker") is lifecycle
    assert gateway_when_reachable(lifecycle, docker_only, "gcpbatch") is None


@pytest.mark.parametrize("environment", ["gcpbatch", "gke"])
def test_every_cloud_lane_needs_a_gateway_address_it_can_dial(environment) -> None:
    """The worker refuses any non-Docker lane on a Docker-only address."""
    lifecycle = _RecordingGatewayRouteLifecycle()
    loopback = MeterSettings(litellm_runtime_base_url="http://127.0.0.1:4000")

    assert gateway_when_reachable(lifecycle, loopback, environment) is None
    assert gateway_when_reachable(lifecycle, loopback, "docker") is lifecycle


async def test_a_price_the_own_key_route_lacks_runs_direct_as_before(
    client, api_app, session, task, tmp_path
) -> None:
    """The own-key route's price refusal is not the answer; the direct route decides."""
    credential = await _own_key(api_app, session, tmp_path, priced=False)

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert gateway is None
    assert direct is not None


async def test_a_launch_only_the_direct_quote_fits_runs_direct(
    client, api_app, session, task, tmp_path
) -> None:
    """The own-key budget is the higher quote, so it never refuses what direct fits."""
    credential = await _own_key(api_app, session, tmp_path, max_job_usd=0.5)

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert gateway is None
    assert direct is not None


async def test_a_redirected_cli_order_stores_the_request_fee(
    client, api_app, session, task, tmp_path
) -> None:
    """A charged OpenRouter price takes the gateway route with that fee in the quote.
    100_000 tokens at 0.000003 plus one 5 fee is 5.3, above the 1.5 blended floor."""
    credential = await _own_key(
        api_app, session, tmp_path, max_job_usd=50.0, request_usd=Decimal("5")
    )

    response = await _submit(
        client,
        task,
        credential,
        [("goose", MODEL)],
        agent_options={"reasoning_effort": "high"},
    )

    assert response.status_code == 202, response.text
    gateway, direct = await _routes(session, response)
    assert direct is None
    assert gateway is not None
    assert gateway.request_cost == pytest.approx(5)
    assert response.json()["estimated_usd"] == pytest.approx(5.3)


class _AnyPlan:
    """A registry whose every plan exists, so only the option rule is under test."""

    def platform_litellm_plan(self, harnesses, model):
        """Accept any harnesses and model."""
        return object()


def test_every_harness_of_the_order_must_carry_the_named_option() -> None:
    """goose carries reasoning_effort on OpenRouter and cline-cli does not."""
    credential = UserCredential(
        user_id="dev-contributor", provider=CredentialProvider.OPENROUTER
    )

    def model_for(*harnesses: str, options=None):
        """The gateway model chosen for these harnesses and launch options, if any."""
        return _own_key_gateway_model(
            [ModelTarget(harness, MODEL) for harness in harnesses],
            credential,
            _AnyPlan(),
            submitted_by="dev-contributor",
            agent_options=options,
        )

    effort = {"reasoning_effort": "high"}
    assert model_for("goose", options=effort) is not None
    assert model_for("goose", "cline-cli", options=effort) is None
    assert model_for("goose", "cline-cli") is not None


def test_an_order_naming_a_model_effort_is_not_taken() -> None:
    """The route's stored plan keeps no model_effort, so such an order runs direct."""
    credential = UserCredential(
        user_id="dev-contributor", provider=CredentialProvider.OPENROUTER
    )

    def model_for(model_effort: str | None) -> str | None:
        """The gateway model chosen for a goose order naming this model effort."""
        return _own_key_gateway_model(
            [ModelTarget("goose", MODEL)],
            credential,
            cast(HarnessRegistryView, _AnyPlan()),
            submitted_by="dev-contributor",
            model_effort=model_effort,
            agent_options={"reasoning_effort": "high"},
        )

    assert model_for(None) is not None
    assert model_for("high") is None
