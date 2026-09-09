import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ge_core.harbor import harness_registry
from ge_core.harbor.custom_agents import (
    CUSTOM_AGENT_BINDINGS,
    custom_agent_binding,
    custom_agent_source_sha256,
)
from ge_core.harbor.harness_registry import (
    GatewaySmokeProof,
    HarnessRegistryView,
    discover_harness_registry,
    gateway_smoke_proof_from_trial_result,
    refresh_harness_registry,
    write_harness_registry,
)
from ge_core.models.agent_roster import HARBOR_0_22_NATIVE_AGENT_NAMES
from ge_core.ports.gateway_route import GatewayProtocol

MODEL = "openrouter/inclusionai/ling-3.0-flash-fin:free"
BASE = "http://gateway:4000"


def native_proof(harness="archipelago-loop", **changes):
    binding = custom_agent_binding(harness)
    return GatewaySmokeProof(
        **{
            "recorded_at": datetime.now(UTC),
            "harness": harness,
            "harness_source_sha256": custom_agent_source_sha256(binding),
            "provider": "openrouter",
            "gateway_model": MODEL,
            "harbor_model": binding.gateway_channel.harbor_model(MODEL),
            "protocol": GatewayProtocol.OPENAI_COMPATIBLE,
            "harbor_source": harness_registry._current_source(),
            "trial_id": "fixture-trial",
            "trial_result_sha256": "sha256:" + "a" * 64,
            "model_api_operation": binding.model_api_operation,
            **changes,
        }
    )


def test_native_gateway_proof_round_trip_binds_operation_and_exact_model():
    proof = native_proof("archipelago-responses")
    assert GatewaySmokeProof.from_mapping(proof.as_mapping()) == proof
    snapshot = discover_harness_registry()
    harness_registry._apply_gateway_smoke_proofs(snapshot, (proof,))
    view = HarnessRegistryView.from_snapshot(snapshot)
    assert (
        view.platform_litellm_plan(("archipelago-responses",), MODEL).gateway_model
        == MODEL
    )
    with pytest.raises(ValueError, match="model"):
        view.platform_litellm_plan(("archipelago-responses",), "openrouter/other")


@pytest.mark.parametrize("operation", [None, "chat_completions"])
def test_responses_cannot_reuse_missing_or_chat_operation_proof(operation):
    if operation is None:
        with pytest.raises(ValueError, match="operation"):
            native_proof("archipelago-responses", model_api_operation=operation)
        return
    proof = native_proof("archipelago-responses", model_api_operation=operation)
    snapshot = discover_harness_registry()
    harness_registry._apply_gateway_smoke_proofs(snapshot, (proof,))
    view = HarnessRegistryView.from_snapshot(snapshot)
    with pytest.raises(ValueError, match="smoke"):
        view.platform_litellm_plan(("archipelago-responses",), MODEL)


def test_changed_native_source_does_not_apply_retained_proof():
    proof = native_proof(harness_source_sha256="e" * 64)
    snapshot = discover_harness_registry()
    harness_registry._apply_gateway_smoke_proofs(snapshot, (proof,))
    with pytest.raises(ValueError, match="smoke"):
        HarnessRegistryView.from_snapshot(snapshot).platform_litellm_plan(
            ("archipelago-loop",), MODEL
        )


def native_trial():
    binding = custom_agent_binding("archipelago-responses")
    return {
        "id": "fixture-native-trial",
        "finished_at": datetime.now(UTC).isoformat(),
        "exception_info": None,
        "agent_info": {
            "name": binding.name,
            "model_info": {
                "provider": "openrouter",
                "name": MODEL.removeprefix("openrouter/"),
            },
        },
        "config": {
            "agent": {
                "name": binding.name,
                "model_name": MODEL,
                "import_path": binding.import_path,
            }
        },
        "agent_result": {
            "metadata": {
                "upstream_revision": binding.upstream_revision,
                "native_source_sha256": custom_agent_source_sha256(binding),
                "model_api_operation": "responses",
            }
        },
    }


def test_native_result_proof_requires_recorded_runtime_identity():
    payload = json.dumps(native_trial()).encode()
    proof = gateway_smoke_proof_from_trial_result(
        payload,
        harness="archipelago-responses",
        gateway_model=MODEL,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
    )
    assert proof.model_api_operation == "responses"
    assert proof.harness_source_sha256 == custom_agent_source_sha256(
        custom_agent_binding("archipelago-responses")
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("native_source_sha256", None),
        ("native_source_sha256", "e" * 64),
        ("upstream_revision", "e" * 40),
        ("model_api_operation", "chat_completions"),
    ],
)
def test_native_result_proof_refuses_missing_or_changed_runtime_identity(field, value):
    trial = native_trial()
    trial["agent_result"]["metadata"][field] = value
    with pytest.raises(ValueError, match="native runtime"):
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="archipelago-responses",
            gateway_model=MODEL,
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )


