from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    discover_harness_registry,
)
from ge_core.harbor.native_admission import (
    admit_native_agents,
    freeze_native_agents,
    validate_frozen_native_agents,
)
from ge_core.harbor.native_launch import (
    NativeLaunchEvidence,
    NativeLaunchProfile,
    NativeLaunchRecord,
    NativeLaunchRefused,
    NativeLaunchRegistry,
)

MODEL = "openrouter/test-model"
TASK = "sha256:" + "a" * 64
IMAGES = (("main", "sha256:" + "b" * 64),)


@pytest.fixture(scope="module")
def gateway():
    original = HarnessRegistryView.from_snapshot(discover_harness_registry())
    return replace(
        original,
        rows=tuple(
            replace(row, gateway_smoke_proven=True, gateway_smoke_model=MODEL)
            for row in original.rows
        ),
    )


def profile(harness="archipelago-loop", **changes):
    binding = custom_agent_binding(harness)
    return NativeLaunchProfile(
        **{
            "harness": harness,
            "task_digest": TASK,
            "task_tree_digest": "sha256:" + "e" * 64,
            "images": IMAGES,
            "adapter_sha256": custom_agent_source_sha256(binding),
            "upstream_revision": binding.upstream_revision,
            "model": MODEL,
            "model_api_operation": binding.model_api_operation,
            "environment": "docker",
            "agent_kwargs_json": "{}",
            **changes,
        }
    )


def registry(*profiles):
    return NativeLaunchRegistry(
        records=tuple(
            NativeLaunchRecord(
                profile=item,
                evidence=NativeLaunchEvidence(
                    profile_id=item.profile_id,
                    trial_id="fixture-only",
                    trial_result_digest="sha256:" + "c" * 64,
                    recorded_at=datetime.now(UTC) - timedelta(minutes=1),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            )
            for item in profiles
        )
    )


def admit(profiles, gateway, **changes):
    return admit_native_agents(
        profiles,
        **{
            "task_digest": TASK,
            "images": IMAGES,
            "agents": ["archipelago-loop"],
            "models": [MODEL],
            "environment": "docker",
            "gateway_registry": gateway,
            "now": datetime.now(UTC),
            **changes,
        },
    )


def test_admission_uses_current_source_task_and_gateway_evidence(gateway):
    expected = profile()
    assert admit(registry(expected), gateway) == (expected,)


@pytest.mark.parametrize(
    "change",
    [
        {"task_digest": "sha256:" + "d" * 64},
        {"images": (("main", "sha256:" + "e" * 64),)},
        {"models": ["openrouter/other"]},
        {"models": []},
        {"environment": "gcpbatch"},
        {"gateway_registry": None},
    ],
)
def test_missing_or_changed_pairing_refuses_before_any_external_action(gateway, change):
    with pytest.raises(NativeLaunchRefused):
        admit(registry(profile()), gateway, **change)


def test_current_profile_does_not_replace_missing_gateway_proof(gateway):
    unproven = replace(
        gateway,
        rows=tuple(replace(row, gateway_smoke_proven=False) for row in gateway.rows),
    )
    with pytest.raises(NativeLaunchRefused, match="smoke"):
        admit(registry(profile()), unproven)


def test_builtin_only_selection_needs_no_native_registry_or_model(gateway):
    assert admit(NativeLaunchRegistry(), None, agents=["nop"], models=[]) == ()


def test_freezing_native_entries_preserves_builtins_and_original_config(gateway):
    item = profile("handbook-openhands", agent_kwargs_json='{"reasoning_effort":"low"}')
    admitted = admit(registry(item), gateway, agents=["handbook-openhands"])
    config = {
        "agents": [
            {"name": "nop"},
            {"name": "handbook-openhands", "model_name": "openai/" + MODEL},
        ],
        "tasks": [{"path": "task"}],
    }
    original = deepcopy(config)
    frozen = freeze_native_agents(config, admitted)
    assert config == original
    assert frozen["agents"][0] == {"name": "nop"}
    assert frozen["agents"][1] == {
        "name": "handbook-openhands",
        "import_path": item.agent_entry()["import_path"],
        "model_name": "openai/" + MODEL,
        "kwargs": {"reasoning_effort": "low"},
    }
    assert frozen["ge_native_launch"] == {
        "schema_version": 1,
        "profile_ids": [item.profile_id],
    }
    assert validate(frozen, registry(item), gateway) == admitted


def validate(config, profiles, gateway, **changes):
    return validate_frozen_native_agents(
        config,
        profiles,
        **{
            "task_digest": TASK,
            "images": IMAGES,
            "environment": "docker",
            "gateway_registry": gateway,
            "now": datetime.now(UTC),
            **changes,
        },
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("model_name", "openrouter/other"),
        ("import_path", "other:Agent"),
        ("kwargs", {"timeout_sec": 1}),
        ("env", {"OPENAI_API_KEY": "injected"}),
    ],
)
def test_frozen_native_entry_tampering_refuses(gateway, field, value):
    item = profile()
    frozen = freeze_native_agents(
        {"agents": [{"name": item.harness, "model_name": MODEL}]},
        admit(registry(item), gateway),
    )
    frozen["agents"][0][field] = value
    with pytest.raises(NativeLaunchRefused):
        validate(frozen, registry(item), gateway)


def test_retry_does_not_silently_adopt_a_replacement_profile(gateway):
    original = profile()
    frozen = freeze_native_agents(
        {"agents": [{"name": original.harness, "model_name": MODEL}]},
        admit(registry(original), gateway),
    )
    replacement = profile(agent_kwargs_json='{"timeout_sec":500}')
    with pytest.raises(NativeLaunchRefused, match="profile"):
        validate(frozen, registry(replacement), gateway)


def test_native_entry_without_frozen_receipt_cannot_reach_worker(gateway):
    with pytest.raises(NativeLaunchRefused, match="receipt"):
        validate(
            {"agents": [{"name": "archipelago-loop", "model_name": MODEL}]},
            registry(profile()),
            gateway,
        )
