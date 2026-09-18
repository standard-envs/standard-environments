"""Self-hosted aliases through the platform gateway: proof, plan, channels (144)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor import harness_registry
from ge_core.harbor.harness_registry import (
    GatewaySmokeProof,
    HarnessRegistryView,
    record_gateway_smoke_proof,
    refresh_harness_registry,
    smoke_provider_for,
)
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.runner import JobSpec

ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b-401f"


def _self_hosted_proof(harness: str = "goose") -> GatewaySmokeProof:
    support = harness_registry.PINNED_HARNESS_PROVIDER_SUPPORT[harness]
    return GatewaySmokeProof(
        recorded_at=datetime.now(UTC),
        harness=harness,
        harness_source_sha256=support.source_sha256,
        provider="self-hosted",
        gateway_model=ALIAS,
        harbor_model=f"openai/{ALIAS}",
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        harbor_source=harness_registry._current_source(),
        trial_id=str(uuid4()),
        trial_result_sha256="sha256:" + "a" * 64,
    )


def test_smoke_provider_follows_the_model_shape() -> None:
    assert smoke_provider_for(ALIAS) == "self-hosted"
    assert smoke_provider_for("openrouter/openai/gpt-4.1") == "openrouter"
    assert smoke_provider_for("cheaperinference/gpt-5.4-mini") == ("cheaperinference")


def test_self_hosted_proof_requires_the_alias_shape() -> None:
    proof = _self_hosted_proof()
    with pytest.raises(ValueError, match="self-hosted alias"):
        replace(proof, gateway_model="openrouter/openai/gpt-4.1")
    with pytest.raises(ValueError, match="match its platform provider"):
        replace(proof, provider="openrouter")
    with pytest.raises(ValueError, match="not registered"):
        replace(proof, provider="ollama")


def test_gateway_smoke_proof_accepts_registered_platform_provider() -> None:
    proof = _self_hosted_proof()

    cheaper = replace(
        proof,
        provider="cheaperinference",
        gateway_model="cheaperinference/gpt-5.4-mini",
        harbor_model="openai/cheaperinference/gpt-5.4-mini",
    )

    assert cheaper.provider == "cheaperinference"


def test_a_retained_self_hosted_proof_admits_any_alias_for_that_harness(
    tmp_path: Path,
) -> None:
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    record_gateway_smoke_proof(proof_path, _self_hosted_proof())

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, force=True)
    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["self_hosted_smoke_proven"] is True
    assert goose["self_hosted_smoke_model"] == ALIAS
    assert goose["gateway_smoke_proven"] is False

    view = HarnessRegistryView.from_snapshot(result.snapshot)
    other_alias = "sh-deadbeef-gpt-oss-20b-0b1c"
    plan = view.self_hosted_plan(("goose",), other_alias)
    assert plan.gateway_model == other_alias
    assert plan.harbor_model == f"openai/{other_alias}"
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    with pytest.raises(
        ValueError,
        match=(
            "claude-code is awaiting a retained platform-gateway "
            "or self-hosted smoke run"
        ),
    ):
        view.self_hosted_plan(("claude-code",), other_alias)
    with pytest.raises(ValueError, match="reviewed alias"):
        view.self_hosted_plan(("goose",), "openrouter/openai/gpt-4.1")
    # The OpenRouter route stays fail-closed: a self-hosted proof is not one.
    with pytest.raises(ValueError):
        view.platform_litellm_plan(("goose",), "openrouter/openai/gpt-4.1")


def test_route_request_carries_extra_models_for_the_judge() -> None:
    request = GatewayRouteRequest(
        job_id=uuid4(),
        user_id="dev",
        model=ALIAS,
        max_budget_usd=1.0,
        extra_models=("sh-deadbeef-judge",),
    )
    assert request.extra_models == ("sh-deadbeef-judge",)
    with pytest.raises(ValueError):
        GatewayRouteRequest(
            job_id=uuid4(),
            user_id="dev",
            model=ALIAS,
            max_budget_usd=1.0,
            extra_models=("",),
        )


def _spec(**overrides: object) -> JobSpec:
    base: dict[str, object] = {
        "job_id": uuid4(),
        "harbor_job_config": {
            "agents": [{"name": "claude-code", "model_name": ALIAS}],
            "tasks": [],
        },
        "gateway_runtime": GatewayRuntime(
            key="sk-virtual",
            base_url="http://localhost:4000",
            protocol=GatewayProtocol.ANTHROPIC_COMPATIBLE,
        ),
        "extra_env": {"REWARDKIT_JUDGE": f"openai/{ALIAS}"},
    }
    base.update(overrides)
    return JobSpec(**base)  # type: ignore[arg-type]


def test_verifier_reaches_a_self_hosted_judge_over_the_openai_route(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )
    # The agent keeps its own (Anthropic) protocol...
    assert agent_env.env == {
        "ANTHROPIC_API_KEY": "sk-virtual",
        "ANTHROPIC_BASE_URL": "http://localhost:4000",
    }
    # ...while the LiteLLM-based judge gets the OpenAI-compatible gateway route.
    assert verifier_env.env == {
        "OPENAI_API_KEY": "sk-virtual",
        "OPENAI_BASE_URL": "http://localhost:4000/v1",
    }

    plain = _spec(extra_env={"REWARDKIT_JUDGE": "codex"})
    _, verifier_plain = runner._credential_channels(plain, runner.job_dir(plain.job_id))
    assert verifier_plain.env == {
        "ANTHROPIC_API_KEY": "sk-virtual",
        "ANTHROPIC_BASE_URL": "http://localhost:4000",
    }


def test_verifier_reaches_a_cheaperinference_judge_over_the_openai_route(
    tmp_path: Path,
) -> None:
    """425 layer B: a CheaperInference judge rides the job's gateway route
    the same way a self-hosted judge does (mirrors the test above)."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(extra_env={"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"})
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )
    # The agent keeps its own (Anthropic) protocol...
    assert agent_env.env == {
        "ANTHROPIC_API_KEY": "sk-virtual",
        "ANTHROPIC_BASE_URL": "http://localhost:4000",
    }
    # ...while the LiteLLM-based judge gets the OpenAI-compatible gateway
    # route, its "openai/" wrapper stripped just like litellm strips it.
    assert verifier_env.env == {
        "OPENAI_API_KEY": "sk-virtual",
        "OPENAI_BASE_URL": "http://localhost:4000/v1",
    }


