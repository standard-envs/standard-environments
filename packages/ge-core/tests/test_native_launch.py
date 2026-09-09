import json
from datetime import UTC, datetime, timedelta

import pytest

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.native_launch import (
    NativeLaunchEvidence,
    NativeLaunchProfile,
    NativeLaunchRecord,
    NativeLaunchRefused,
    NativeLaunchRegistry,
    NativeLaunchRequest,
    load_native_launch_registry,
    resolve_native_launch,
)

NOW = datetime(2026, 9, 9, 18, tzinfo=UTC)
REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
IMAGE = "sha256:" + "a" * 64
TASK = "sha256:" + "b" * 64
ADAPTER = "c" * 64
MODEL = "openrouter/inclusionai/ling-3.0-flash-fin:free"


def make_profile(**changes):
    return NativeLaunchProfile(
        **{
            "harness": "archipelago-loop",
            "upstream_revision": REVISION,
            "adapter_sha256": ADAPTER,
            "task_digest": TASK,
            "task_tree_digest": "sha256:" + "e" * 64,
            "images": (("main", IMAGE),),
            "model": MODEL,
            "model_api_operation": "chat_completions",
            "environment": "docker",
            "agent_kwargs_json": '{"timeout_sec": 900}',
            **changes,
        }
    )


def make_request(**changes):
    return NativeLaunchRequest(
        **{
            "harness": "archipelago-loop",
            "adapter_sha256": ADAPTER,
            "task_digest": TASK,
            "images": (("main", IMAGE),),
            "model": MODEL,
            "model_api_operation": "chat_completions",
            "environment": "docker",
            **changes,
        }
    )


def test_profile_requires_retained_task_tree_and_binds_it_to_identity():
    original = make_profile()
    changed = make_profile(task_tree_digest="sha256:" + "f" * 64)
    assert original.profile_id != changed.profile_id
    payload = original.model_dump()
    del payload["task_tree_digest"]
    with pytest.raises(ValueError, match="task_tree_digest"):
        NativeLaunchProfile.model_validate(payload)


def make_record(profile=None, **evidence_changes):
    profile = profile or make_profile()
    evidence = NativeLaunchEvidence(
        **{
            "profile_id": profile.profile_id,
            "trial_id": "retained-integration-trial",
            "trial_result_digest": "sha256:" + "d" * 64,
            "recorded_at": NOW - timedelta(hours=1),
            "expires_at": NOW + timedelta(days=30),
            **evidence_changes,
        }
    )
    return NativeLaunchRecord(profile=profile, evidence=evidence)


def test_exact_pairing_produces_the_approved_harbor_configuration():
    registry = NativeLaunchRegistry(records=(make_record(),))
    profile = resolve_native_launch(registry, make_request(), now=NOW)
    assert profile.agent_entry() == {
        "name": "archipelago-loop",
        "import_path": "ge_core.benchmark_agents.archipelago:ArchipelagoLoopAgent",
        "model_name": MODEL,
        "kwargs": {"timeout_sec": 900},
    }


@pytest.mark.parametrize(
    "change",
    [
        {"task_digest": "sha256:" + "e" * 64},
        {"model": "openrouter/other-model"},
        {"adapter_sha256": "f" * 64},
        {"images": (("main", "sha256:" + "f" * 64),)},
        {"images": (("verifier", IMAGE),)},
        {"model_api_operation": "responses"},
        {"environment": "gcpbatch"},
        {"harness": "unknown-harness"},
    ],
)
def test_proof_does_not_transfer_to_a_changed_pairing(change):
    registry = NativeLaunchRegistry(records=(make_record(),))
    with pytest.raises(NativeLaunchRefused):
        resolve_native_launch(registry, make_request(**change), now=NOW)


def test_missing_profile_is_not_credentialless_permission():
    with pytest.raises(NativeLaunchRefused, match="profile"):
        resolve_native_launch(NativeLaunchRegistry(), make_request(), now=NOW)


def test_kwargs_and_image_order_do_not_change_content_identity():
    first = make_profile(
        images=(("main", IMAGE), ("verifier", "sha256:" + "d" * 64)),
        agent_kwargs_json=(
            '{"timeout_sec": 900, "agent_config_values": {"max_steps": 45}}'
        ),
    )
    second = make_profile(
        images=(("verifier", "sha256:" + "d" * 64), ("main", IMAGE)),
        agent_kwargs_json='{"agent_config_values":{"max_steps":45},"timeout_sec":900}',
    )
    assert first.profile_id == second.profile_id
    assert first.profile_id != make_profile().profile_id