def test_native_result_proof_refuses_redirected_import():
    trial = native_trial()
    trial["config"]["agent"]["import_path"] = "other:Agent"
    with pytest.raises(ValueError, match="import"):
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="archipelago-responses",
            gateway_model=MODEL,
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )


def test_registry_projects_custom_routes_without_changing_factory_inventory():
    now = datetime.now(UTC)
    snapshot = discover_harness_registry(generated_at=now)
    view = HarnessRegistryView.from_snapshot(snapshot)
    names = set(view.by_name())
    assert names == set(HARBOR_0_22_NATIVE_AGENT_NAMES) | {
        binding.name for binding in CUSTOM_AGENT_BINDINGS
    }
    for binding in CUSTOM_AGENT_BINDINGS:
        row = view.row_for(binding.name)
        assert row.source_sha256 == custom_agent_source_sha256(binding)
        assert row.gateway_channel == binding.gateway_channel
        assert (
            view.gateway_smoke_plan(binding.name, MODEL).delivery()
            == binding.gateway_channel
        )
        with pytest.raises(ValueError, match="retained LiteLLM smoke"):
            view.platform_litellm_plan((binding.name,), MODEL)


def test_custom_source_drift_invalidates_in_memory_route_planning(monkeypatch):
    view = HarnessRegistryView.from_snapshot(discover_harness_registry())
    monkeypatch.setattr(
        harness_registry, "custom_agent_source_sha256", lambda binding: "e" * 64
    )
    with pytest.raises(ValueError, match="source"):
        view.gateway_smoke_plan("archipelago-loop", MODEL)
    assert view.gateway_smoke_plan("codex", MODEL).gateway_model == MODEL


def test_cached_snapshot_refreshes_when_custom_source_changes(tmp_path, monkeypatch):
    path = tmp_path / "harnesses.json"
    first = refresh_harness_registry(path)
    monkeypatch.setattr(
        harness_registry, "custom_agent_source_sha256", lambda binding: "e" * 64
    )
    second = refresh_harness_registry(path)
    assert second.refreshed
    assert (
        first.view().row_for("archipelago-loop").source_sha256
        != second.view().row_for("archipelago-loop").source_sha256
    )


def test_missing_custom_source_does_not_remove_native_harbor_routes(monkeypatch):
    def missing(binding):
        raise FileNotFoundError("fixture missing packaged file")

    monkeypatch.setattr(harness_registry, "custom_agent_source_sha256", missing)
    view = HarnessRegistryView.from_snapshot(discover_harness_registry())
    with pytest.raises(ValueError, match="source"):
        view.gateway_smoke_plan("archipelago-loop", MODEL)
    assert view.gateway_smoke_plan("codex", MODEL).gateway_model == MODEL


@pytest.mark.parametrize("bad_row", [None, {}, {"name": []}])
def test_malformed_cached_rows_are_rebuilt_without_losing_native_routes(
    tmp_path, bad_row
):
    path = tmp_path / "harnesses.json"
    snapshot = discover_harness_registry()
    snapshot["harnesses"].append(bad_row)
    snapshot["digest"] = harness_registry._snapshot_digest(snapshot)
    write_harness_registry(path, snapshot)
    result = refresh_harness_registry(path)
    assert result.refreshed
    assert result.view().gateway_smoke_plan("codex", MODEL).gateway_model == MODEL


@pytest.mark.parametrize("binding", CUSTOM_AGENT_BINDINGS, ids=lambda row: row.name)
def test_native_delivery_preserves_gateway_model_and_explicit_credentials(binding):
    channel = binding.gateway_channel
    prefix = "openai/" if binding.name == "handbook-openhands" else ""
    assert channel.harbor_model(MODEL) == prefix + MODEL
    assert channel.runtime_env(key="scoped-test-key", base_url=BASE) == {
        "OPENAI_API_KEY": "scoped-test-key",
        "OPENAI_BASE_URL": BASE + "/v1",
    }
    assert channel.agent_kwargs_for(base_url=BASE, gateway_model=MODEL) == {}


@pytest.mark.parametrize("binding", CUSTOM_AGENT_BINDINGS, ids=lambda row: row.name)
def test_source_fingerprint_uses_installed_package_not_working_directory(
    binding, tmp_path, monkeypatch
):
    before = custom_agent_source_sha256(binding)
    monkeypatch.chdir(tmp_path)
    assert custom_agent_source_sha256(binding) == before
    assert len(bytes.fromhex(before)) == 32
    assert binding.source_paths
    assert all(
        not Path(path).is_absolute() and ".." not in Path(path).parts
        for path in binding.source_paths
    )


