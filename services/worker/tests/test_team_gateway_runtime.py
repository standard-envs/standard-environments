"""Worker `_gateway_runtime` wiring for `team-agent` jobs (STA-571 PR 2a)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import JobGatewayRoute, JobSubmission
from ge_core.config import MeterSettings, Settings
from ge_core.harbor.team_environment import TEAM_AGENT_NAME
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelPrice,
)
from ge_worker.service import (
    JobService,
    _model_price_to_per_million,
    _team_route_pricing,
)


class _CapturingGatewayLifecycle:
    """Minimal gateway lifecycle capturing `prepare()` requests."""

    def __init__(self) -> None:
        """Initialize the captured `prepare()` request list."""
        self.requests: list[GatewayRouteRequest] = []

    @property
    def gateway_id(self) -> str:
        """Return the test gateway identifier."""
        return "https://gateway.test"

    def secret_ref(self, job_id) -> str:
        """Return the deterministic secret ref for *job_id*."""
        return f"gateway:{self.gateway_id}:{job_id}"

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Capture *request* and return a synthetic `GatewayRoute`."""
        self.requests.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id=f"tok-{request.job_id}",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        """Return a synthetic `GatewayRuntime` for *route*."""
        return GatewayRuntime(key=f"sk-{route.job_id}", base_url="https://gateway.test")


@pytest.mark.parametrize(
    ("model", "input_cost", "output_cost", "expected_pricing"),
    [
        (
            "openrouter/inclusionai/ling-3.0-flash-fin:free",
            None,
            None,
            {"input": 0.0, "output": 0.0},
        ),
        (
            "openrouter/openai/gpt-5.4",
            2.5e-6,
            1.5e-5,
            {"input": 2.5, "output": 15.0},
        ),
    ],
)
async def test_worker_gateway_runtime_adds_team_alias_budget_and_pricing(
    model: str,
    input_cost: float | None,
    output_cost: float | None,
    expected_pricing: dict[str, float],
) -> None:
    """`_gateway_runtime` binds team short-model alias, budgets, and pricing."""
    job_id = uuid4()
    lifecycle = _CapturingGatewayLifecycle()
    services = SimpleNamespace(
        gateway_route_lifecycle=lifecycle,
        settings=Settings(
            meter=MeterSettings(litellm_runtime_base_url="https://gateway.test")
        ),
    )
    worker = JobService.__new__(JobService)
    worker._services = services  # type: ignore[attr-defined]

    route = JobGatewayRoute(
        job_id=job_id,
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job_id}",
        secret_ref=lifecycle.secret_ref(job_id),
        token_id=None,
        model=model,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        input_cost_per_token=input_cost,
        output_cost_per_token=output_cost,
    )
    job = JobSubmission(
        job_id=job_id,
        workflow_run_id="run-1",
        submitted_by="dev-contributor",
        environment="gcpbatch",
        estimated_usd=0.5,
        harbor_job_config={
            "agents": [
                {
                    "name": TEAM_AGENT_NAME,
                    "model_name": f"openai/{model}",
                    "kwargs": {"harness": "codex", "orchestration": "fixed"},
                }
            ],
            "environment": {
                "kwargs": {
                    "n_agents": 2,
                    "budget_usd": 0.25,
                    "agent_budget_usd": 0.1,
                }
            },
        },
        gateway_route=route,
    )

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[job, route]),
    )
    runtime = await worker._gateway_runtime(session, job)  # type: ignore[arg-type]

    assert runtime is not None
    assert len(lifecycle.requests) == 1
    short = model.split("/")[-1]
    assert lifecycle.requests[0].aliases == {short: model}
    assert runtime.budget_usd == 0.25
    assert runtime.agent_budget_usd == 0.1
    assert runtime.model_pricing == expected_pricing
    assert "sk-" not in repr(runtime)
    assert replace(runtime).budget_usd == 0.25


