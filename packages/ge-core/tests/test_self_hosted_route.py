"""Self-hosted aliases through the platform gateway: proof, plan, channels (144)."""

from __future__ import annotations

import sys
import types
from dataclasses import replace
from datetime import UTC, datetime
from enum import Enum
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
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.pinned_clis import UPDATE_OFF, judge_minimum_env
from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime
from ge_core.ports.runner import JobSpec

#: Every CLI's update switch; the runner gives the verifier all of them.
_JUDGE_SWITCHES = {
    **{k: v for env in UPDATE_OFF.values() for k, v in env.items()},
    "LITELLM_DROP_PARAMS": "true",
}

ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b-401f"
#: The name a run carries for that model; the alias only names its gateway entry.
MODEL = "self-hosted/qwen/qwen3.8-27b"


def _self_hosted_proof(harness: str = "goose") -> GatewaySmokeProof:
    return GatewaySmokeProof(
        recorded_at=datetime.now(UTC),
        harness=harness,
        harness_source_sha256=harness_registry.installed_source_sha256(harness) or "",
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
    with pytest.raises(ValueError, match="self-hosted model"):
        replace(proof, gateway_model="openrouter/openai/gpt-4.1")
    # A proof recorded under the model's own name is as good as one under an alias.
    named = replace(proof, gateway_model=MODEL, harbor_model=f"openai/{MODEL}")
    assert named.provider == "self-hosted"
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


def _mock_registry_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub Harbor's factory and rederivation so `discover_harness_registry` runs
    its real row builder without importing Harbor."""

    class FakeBaseInstalledAgent:
        """Minimal `BaseInstalledAgent` stand-in."""

    class FakeInstalledAgent(FakeBaseInstalledAgent):
        """Minimal Harbor agent class stand-in."""

        MODEL_CONNECTION = None

    class FakeAgentName(Enum):
        """Enum entries matching Harbor's `AgentFactory._AGENT_MAP` keys."""

        GOOSE = "goose"
        CLAUDE_CODE = "claude-code"

    class FakeAgentFactory:
        """Factory exposing only the harnesses exercised by this module."""

        _AGENT_MAP = {
            FakeAgentName.GOOSE: FakeInstalledAgent,
            FakeAgentName.CLAUDE_CODE: FakeInstalledAgent,
        }

        @classmethod
        def get_agent_class(cls, name: FakeAgentName) -> type[FakeInstalledAgent]:
            """Return the fake agent class for *name*."""
            return cls._AGENT_MAP[name]

    monkeypatch.setitem(
        sys.modules,
        "harbor.agents.factory",
        types.SimpleNamespace(AgentFactory=FakeAgentFactory),
    )
    monkeypatch.setitem(
        sys.modules,
        "harbor.agents.installed.base",
        types.SimpleNamespace(BaseInstalledAgent=FakeBaseInstalledAgent),
    )
    monkeypatch.setattr(harness_registry, "CUSTOM_AGENT_BINDINGS", ())
    monkeypatch.setattr(
        harness_registry,
        "rederive_harness_provider_support",
        lambda: PINNED_HARNESS_PROVIDER_SUPPORT,
    )


def test_a_retained_self_hosted_proof_admits_any_alias_for_that_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_registry_discovery(monkeypatch)
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    record_gateway_smoke_proof(proof_path, _self_hosted_proof())

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, force=True)
    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["self_hosted_smoke_proven"] is True
    assert goose["self_hosted_smoke_model"] == ALIAS
    assert goose["gateway_smoke_proven"] is False

    view = HarnessRegistryView.from_snapshot(result.snapshot)
    other = "self-hosted/unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    plan = view.self_hosted_plan(("goose",), other)
    assert plan.gateway_model == other
    assert plan.harbor_model == f"openai/{other}"
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    with pytest.raises(
        ValueError,
        match=(
            "claude-code is awaiting a retained platform-gateway "
            "or self-hosted smoke run"
        ),
    ):
        view.self_hosted_plan(("claude-code",), other)
    legacy = view.self_hosted_plan(("goose",), ALIAS, allow_legacy_alias=True)
    assert legacy.gateway_model == ALIAS
    assert legacy.harbor_model == f"openai/{ALIAS}"
    # Neither a provider's model nor the gateway's alias is a run's name for one.
    for refused in ("openrouter/openai/gpt-4.1", ALIAS):
        with pytest.raises(ValueError, match="reviewed name"):
            view.self_hosted_plan(("goose",), refused)
    # The OpenRouter route stays fail-closed: a self-hosted proof is not one.
    with pytest.raises(ValueError):
        view.platform_litellm_plan(("goose",), "openrouter/openai/gpt-4.1")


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
        "REWARDKIT_JUDGE": spec.extra_env["REWARDKIT_JUDGE"],
        # The runner fills an API judge's model with its judge selector.
        "REWARDKIT_MODEL": f"openai/{ALIAS}",
        **_JUDGE_SWITCHES,
    }

    plain = _spec(extra_env={"REWARDKIT_JUDGE": "codex"})
    _, verifier_plain = runner._credential_channels(plain, runner.job_dir(plain.job_id))
    assert verifier_plain.env == {
        "ANTHROPIC_API_KEY": "sk-virtual",
        "ANTHROPIC_BASE_URL": "http://localhost:4000",
        "REWARDKIT_JUDGE": "codex",
        **judge_minimum_env("codex"),
        **_JUDGE_SWITCHES,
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
        "REWARDKIT_JUDGE": spec.extra_env["REWARDKIT_JUDGE"],
        # The runner fills an API judge's model with its judge selector.
        "REWARDKIT_MODEL": "openai/cheaperinference/glm-5.3-flash",
        **_JUDGE_SWITCHES,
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
    model = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    return GatewaySmokeProof(
        recorded_at=datetime.now(UTC),
        harness=harness,
        harness_source_sha256=harness_registry.installed_source_sha256(harness) or "",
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Principal ruling 2026-09-15: same gateway and protocol, no second canary."""
    _mock_registry_discovery(monkeypatch)
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    record_gateway_smoke_proof(proof_path, _platform_proof())

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, force=True)
    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["gateway_smoke_proven"] is True
    assert goose["self_hosted_smoke_proven"] is True
    assert goose.get("self_hosted_smoke_model") is None

    view = HarnessRegistryView.from_snapshot(result.snapshot)
    plan = view.self_hosted_plan(("goose",), MODEL)
    assert plan.gateway_model == MODEL
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    # An unproven harness still waits for its own gateway proof.
    with pytest.raises(
        ValueError,
        match=(
            "claude-code is awaiting a retained platform-gateway "
            "or self-hosted smoke run"
        ),
    ):
        view.self_hosted_plan(("claude-code",), MODEL)


@pytest.mark.parametrize(
    ("model_id", "name"),
    [
        (
            "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF",
            "self-hosted/unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF",
        ),
        ("gpt-oss:20b", "self-hosted/gpt-oss:20b"),
        ("/models/Qwen 3.8 (27b).gguf", "self-hosted/models/Qwen-3.8--27b-.gguf"),
    ],
)
def test_a_run_names_a_self_hosted_model_by_its_own_id(
    model_id: str, name: str
) -> None:
    from ge_core.models.model_shapes import (
        is_self_hosted_alias,
        is_self_hosted_model,
        names_self_hosted_model,
        self_hosted_canonical_model,
    )
    from ge_core.models.platform_gateway_providers import is_platform_gateway_model

    assert self_hosted_canonical_model(model_id) == name
    assert is_self_hosted_model(name) and names_self_hosted_model(name)
    # The fixed namespace is no provider's, so a server cannot claim a platform model.
    assert not is_platform_gateway_model(name)
    assert not is_self_hosted_alias(name) and names_self_hosted_model(ALIAS)


def test_a_self_hosted_model_id_with_no_usable_character_is_refused() -> None:
    from ge_core.models.model_shapes import self_hosted_canonical_model

    with pytest.raises(ValueError, match="no usable name"):
        self_hosted_canonical_model("///")