def test_returned_configuration_cannot_mutate_profile_or_evidence_identity():
    profile = make_profile(agent_kwargs_json='{"agent_config_values":{"max_steps":45}}')
    identity = profile.profile_id
    entry = profile.agent_entry()
    entry["kwargs"]["agent_config_values"]["max_steps"] = 500
    assert profile.agent_entry()["kwargs"] == {"agent_config_values": {"max_steps": 45}}
    assert profile.profile_id == identity
    with pytest.raises(ValueError):
        profile.model = "openrouter/other-model"


def test_registry_round_trip_preserves_resolution():
    registry = NativeLaunchRegistry(records=(make_record(),))
    restored = NativeLaunchRegistry.model_validate_json(registry.model_dump_json())
    profile = resolve_native_launch(restored, make_request(), now=NOW)
    assert profile.agent_entry()["kwargs"] == json.loads('{"timeout_sec":900}')


def test_operator_registry_load_preserves_profile_evidence(tmp_path):
    registry = NativeLaunchRegistry(records=(make_record(),))
    path = tmp_path / "native-launches.json"
    path.write_text(registry.model_dump_json())
    loaded = load_native_launch_registry(path)
    assert (
        resolve_native_launch(loaded, make_request(), now=NOW).profile_id
        == registry.records[0].profile.profile_id
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"recorded_at": NOW + timedelta(seconds=1)},
        {"expires_at": NOW},
    ],
)
def test_future_and_expired_evidence_do_not_authorize_launch(changes):
    registry = NativeLaunchRegistry(records=(make_record(**changes),))
    with pytest.raises(NativeLaunchRefused, match="freshness"):
        resolve_native_launch(registry, make_request(), now=NOW)


def test_evidence_cannot_be_attached_to_different_profile_content():
    record = make_record()
    with pytest.raises(ValueError, match="identity"):
        NativeLaunchRecord(
            profile=make_profile(agent_kwargs_json='{"timeout_sec":901}'),
            evidence=record.evidence,
        )


def test_upstream_revision_is_checked_against_the_approved_binding():
    registry = NativeLaunchRegistry(
        records=(make_record(make_profile(upstream_revision="e" * 40)),)
    )
    with pytest.raises(NativeLaunchRefused, match="revision"):
        resolve_native_launch(registry, make_request(), now=NOW)


def test_responses_profile_cannot_claim_chat_completions_support():
    with pytest.raises(ValueError, match="operation"):
        make_profile(harness="archipelago-responses")


def test_responses_profile_resolves_only_for_its_native_operation():
    profile = make_profile(
        harness="archipelago-responses", model_api_operation="responses"
    )
    registry = NativeLaunchRegistry(records=(make_record(profile),))
    resolved = resolve_native_launch(
        registry,
        make_request(harness="archipelago-responses", model_api_operation="responses"),
        now=NOW,
    )
    assert (
        resolved.agent_entry()["import_path"]
        == "ge_core.benchmark_agents.archipelago:ArchipelagoResponsesAgent"
    )


def test_ambiguous_profiles_require_explicit_frozen_identity():
    first = make_profile()
    second = make_profile(agent_kwargs_json='{"timeout_sec":600}')
    registry = NativeLaunchRegistry(records=(make_record(first), make_record(second)))
    with pytest.raises(NativeLaunchRefused, match="ambiguous"):
        resolve_native_launch(registry, make_request(), now=NOW)
    resolved = resolve_native_launch(
        registry, make_request(profile_id=second.profile_id), now=NOW
    )
    assert resolved.agent_entry()["kwargs"] == {"timeout_sec": 600}
    with pytest.raises(NativeLaunchRefused, match="frozen"):
        resolve_native_launch(
            registry, make_request(profile_id="sha256:" + "e" * 64), now=NOW
        )


def test_expired_sibling_does_not_hide_a_current_profile():
    current = make_profile()
    expired = make_record(
        make_profile(agent_kwargs_json='{"timeout_sec":600}'), expires_at=NOW
    )
    registry = NativeLaunchRegistry(records=(expired, make_record(current)))
    assert resolve_native_launch(registry, make_request(), now=NOW).agent_entry()[
        "kwargs"
    ] == {"timeout_sec": 900}


def test_duplicate_records_are_rejected_at_the_trusted_registry_boundary():
    record = make_record()
    with pytest.raises(ValueError, match="duplicate"):
        NativeLaunchRegistry(records=(record, record))


@pytest.mark.parametrize(
    "images",
    [
        (("main", "runtime:latest"),),
        (("main", "runtime@sha256:xyz"),),
        (("main", IMAGE), ("main", IMAGE)),
        (("", IMAGE),),
    ],
)
def test_unpinned_or_ambiguous_images_are_rejected(images):
    with pytest.raises(ValueError):
        make_profile(images=images)