async def test_worker_gateway_runtime_uses_catalog_pricing_and_omits_unset_budget() -> (
    None
):
    """Paid platform routes read catalog pricing; unset `budget_usd` stays None."""
    job_id = uuid4()
    lifecycle = _CapturingGatewayLifecycle()
    services = SimpleNamespace(
        gateway_route_lifecycle=lifecycle,
        settings=Settings(
            meter=MeterSettings(litellm_runtime_base_url="https://gateway.test")
        ),
    )
    paid_model = "openrouter/qwen/qwen3-coder"
    now = datetime.now(UTC)
    fake_catalog = ModelCatalog(
        provider="openrouter",
        credential_id=None,
        endpoint="https://openrouter.ai/api/v1/models",
        models=(
            CatalogModel(
                provider_model_id="qwen/qwen3-coder",
                harbor_model_name=paid_model,
                display_name="Qwen 3 Coder",
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.0000003"),
                    output_usd_per_token=Decimal("0.0000012"),
                    observed_at=now,
                ),
            ),
        ),
        freshness=CatalogFreshness.FRESH,
        observed_at=now,
        fresh_until=now + timedelta(hours=1),
        stale_until=now + timedelta(hours=24),
    )
    worker = JobService.__new__(JobService)
    worker._services = services  # type: ignore[attr-defined]
    worker._model_catalogs = SimpleNamespace(  # type: ignore[attr-defined]
        catalog=AsyncMock(return_value=fake_catalog)
    )

    route = JobGatewayRoute(
        job_id=job_id,
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job_id}",
        secret_ref=lifecycle.secret_ref(job_id),
        token_id=None,
        model=paid_model,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        input_cost_per_token=None,
        output_cost_per_token=None,
    )
    job = JobSubmission(
        job_id=job_id,
        workflow_run_id="run-2",
        submitted_by="dev-contributor",
        environment="gcpbatch",
        estimated_usd=0.4,
        harbor_job_config={
            "agents": [
                {
                    "name": TEAM_AGENT_NAME,
                    "model_name": f"openai/{paid_model}",
                    "kwargs": {"harness": "codex"},
                }
            ],
            "environment": {"kwargs": {"n_agents": 4}},
        },
        gateway_route=route,
    )
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[job, route]))
    runtime = await worker._gateway_runtime(session, job)  # type: ignore[arg-type]

    assert runtime is not None
    assert runtime.budget_usd is None
    assert runtime.model_pricing == {"input": 0.3, "output": 1.2}


def test_team_route_prices_keep_rates_too_small_for_six_decimals() -> None:
    """A tiny rate reaches the hub unrounded, an ordinary one without float noise."""
    route = JobGatewayRoute(
        model="openrouter/qwen/qwen3-coder",
        input_cost_per_token=1e-13,
        output_cost_per_token=0.0000003,
        cache_read_input_token_cost=2e-13,
    )
    expected = {"input": 1e-7, "output": 0.3, "cache_read": 2e-7}
    assert _team_route_pricing(route) == expected
    price = ModelPrice(
        input_usd_per_token=Decimal("1e-13"),
        output_usd_per_token=Decimal("0.0000003"),
        input_cache_read_usd_per_token=Decimal("2e-13"),
        observed_at=datetime.now(UTC),
    )
    assert _model_price_to_per_million(price) == expected


@pytest.mark.parametrize(
    "catalog",
    [
        AsyncMock(side_effect=RuntimeError("catalog down")),
        AsyncMock(return_value=SimpleNamespace(models=())),
    ],
    ids=["lookup fails", "model not listed"],
)
async def test_a_team_route_with_no_price_of_ours_is_logged(catalog, caplog) -> None:
    """The hub then uses its bundled rates, and the log says so."""
    worker = JobService.__new__(JobService)
    worker._model_catalogs = SimpleNamespace(catalog=catalog)  # type: ignore[attr-defined]
    route = JobGatewayRoute(model="openrouter/qwen/qwen3-coder")
    with caplog.at_level("WARNING", logger="ge_worker.service"):
        assert await worker._resolve_team_route_pricing(route) is None
    assert "openrouter/qwen/qwen3-coder" in caplog.text