def test_a_self_hosted_alias_fits_the_agents_gateway_channel(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(
        harbor_job_config={
            "agents": [{"name": "goose", "model_name": f"openai/{ALIAS}"}],
            "tasks": [],
        },
        gateway_runtime=GatewayRuntime(
            key="sk-virtual",
            base_url="http://localhost:4000",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        ),
    )
    channel, gateway_model = runner._gateway_delivery(spec)
    assert channel is not None and gateway_model == ALIAS
    agent_env, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    assert agent_env.env["OPENAI_BASE_URL"] == "http://localhost:4000/v1"


def _platform_proof(harness: str = "goose") -> GatewaySmokeProof:
    support = harness_registry.PINNED_HARNESS_PROVIDER_SUPPORT[harness]
    model = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    return GatewaySmokeProof(
        recorded_at=datetime.now(UTC),
        harness=harness,
        harness_source_sha256=support.source_sha256,
        provider="openrouter",
        gateway_model=model,
        harbor_model=f"openai/{model}",
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        harbor_source=harness_registry._current_source(),
        trial_id=str(uuid4()),
        trial_result_sha256="sha256:" + "b" * 64,
    )


def test_a_platform_gateway_proof_admits_self_hosted_aliases_for_that_harness(
    tmp_path: Path,
) -> None:
    """Principal ruling 2026-09-15: same gateway and protocol, no second canary."""
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    record_gateway_smoke_proof(proof_path, _platform_proof())

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, force=True)
    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["gateway_smoke_proven"] is True
    assert goose["self_hosted_smoke_proven"] is True
    assert goose.get("self_hosted_smoke_model") is None

    view = HarnessRegistryView.from_snapshot(result.snapshot)
    plan = view.self_hosted_plan(("goose",), ALIAS)
    assert plan.gateway_model == ALIAS
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    # An unproven harness still waits for its own gateway proof.
    with pytest.raises(
        ValueError,
        match=(
            "claude-code is awaiting a retained platform-gateway "
            "or self-hosted smoke run"
        ),
    ):
        view.self_hosted_plan(("claude-code",), ALIAS)