def test_cloud_profile_requires_remotely_addressable_images():
    with pytest.raises(ValueError, match="registry"):
        make_profile(environment="gcpbatch")
    profile = make_profile(
        environment="gcpbatch", images=(("main", "registry.example/runtime@" + IMAGE),)
    )
    assert profile.images == (("main", "registry.example/runtime@" + IMAGE),)


@pytest.mark.parametrize(
    "kwargs_json",
    [
        "[]",
        '{"timeout_sec":NaN}',
        '{"timeout_sec":Infinity}',
        '{"timeout_sec":1,"timeout_sec":2}',
        '{"import_path":"untrusted:Agent"}',
        '{"model_name":"other-model"}',
        '{"extra_env":{"OPENAI_API_KEY":"credential-value"}}',
        '{"orchestrator_extra_args":{"api_key":"credential-value"}}',
        '{"orchestrator_extra_args":{"extra_headers":{"Authorization":"credential-value"}}}',
        '{"orchestrator_extra_args":{"base_url":"https://untrusted.example"}}',
        '{"mcp_gateway_url":"https://user:password@service.example/mcp"}',
        '{"unrecognized_option":true}',
    ],
)
def test_profile_kwargs_reject_ambiguous_json_and_route_or_secret_overrides(
    kwargs_json,
):
    with pytest.raises(ValueError):
        make_profile(agent_kwargs_json=kwargs_json)


def test_missing_proof_and_invalid_evidence_lifetimes_are_rejected():
    with pytest.raises(ValueError):
        NativeLaunchRecord(profile=make_profile())
    with pytest.raises(ValueError, match="expiry"):
        make_record(recorded_at=NOW, expires_at=NOW)
    with pytest.raises(ValueError):
        make_record(recorded_at=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        make_record(trial_result_digest="not-a-digest")


def test_naive_current_time_is_not_silently_interpreted_as_utc():
    with pytest.raises(ValueError, match="timezone-aware"):
        resolve_native_launch(
            NativeLaunchRegistry(), make_request(), now=NOW.replace(tzinfo=None)
        )


@pytest.mark.parametrize(
    "binding", CUSTOM_AGENT_BINDINGS, ids=lambda binding: binding.name
)
def test_each_approved_binding_has_a_resolvable_launch_contract(binding):
    profile = make_profile(
        harness=binding.name,
        upstream_revision=binding.upstream_revision,
        model_api_operation=binding.model_api_operation,
        agent_kwargs_json="{}",
    )
    registry = NativeLaunchRegistry(records=(make_record(profile),))
    request = make_request(
        harness=binding.name, model_api_operation=binding.model_api_operation
    )
    assert resolve_native_launch(registry, request, now=NOW).agent_entry() == {
        "name": binding.name,
        "import_path": binding.import_path,
        "model_name": MODEL,
        "kwargs": {},
    }


@pytest.mark.parametrize(
    "harness, kwargs",
    [
        (
            "archipelago-loop",
            {
                "mcp_gateway_url": "http://127.0.0.1:8000/mcp",
                "orchestrator_extra_args": {"max_tokens": 512},
            },
        ),
        ("handbook-openhands", {"reasoning_effort": "low", "log_completions": True}),
        (
            "mcp-atlas-reference",
            {
                "sandbox_url": "http://sandbox:1984",
                "agent_options": {"extra_llm_params": {"max_tokens": 512}},
            },
        ),
        (
            "enterpriseops-react",
            {
                "provider": "vllm",
                "llm_options": {"max_tokens": 512},
                "gym_servers_config": [
                    {
                        "mcp_server_url": "http://gym:8000",
                        "auth_token_env": "GE_ENTERPRISEOPS_GYM_TOKEN_EMAIL",
                    }
                ],
            },
        ),
    ],
)
def test_nonsecret_native_generation_and_service_options_survive(harness, kwargs):
    profile = make_profile(harness=harness, agent_kwargs_json=json.dumps(kwargs))
    assert profile.agent_entry()["kwargs"] == kwargs


@pytest.mark.parametrize(
    "url",
    [
        "http://service/mcp?token=secret",
        "http://service/mcp#secret",
        "file:///etc/passwd",
        "http://user@service/mcp",
    ],
)
def test_service_urls_cannot_embed_auth_or_select_local_files(url):
    with pytest.raises(ValueError):
        make_profile(agent_kwargs_json=json.dumps({"mcp_gateway_url": url}))


def test_unknown_binding_cannot_be_loaded_as_a_trusted_profile():
    with pytest.raises(ValueError, match="binding"):
        make_profile(harness="unknown-harness")