def test_source_fingerprint_binds_file_content_and_routing_declaration(tmp_path):
    binding = custom_agent_binding("archipelago-loop")
    for name in binding.source_paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("source fixture")
    before = custom_agent_source_sha256(binding, source_root=tmp_path)
    assert before == custom_agent_source_sha256(binding, source_root=tmp_path)
    (tmp_path / binding.source_paths[0]).write_text("changed source fixture")
    assert custom_agent_source_sha256(binding, source_root=tmp_path) != before
    changed = custom_agent_source_sha256(binding, source_root=tmp_path)
    assert (
        custom_agent_source_sha256(
            replace(binding, upstream_revision="a" * 40), source_root=tmp_path
        )
        != changed
    )
    assert (
        custom_agent_source_sha256(
            replace(binding, model_api_operation="responses"), source_root=tmp_path
        )
        != changed
    )
    other_channel = replace(binding.gateway_channel, base_url_suffix="")
    assert (
        custom_agent_source_sha256(
            replace(binding, gateway_channel=other_channel), source_root=tmp_path
        )
        != changed
    )


def test_missing_source_refuses_instead_of_hashing_an_empty_package(tmp_path):
    with pytest.raises(OSError):
        custom_agent_source_sha256(
            custom_agent_binding("archipelago-loop"), source_root=tmp_path
        )


def test_each_runtime_dependency_set_includes_wrapper_runner_and_recipe():
    required = {
        "archipelago-loop": {
            "archipelago.py",
            "archipelago_runner.py",
            "archipelago_recovery.py",
            "archipelago_delivery.py",
            "process_runtime.py",
            "install_archipelago.sh",
        },
        "handbook-openhands": {
            "handbook.py",
            "vendor/handbook_openhands_agent.py",
            "install_handbook.sh",
            "handbook-requirements.txt",
        },
        "mcp-atlas-reference": {
            "atlas.py",
            "atlas_runner.py",
            "process.py",
            "process_runtime.py",
            "install_atlas.sh",
        },
        "enterpriseops-react": {
            "enterpriseops.py",
            "enterpriseops_runner.py",
            "process.py",
            "process_runtime.py",
            "install_enterpriseops.sh",
            "enterpriseops_requirements.txt",
        },
    }
    for name, files in required.items():
        binding = custom_agent_binding(name)
        assert files <= set(binding.source_paths)


def test_gateway_channel_reaches_archipelago_native_proxy(tmp_path):
    from ge_core.benchmark_agents.archipelago import ArchipelagoLoopAgent

    channel = custom_agent_binding("archipelago-loop").gateway_channel
    agent = ArchipelagoLoopAgent(
        logs_dir=tmp_path,
        model_name=channel.harbor_model(MODEL),
        extra_env=channel.runtime_env(key="scoped-test-key", base_url=BASE),
    )
    assert agent.model_name == MODEL
    assert agent._runtime_env()["LITELLM_PROXY_API_BASE"] == BASE + "/v1"
    assert agent._runtime_env()["LITELLM_PROXY_API_KEY"] == "scoped-test-key"


def test_gateway_channel_reaches_atlas_native_handoff(tmp_path):
    from ge_core.benchmark_agents.atlas import MCPAtlasAgent

    channel = custom_agent_binding("mcp-atlas-reference").gateway_channel
    agent = MCPAtlasAgent(
        logs_dir=tmp_path,
        model_name=channel.harbor_model(MODEL),
        image="task-sandbox",
        sandbox_url="http://sandbox:1984",
        extra_env=channel.runtime_env(key="scoped-test-key", base_url=BASE),
    )
    assert agent.build_input("task")["request"]["model"] == MODEL
    assert agent.runtime_env()["LLM_BASE_URL"] == BASE
    assert agent.runtime_env()["LLM_API_KEY"] == "scoped-test-key"


def test_gateway_channel_reaches_enterpriseops_native_handoff(tmp_path):
    from ge_core.benchmark_agents.enterpriseops import EnterpriseOpsReactAgent

    channel = custom_agent_binding("enterpriseops-react").gateway_channel
    agent = EnterpriseOpsReactAgent(
        logs_dir=tmp_path,
        model_name=channel.harbor_model(MODEL),
        system_prompt="Policy",
        gym_servers_config=[
            {
                "mcp_server_name": "gym",
                "mcp_server_url": "http://gym:8000",
                "database_id": "task-owned-db",
            }
        ],
        extra_env=channel.runtime_env(key="scoped-test-key", base_url=BASE),
    )
    assert agent.build_input("task")["model"] == MODEL
    assert agent.runtime_env()["GE_ENTERPRISEOPS_LLM_BASE_URL"] == BASE + "/v1"
    assert agent.runtime_env()["GE_ENTERPRISEOPS_LLM_API_KEY"] == "scoped-test-key"
