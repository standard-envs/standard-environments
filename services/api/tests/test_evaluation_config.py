import json
from datetime import UTC, datetime
from importlib import import_module
from uuid import uuid4

import pytest

from ge_api.db.tables import Trial
from ge_api.services.evaluation_config import (
    evaluation_config,
    judge_credential_exposed_to_agent,
    judge_model_exposed_to_agent,
    public_reasoning_effort,
    retained_reasoning_effort,
    round_identity_digest,
    same_judge,
    same_judge_selectors,
    same_options,
)
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    litellm_byok_provider_for_model,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.launch_options import LaunchOptionRefused
from ge_core.harbor.provider_support import (
    gateway_channel_for,
)
from ge_core.models.credential import CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayProtocol, gateway_protocol_definition

# Preload Harbor's parser once before checking each agent's real record.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config  # noqa: F401
    from harbor.agents.factory import AgentFactory

evaluation_config_module = import_module("ge_api.services.evaluation_config")


def resolved_config(trial: dict, **kwargs):
    return evaluation_config(
        trial,
        credential_source=CredentialSource.BYO_API_KEY,
        **kwargs,
    )


def test_unresolved_configuration_uses_database_null() -> None:
    assert Trial.__table__.c.evaluation_config.type.none_as_null is True


def test_a_trials_continuation_is_not_part_of_a_launchs_options() -> None:
    """A trial records continuation only when its task continued, and no launch names
    it, so the same options match a continued record and a plain one."""
    options = {"reasoning_effort": "high"}
    ran_on = {**options, "continue_until_budget": True}

    assert same_options("codex", options, "", options)
    assert same_options("codex", options, "", ran_on)
    assert not same_options("codex", {"reasoning_effort": "low"}, "", options)
    assert not same_options("codex", options, "overlay", options)


def test_retained_reasoning_uses_the_reviewed_cross_provider_vocabulary() -> None:
    retained = {
        "agent_info": {"name": "antigravity-cli"},
        "config": {"agent": {"kwargs": {"reasoning_effort": "xhigh"}}},
    }
    arbitrary = {
        "agent_info": {"name": "antigravity-cli"},
        "config": {"agent": {"kwargs": {"reasoning_effort": "secret"}}},
    }

    assert retained_reasoning_effort(retained) == "xhigh"
    assert retained_reasoning_effort(arbitrary) is None
    assert (
        public_reasoning_effort(
            harness="claude-code", kwargs={"reasoning_effort": "max"}
        )
        == "max"
    )
    claude_tier = {
        "agent_info": {"name": "claude-code"},
        "config": {"agent": {"kwargs": {"reasoning_effort": "max"}}},
    }
    assert retained_reasoning_effort(claude_tier) == "max"
    assert public_reasoning_effort(harness="codex", kwargs=None) == "provider_default"
    assert public_reasoning_effort(harness=None, kwargs={}) is None


@pytest.mark.parametrize(
    "error",
    [
        ImportError("agent unavailable"),
        ValueError("agent unavailable"),
        LaunchOptionRefused("agent unavailable"),
    ],
)
def test_public_reasoning_uses_global_vocabulary_when_harness_options_are_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    unavailable: list[str] = []

    def unavailable_options(_harness: str) -> list[object]:
        unavailable.append(_harness)
        raise error

    monkeypatch.setattr(
        evaluation_config_module,
        "user_facing_launch_options",
        unavailable_options,
    )

    assert (
        public_reasoning_effort(
            harness="custom-agent", kwargs={"reasoning_effort": "high"}
        )
        == "high"
    )
    assert unavailable == ["custom-agent"]


def payload(*, effort: str | None = "high", version: str | None = "1.2.3") -> dict:
    kwargs = {"max_turns": 12}
    if effort is not None:
        kwargs["reasoning_effort"] = effort
    return {
        "agent_info": {
            "name": "claude-code",
            "version": version,
            "model_info": {"provider": "anthropic", "name": "claude-sonnet-5"},
        },
        "config": {
            "agent": {
                "kwargs": kwargs,
            }
        },
    }


def retained_config_payload() -> dict:
    trial = payload()
    trial["config"]["agent"].update(
        {
            "name": "claude-code",
            "model_name": "anthropic/claude-sonnet-5",
            "import_path": None,
            "n_concurrent": None,
            "concurrency_group": None,
            "skills": [],
            "override_timeout_sec": None,
            "override_setup_timeout_sec": None,
            "max_timeout_sec": None,
            "resume_trajectory": False,
            "load_trajectory": None,
            "extra_allowed_hosts": [],
            "env": {"ANTHROPIC_API_KEY": "[redacted:anthropic-api-key]"},
            "mcp_servers": [],
        }
    )
    return trial


def test_default_retained_agent_controls_remain_comparable() -> None:
    projected = resolved_config(retained_config_payload())

    assert projected is not None
    assert projected[0]["agent_options"] == {
        "max_turns": 12,
        "reasoning_effort": "high",
    }
    assert "ANTHROPIC_API_KEY" not in str(projected[0])
    assert "redacted" not in str(projected[0])

    placeholder = retained_config_payload()
    placeholder["config"]["agent"]["env"]["ANTHROPIC_API_KEY"] = "${ANTHROPIC_API_KEY}"
    projected_placeholder = resolved_config(placeholder)
    assert projected_placeholder is not None
    assert "ANTHROPIC_API_KEY" not in str(projected_placeholder[0])


def _runner_update_switches(tmp_path, harness: str) -> tuple[dict, dict]:
    """The agent and verifier env the runner writes for `harness` with no credential:
    each CLI's update switch, from `LocalHarborRunner._credential_channels`."""
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    spec = JobSpec(job_id=uuid4(), harbor_job_config={"agents": [{"name": harness}]})
    agent, verifier = LocalHarborRunner(
        tmp_path, harbor_bin="true"
    )._credential_channels(spec, tmp_path / str(spec.job_id))
    return dict(agent.per_agent[harness]["env"]), dict(verifier.env)


def test_a_trial_with_the_runners_update_switches_stays_comparable(tmp_path) -> None:
    """The runner adds each CLI's update switch to the agent and verifier env; a trial
    carrying them resolves as one without, on a direct key and on the gateway route."""
    agent_switch, verifier_switches = _runner_update_switches(tmp_path, "claude-code")
    assert agent_switch and verifier_switches

    trial = retained_config_payload()
    trial["config"]["agent"]["env"].update(agent_switch)
    trial["config"]["verifier"] = {"env": verifier_switches}
    projected = resolved_config(trial)
    assert projected is not None
    assert projected == resolved_config(retained_config_payload())

    gateway = retained_config_payload()
    channel = gateway_channel_for("claude-code")
    agent_env = channel.runtime_env(key="unused", base_url="https://gateway.test")
    agent_env[channel.api_key_env] = "[redacted:anthropic-api-key]"
    gateway["config"]["agent"]["env"] = {**agent_env, **agent_switch}
    verifier_channel = gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE)
    verifier_env = verifier_channel.runtime_env(
        key="unused", base_url="https://gateway.test"
    )
    verifier_env[verifier_channel.api_key_env] = "[redacted:openai-api-key]"
    gateway["config"]["verifier"] = {"env": {**verifier_env, **verifier_switches}}
    assert (
        evaluation_config(
            gateway,
            credential_source=CredentialSource.OWNER_KEYS,
            uses_gateway_route=True,
        )
        is not None
    )


def test_a_verifier_with_the_runners_litellm_and_minimum_version_env_is_retained() -> (
    None
):
    """A verifier carrying the runner's `VERIFIER_RUNNER_ENV` names keeps its
    configuration; an agent carrying them does not."""
    judge = {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-haiku-5-5"}
    trial = payload()
    trial["config"]["verifier"] = {
        "env": {
            **judge,
            "LITELLM_DROP_PARAMS": "true",
            "REWARDKIT_JUDGE_MIN_VERSION": "2.1.296",
            "REWARDKIT_JUDGE_MIN_ARTIFACTS": json.dumps(
                {"x86_64": {"url": "https://example.test/claude.tgz"}}
            ),
        }
    }
    options = {
        "judge_env": judge,
        "judge_credential_source": CredentialSource.BYO_API_KEY,
    }

    assert resolved_config(trial, **options) is not None

    on_agent = json.loads(json.dumps(trial))
    on_agent["config"]["agent"].setdefault("env", {})["LITELLM_DROP_PARAMS"] = "true"
    assert resolved_config(on_agent, **options) is None


def test_non_default_agent_controls_leave_configuration_unresolved() -> None:
    controls = (
        ("skills", ["reviewer"]),
        ("mcp_servers", [{"name": "clock"}]),
        ("extra_allowed_hosts", ["example.com"]),
        ("resume_trajectory", True),
        ("load_trajectory", "trajectory.json"),
        ("override_timeout_sec", 60),
        ("override_setup_timeout_sec", 60),
        ("max_timeout_sec", 600),
    )
    for name, value in controls:
        trial = retained_config_payload()
        trial["config"]["agent"][name] = value

        assert resolved_config(trial) is None


def test_non_default_top_level_controls_leave_configuration_unresolved() -> None:
    controls = (
        ("extra_instruction_paths", ["instructions.md"]),
        ("extra_instructions", ["change the task"]),
        ("agent_timeout_multiplier", 2.0),
        ("timeout_multiplier", 2.0),
        ("artifacts", ["secret.txt"]),
        ("user_agent", "custom-runner"),
    )
    for name, value in controls:
        trial = retained_config_payload()
        trial["config"][name] = value

        assert resolved_config(trial) is None


def test_non_default_environment_controls_leave_configuration_unresolved() -> None:
    trial = retained_config_payload()
    trial["config"]["environment"] = {
        "type": "docker",
        "override_cpus": 8,
    }

    assert resolved_config(trial) is None


def test_source_build_environment_projects_no_private_values() -> None:
    trial = retained_config_payload()
    job_id = uuid4()
    trial["config"]["environment"] = {
        "type": "docker",
        "import_path": "ge_core.harbor.source_environment:SourceDockerEnvironment",
        "kwargs": {
            "source_build_state": f"/var/lib/ge/.image-builds/{job_id}",
            "source_build_images": {"base": "registry.example/base@sha256:abc"},
            "source_build_registry_hosts": ["registry.example"],
            "source_build_gcp_registry_host": None,
            "source_build_registry_token_path": "/tmp/private-token",
        },
    }

    projected = resolved_config(trial)

    assert projected is not None
    assert projected[0]["environment"] == {"type": "docker", "source_build": True}
    assert "/var/lib/ge/jobs" not in str(projected[0])
    assert "registry.example" not in str(projected[0])
    assert "private-token" not in str(projected[0])


@pytest.mark.parametrize("owns", [True, False])
def test_a_job_owned_daemon_is_not_part_of_the_identity(owns) -> None:
    """The Batch lane marks its daemon as the job's own; where the build ran is no
    part of the run's identity, and any other value is refused."""
    trial = retained_config_payload()
    trial["config"]["environment"] = {
        "type": "docker",
        "import_path": "ge_core.harbor.source_environment:SourceDockerEnvironment",
        "kwargs": {
            "source_build_state": f"/var/lib/ge/.image-builds/{uuid4()}",
            "source_build_images": {},
            "source_build_registry_hosts": [],
            "source_build_gcp_registry_host": None,
            "source_build_registry_token_path": None,
            "source_build_owns_daemon": owns,
        },
    }

    projected = resolved_config(trial)

    if owns:
        assert projected is not None
        assert projected[0]["environment"] == {"type": "docker", "source_build": True}
    else:
        assert projected is None


def test_pinned_environment_projects_as_the_default_docker_identity() -> None:
    """Pinning an alias to the digest already frozen at submit changes no result,
    so a pinned trial keeps the identity and digest of a plain Docker one."""
    trial = retained_config_payload()
    plain = resolved_config(trial)
    pinned_ref = "docker.io/oven/bun@sha256:" + "fd" * 32
    trial["config"]["environment"] = {
        "type": "docker",
        "import_path": "ge_core.harbor.pinned_environment:PinnedDockerEnvironment",
        "kwargs": {"frozen_images": {"oven/bun:1.2.15-debian": pinned_ref}},
    }

    projected = resolved_config(trial)

    assert projected is not None and plain is not None
    assert projected[0]["environment"] == {"type": "docker", "source_build": False}
    assert projected[1] == plain[1]
    assert "oven/bun" not in str(projected[0])


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"frozen_images": {"alias:1": "docker.io/oven/bun:latest"}},
        {"frozen_images": {"alias:1": 7}},
        {"frozen_images": ["alias:1"]},
        {"frozen_images": {}, "platform_option": "x"},
    ],
)
def test_an_unsafe_pinned_environment_is_rejected(kwargs: dict) -> None:
    """Only the runner's own shape passes: one map of aliases to pinned digests."""
    trial = retained_config_payload()
    trial["config"]["environment"] = {
        "type": "docker",
        "import_path": "ge_core.harbor.pinned_environment:PinnedDockerEnvironment",
        "kwargs": kwargs,
    }
    assert resolved_config(trial) is None


def test_default_environment_is_projected_and_unsafe_source_build_is_rejected() -> None:
    trial = retained_config_payload()
    projected = resolved_config(trial)
    assert projected is not None
    assert projected[0]["environment"] == {"type": "docker", "source_build": False}

    trial["config"]["environment"] = {"type": "gke"}
    non_docker = resolved_config(trial)
    assert non_docker is not None
    assert non_docker[0]["environment"] == {"type": "gke", "source_build": False}
    assert non_docker[1] != projected[1]

    unsafe_environments = (
        {"type": "docker", "force_build": True},
        {"type": "docker", "import_path": "contributor.module:Environment"},
        {
            "type": "docker",
            "import_path": "ge_core.harbor.source_environment:SourceDockerEnvironment",
            "kwargs": {"source_build_state": "/tmp/state"},
        },
        {
            "type": "docker",
            "import_path": "ge_core.harbor.source_environment:SourceDockerEnvironment",
            "kwargs": {
                "source_build_state": "relative/state",
                "source_build_images": {},
                "source_build_registry_hosts": [],
                "source_build_gcp_registry_host": None,
                "source_build_registry_token_path": None,
            },
        },
        {
            "type": "docker",
            "import_path": "ge_core.harbor.source_environment:SourceDockerEnvironment",
            "kwargs": {
                "source_build_state": "/tmp/state",
                "source_build_images": {},
                "source_build_registry_hosts": [],
                "source_build_gcp_registry_host": None,
                "source_build_registry_token_path": None,
                "extra": "unsafe",
            },
        },
    )
    for environment in unsafe_environments:
        trial["config"]["environment"] = environment
        assert resolved_config(trial) is None


def test_platform_gateway_route_env_is_admitted_without_becoming_identity() -> None:
    trial = retained_config_payload()
    trial["config"]["agent"]["env"] = {
        "ANTHROPIC_API_KEY": "[redacted:anthropic-api-key]",
        "ANTHROPIC_BASE_URL": "https://gateway.example.test",
    }
    verifier_channel = gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE)
    verifier_env = verifier_channel.runtime_env(
        key="unused", base_url="https://gateway.example.test"
    )
    verifier_env[verifier_channel.api_key_env] = "[redacted:openai-api-key]"
    trial["config"]["verifier"] = {"env": verifier_env}

    projected = evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        uses_gateway_route=True,
    )

    assert projected is not None
    assert "ANTHROPIC_BASE_URL" not in str(projected[0])
    assert "gateway.example.test" not in str(projected[0])

    assert resolved_config(trial) is None


def test_gateway_route_provenance_is_independent_of_credential_source() -> None:
    trial = retained_config_payload()
    channel = gateway_channel_for("claude-code")
    agent_env = channel.runtime_env(key="unused", base_url="https://gateway.test")
    agent_env[channel.api_key_env] = "[redacted:anthropic-api-key]"
    trial["config"]["agent"]["model_name"] = "anthropic/claude-sonnet-5"
    trial["config"]["agent"]["env"] = agent_env

    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_API_KEY,
            uses_gateway_route=True,
        )
        is not None
    )
    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_API_KEY,
            uses_gateway_route=False,
        )
        is None
    )


def test_gateway_judge_requires_persisted_route() -> None:
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-sonnet-5"
    route_judge = {
        "REWARDKIT_JUDGE": "openai/cheaperinference/gpt-5.5",
    }
    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_API_KEY,
            judge_env=route_judge,
            uses_gateway_route=False,
        )
        is None
    )
    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_API_KEY,
            judge_env=route_judge,
            uses_gateway_route=True,
        )
        is not None
    )


def test_a_saved_key_judge_records_its_gateway_env_without_an_agent_route() -> None:
    """A saved-key judge's verifier channel is recorded when the agent has no route."""
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-sonnet-5"
    trial["config"]["verifier"] = {
        "env": {
            "OPENAI_API_KEY": "[redacted:credential]",
            "OPENAI_BASE_URL": "https://gateway.example/v1",
            "REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5",
        }
    }

    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_API_KEY,
            judge_credential_source=CredentialSource.BYO_API_KEY,
            judge_env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
            uses_gateway_route=False,
        )
        is not None
    )


_API_JUDGE = "openai/byok/anthropic/claude-haiku-5-5"
_API_JUDGE_ROWS = {"REWARDKIT_JUDGE": _API_JUDGE, "REWARDKIT_JUDGE_EFFORT": "medium"}


def _api_judge_trial(model: str | None) -> dict:
    """A trial a saved-key API judge graded, with the grader env the runner writes."""
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-sonnet-5"
    env = {
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "DISABLE_AUTOUPDATER": "1",
        "LITELLM_DROP_PARAMS": "true",
        "OPENAI_API_KEY": "[redacted:credential]",
        "OPENAI_BASE_URL": "https://gateway.example/v1",
        **_API_JUDGE_ROWS,
    }
    if model is not None:
        env["REWARDKIT_MODEL"] = model
    trial["config"]["verifier"] = {"env": env}
    return trial


def _api_judge_record(
    trial: dict, judge_rows: dict[str, str] | None
) -> tuple[dict[str, object], str] | None:
    """The record of an API-judge trial whose job kept *judge_rows* (None: no rows)."""
    return evaluation_config(
        trial,
        credential_source=CredentialSource.BYO_API_KEY,
        judge_credential_source=CredentialSource.BYO_API_KEY,
        judge_env=judge_rows,
        uses_gateway_route=False,
    )


@pytest.mark.parametrize("judge_rows", [_API_JUDGE_ROWS, None])
def test_an_api_judge_keeps_its_record_when_the_runner_fills_its_model(
    judge_rows: dict[str, str] | None,
) -> None:
    """The runner fills REWARDKIT_MODEL with an API judge's selector: same record,
    whether the job kept its judge rows or the grader env alone names the judge."""
    before_the_fill = _api_judge_record(_api_judge_trial(None), judge_rows)
    filled = _api_judge_record(_api_judge_trial(_API_JUDGE), judge_rows)

    assert before_the_fill is not None
    assert filled == before_the_fill


def test_a_grader_model_the_job_never_named_is_not_the_runners_fill() -> None:
    """Only the judge's own selector is the fill; any other model stays unrecorded."""
    other = "openai/byok/anthropic/claude-opus-5-5"

    assert _api_judge_record(_api_judge_trial(other), _API_JUDGE_ROWS) is None


@pytest.mark.parametrize(
    ("hosts", "resolved"),
    [(["gateway.example"], True), (["gateway.example", "other.example"], False)],
)
def test_a_gateway_judge_may_add_only_its_one_host(
    hosts: list[str], resolved: bool
) -> None:
    """The runner adds the judge's gateway host; a second host is not the runner's."""
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-sonnet-5"
    trial["config"]["verifier"] = {
        "extra_allowed_hosts": hosts,
        "env": {
            "OPENAI_API_KEY": "[redacted:credential]",
            "OPENAI_BASE_URL": "https://gateway.example/v1",
            "REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5",
        },
    }

    result = evaluation_config(
        trial,
        credential_source=CredentialSource.BYO_API_KEY,
        judge_credential_source=CredentialSource.BYO_API_KEY,
        judge_env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
        uses_gateway_route=False,
    )

    assert (result is not None) is resolved


def test_additional_gateway_judge_model_exposure_requires_comparability() -> None:
    fresh_job = {"agents": [{"name": "claude-code"}]}
    grader_job = {"source_jobs": [{"source_job_id": "job"}]}
    assert judge_model_exposed_to_agent(
        fresh_job, model="openai/agent", judge_model="openai/judge"
    )
    assert not judge_model_exposed_to_agent(
        fresh_job, model="openai/agent", judge_model="openai/agent"
    )
    assert not judge_model_exposed_to_agent(
        grader_job, model="openai/agent", judge_model="openai/judge"
    )
    assert (
        evaluation_config(
            payload(),
            credential_source=CredentialSource.BYO_API_KEY,
            judge_model_exposed=True,
        )
        is None
    )


@pytest.mark.parametrize(
    "credential_source", (CredentialSource.OWNER_KEYS, CredentialSource.BYO_API_KEY)
)
@pytest.mark.parametrize("harness", ("kimi-code", "grok-build", "openclaw", "vibe"))
def test_platform_gateway_env_requires_the_complete_channel_shape(
    harness: str, credential_source: CredentialSource
) -> None:
    channel = gateway_channel_for(harness)
    gateway_model = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    agent_env = channel.runtime_env(key="unused", base_url="https://gateway.test")
    agent_env[channel.api_key_env] = f"${{{channel.api_key_env}}}"
    trial = {
        "agent_info": {
            "name": harness,
            "version": "0.22.0",
            "model_info": {
                "provider": channel.harbor_provider,
                "name": channel.reported_model(gateway_model),
            },
        },
        "config": {
            "agent": {
                "name": harness,
                "model_name": channel.harbor_model(gateway_model),
                "env": agent_env,
                "kwargs": channel.agent_kwargs_for(
                    base_url="https://gateway.test", gateway_model=gateway_model
                ),
            }
        },
    }
    assert evaluation_config(
        trial,
        credential_source=credential_source,
        uses_gateway_route=True,
    )

    required_keys = [channel.base_url_env, channel.api_key_env]
    if channel.extra_env:
        required_keys.append(next(iter(channel.extra_env)))
    for key in required_keys:
        incomplete = {**agent_env}
        incomplete.pop(key)
        trial["config"]["agent"]["env"] = incomplete
        assert (
            evaluation_config(
                trial,
                credential_source=credential_source,
                uses_gateway_route=True,
            )
            is None
        )


@pytest.mark.parametrize("harness", ("kimi-code", "grok-build", "openclaw", "vibe"))
def test_fixed_gateway_injections_are_validated_without_becoming_identity(
    harness: str,
) -> None:
    gateway_model = "openrouter/inclusionai/ling-3.0-flash-fin:free"
    channel = gateway_channel_for(harness)
    verifier_channel = gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE)
    agent_env = channel.runtime_env(key="unused", base_url="https://gateway.test")
    agent_env[channel.api_key_env] = (
        f"[redacted:{channel.api_key_env.lower().replace('_', '-')}]"
    )
    verifier_env = verifier_channel.runtime_env(
        key="unused", base_url="https://gateway.test"
    )
    verifier_env[verifier_channel.api_key_env] = (
        f"[redacted:{verifier_channel.api_key_env.lower().replace('_', '-')}]"
    )
    trial = {
        "agent_info": {
            "name": harness,
            "version": "0.22.0",
            "model_info": {
                "provider": channel.harbor_provider,
                "name": channel.reported_model(gateway_model),
            },
        },
        "config": {
            "agent": {
                "name": harness,
                "model_name": channel.harbor_model(gateway_model),
                "env": agent_env,
                "kwargs": channel.agent_kwargs_for(
                    base_url="https://gateway.test", gateway_model=gateway_model
                ),
            },
            "verifier": {"env": verifier_env},
        },
    }

    projected = evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        uses_gateway_route=True,
    )

    assert projected is not None
    assert projected[0]["agent_options"] == {}
    assert "gateway.test" not in str(projected[0])
    if channel.extra_env:
        tampered_env = next(iter(channel.extra_env))
        trial["config"]["agent"]["env"][tampered_env] = "contributor-value"
        assert (
            evaluation_config(
                trial,
                credential_source=CredentialSource.OWNER_KEYS,
                uses_gateway_route=True,
            )
            is None
        )
    elif channel.agent_kwargs:
        tampered_kwarg = next(iter(channel.agent_kwargs))
        trial["config"]["agent"]["kwargs"][tampered_kwarg] = "contributor-value"
        assert (
            evaluation_config(
                trial,
                credential_source=CredentialSource.OWNER_KEYS,
                uses_gateway_route=True,
            )
            is None
        )


@pytest.mark.parametrize(
    ("harness", "provider", "model", "path_name", "filename"),
    (
        ("codex", "openai", "gpt-5.5", "CODEX_AUTH_JSON_PATH", "codex-auth.json"),
        (
            "antigravity-cli",
            "antigravity",
            "gemini-3.8-flash-high",
            "AGY_AUTH_JSON_PATH",
            "agy-auth.json",
        ),
    ),
)
def test_runner_owned_oauth_paths_are_admitted_only_for_the_matching_route(
    harness: str,
    provider: str,
    model: str,
    path_name: str,
    filename: str,
) -> None:
    path = f"/var/lib/ge/jobs/{uuid4()}/secrets/{filename}"
    trial = {
        "agent_info": {
            "name": harness,
            "version": "0.22.0",
            "model_info": {"provider": provider, "name": model},
        },
        "config": {
            "agent": {
                "name": harness,
                "model_name": f"{provider}/{model}",
                "env": {path_name: path},
            }
        },
    }

    assert (
        evaluation_config(trial, credential_source=CredentialSource.BYO_OAUTH)
        is not None
    )
    assert (
        evaluation_config(trial, credential_source=CredentialSource.BYO_API_KEY) is None
    )
    trial["config"]["agent"]["env"][path_name] = f"/contributor/secrets/{filename}"
    assert (
        evaluation_config(trial, credential_source=CredentialSource.BYO_OAUTH) is None
    )


@pytest.mark.parametrize(
    (
        "harness",
        "version",
        "provider_name",
        "model",
        "path_name",
        "credential_provider",
        "wrong_provider",
        "masked_path",
    ),
    (
        (
            "codex",
            "0.22.0",
            "openai",
            "gpt-5.5",
            "CODEX_AUTH_JSON_PATH",
            CredentialProvider.OPENAI,
            CredentialProvider.ANTIGRAVITY,
            "/var****son",
        ),
        (
            "antigravity-cli",
            "1.1.28",
            "antigravity",
            "gemini-3.8-flash-high",
            "AGY_AUTH_JSON_PATH",
            CredentialProvider.ANTIGRAVITY,
            CredentialProvider.OPENAI,
            "/wor****son",
        ),
    ),
)
def test_masked_runner_oauth_path_needs_the_harness_own_provider(
    harness: str,
    version: str,
    provider_name: str,
    model: str,
    path_name: str,
    credential_provider: CredentialProvider,
    wrong_provider: CredentialProvider,
    masked_path: str,
) -> None:
    """A deleted binding means the harness's one provider; another provider refuses."""
    trial = {
        "agent_info": {
            "name": harness,
            "version": version,
            "model_info": {"provider": provider_name, "name": model},
        },
        "config": {
            "agent": {
                "name": harness,
                "model_name": f"{provider_name}/{model}",
                "env": {path_name: masked_path},
                "kwargs": {},
            }
        },
    }

    assert (
        evaluation_config(trial, credential_source=CredentialSource.BYO_OAUTH)
        is not None
    )
    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_OAUTH,
            agent_credential_provider=wrong_provider,
        )
        is None
    )
    for invalid_path in (
        "/abcdefghij",
        "wor****son/",
        "/wor**son",
        "****",
        "/tmp/not-runner-owned.json",
    ):
        trial["config"]["agent"]["env"][path_name] = invalid_path
        assert (
            evaluation_config(
                trial,
                credential_source=CredentialSource.BYO_OAUTH,
                agent_credential_provider=credential_provider,
            )
            is None
        )
    trial["config"]["agent"]["env"][path_name] = masked_path
    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.BYO_API_KEY,
            agent_credential_provider=credential_provider,
        )
        is None
    )
    projected = evaluation_config(
        trial,
        credential_source=CredentialSource.BYO_OAUTH,
        agent_credential_provider=credential_provider,
    )

    assert projected is not None
    assert projected[0]["model_name"] == model
    assert path_name not in str(projected[0])


def test_unknown_agent_controls_and_non_placeholder_env_are_unresolved() -> None:
    unknown = retained_config_payload()
    unknown["config"]["agent"]["execution_mode"] = "custom"
    assert resolved_config(unknown) is None

    exposed = retained_config_payload()
    exposed["config"]["agent"]["env"]["ANTHROPIC_API_KEY"] = "secret-value"
    assert resolved_config(exposed) is None

    mismatched = retained_config_payload()
    mismatched["config"]["agent"]["env"]["ANTHROPIC_API_KEY"] = "${OPENAI_API_KEY}"
    assert resolved_config(mismatched) is None


def test_agent_name_must_match_the_recorded_harness() -> None:
    trial = retained_config_payload()
    trial["config"]["agent"]["name"] = "other-agent"

    assert resolved_config(trial) is None


def test_configuration_is_stable_and_keeps_admitted_options() -> None:
    configured = payload()
    first = resolved_config(
        configured,
        judge_env={"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.5"},
        judge_credential_source=CredentialSource.BYO_API_KEY,
    )
    second = resolved_config(
        configured,
        judge_env={"REWARDKIT_MODEL": "gpt-5.5", "REWARDKIT_JUDGE": "codex"},
        judge_credential_source=CredentialSource.BYO_API_KEY,
    )

    assert first == second
    assert first is not None
    document, digest = first
    assert document["reasoning_effort"] == "high"
    assert document["agent_options"] == {"max_turns": 12, "reasoning_effort": "high"}
    assert digest.startswith("sha256:")


def test_verifier_entries_the_runner_fills_for_a_task_keep_the_identity() -> None:
    """A task secret under the task's own key and an unused judge name, as Harbor's
    `templatize_sensitive_env` stores them, keep the run comparable (b0407d05)."""
    from harbor.utils.env import templatize_sensitive_env

    judge = {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-haiku-5-5"}
    trial = payload()
    trial["config"]["verifier"] = {
        "env": templatize_sensitive_env(
            {
                **judge,
                "ANTHROPIC_API_KEY": "sk-ant-api03-" + "Bd7Qx2m" * 8,
                "AGY_AUTH_JSON_PATH": "",
                "CLAUDE_CODE_OAUTH_TOKEN": "",
                "GA_JUDGE_KEY": "hf_" + "Kq3Zr8Tn" * 5,
            }
        )
    }
    options = {
        "judge_env": judge,
        "judge_credential_source": CredentialSource.BYO_API_KEY,
    }

    assert resolved_config(trial, **options) is not None

    unknown = json.loads(json.dumps(trial))
    unknown["config"]["verifier"]["env"]["GRADER_MODE"] = "lenient"
    assert resolved_config(unknown, **options) is None

    lacked = json.loads(json.dumps(trial))
    lacked["config"]["verifier"]["env"]["REWARDKIT_MODEL"] = ""
    assert resolved_config(lacked, **options) is None

    # A CLI judge has no runner fill: a model its job never named stays unrecorded.
    unnamed = {**options, "judge_env": {"REWARDKIT_JUDGE": "claude-code"}}
    assert resolved_config(trial, **unnamed) is None


def test_untracked_agent_options_leave_configuration_unresolved() -> None:
    trial = payload()
    trial["config"]["agent"]["kwargs"]["permission_mode"] = "dangerously-public-secret"

    assert resolved_config(trial) is None


def test_malformed_agent_options_leave_configuration_unresolved() -> None:
    malformed = payload()
    malformed["config"]["agent"]["kwargs"] = "invalid"

    assert resolved_config(malformed) is None


def test_absent_effort_is_the_provider_default() -> None:
    projected = resolved_config(payload(effort=None))

    assert projected is not None
    assert projected[0]["reasoning_effort"] == "provider_default"


def test_admitted_options_are_canonicalized_or_rejected() -> None:
    spelled = payload()
    spelled["config"]["agent"]["kwargs"]["max_turns"] = "0012"
    projected = resolved_config(spelled)

    assert projected is not None
    assert projected[0]["agent_options"]["max_turns"] == 12

    nested = payload()
    nested["config"]["agent"]["kwargs"]["max_turns"] = {"not": "scalar"}
    assert resolved_config(nested) is None

    excessive = payload()
    excessive["config"]["agent"]["kwargs"]["max_turns"] = 10_000_001
    assert resolved_config(excessive) is None


def test_codex_judge_effort_is_recorded_but_leaves_the_round_identity() -> None:
    low = resolved_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
            "CODEX_MODEL_EFFORT": "low",
        },
        judge_credential_source=CredentialSource.BYO_OAUTH,
    )
    ultra = resolved_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
            "CODEX_MODEL_EFFORT": "ultra",
        },
        judge_credential_source=CredentialSource.BYO_OAUTH,
    )

    assert low is not None and ultra is not None
    assert low[0]["judge"]["effort"] == "low"
    assert ultra[0]["judge"]["effort"] == "ultra"
    assert low[1] == ultra[1]


def test_every_judge_records_the_level_its_own_selector_carries() -> None:
    """A claude-code and a routed judge record their level as codex's does (#84)."""
    claude = resolved_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "claude-opus-5-5",
            "CLAUDE_CODE_MODEL_EFFORT": "max",
        },
        judge_credential_source=CredentialSource.BYO_OAUTH,
    )
    routed = resolved_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "openrouter/openai/gpt-6-luna",
            "REWARDKIT_JUDGE_EFFORT": "xhigh",
        },
        judge_credential_source=CredentialSource.BYO_API_KEY,
    )
    unnamed = resolved_config(
        payload(),
        judge_env={"REWARDKIT_JUDGE": "openrouter/openai/gpt-6-luna"},
        judge_credential_source=CredentialSource.BYO_API_KEY,
    )

    assert claude is not None and routed is not None and unnamed is not None
    assert claude[0]["judge"]["effort"] == "max"
    assert routed[0]["judge"]["effort"] == "xhigh"
    assert unnamed[0]["judge"]["effort"] == "provider_default"
    assert claude[1] == routed[1] == unnamed[1]


def test_a_harness_version_changes_the_round_identity_and_a_judge_does_not() -> None:
    original_payload = payload()
    changed_version_payload = payload(version="1.2.4")
    changed_judge_payload = payload()
    original = resolved_config(original_payload)
    changed_version = resolved_config(changed_version_payload)
    changed_judge = resolved_config(
        changed_judge_payload,
        judge_env={
            "REWARDKIT_JUDGE": "agy",
            # A base names its tier (2026-10-02): agy runs it as `--effort`.
            "REWARDKIT_MODEL": "gemini-3.7-flash",
            "AGY_MODEL_EFFORT": "high",
        },
        judge_credential_source=CredentialSource.BYO_OAUTH,
    )

    assert original is not None
    assert changed_version is not None
    assert changed_judge is not None
    assert original[1] != changed_version[1]
    assert original[0]["judge"] != changed_judge[0]["judge"]
    assert original[1] == changed_judge[1]


def pinned_payload(*, pinned: object = "1.2.3", observed: str = "1.2.3") -> dict:
    trial = payload(version=observed)
    trial["config"]["agent"]["kwargs"]["version"] = pinned
    return trial


def test_a_pinned_release_stays_comparable_under_its_version() -> None:
    projected = resolved_config(pinned_payload())

    assert projected is not None
    assert projected[0]["harness_version"] == "1.2.3"
    assert "version" not in projected[0]["agent_options"]
    assert projected[1] == resolved_config(payload())[1]  # type: ignore[index]


def test_an_agy_pin_and_its_digests_are_identity_not_options() -> None:
    """agy's pin writes `version_digests` beside `version` (Harbor b881e89d)."""
    trial = payload(effort=None, version="1.1.28")
    trial["agent_info"]["name"] = "antigravity-cli"
    trial["config"]["agent"]["name"] = "antigravity-cli"
    trial["config"]["agent"]["kwargs"] = {
        "version": "1.1.28",
        "version_digests": "linux_x64=sha256:" + "0" * 64,
    }

    projected = resolved_config(trial)

    assert projected is not None
    assert projected[0]["harness_version"] == "1.1.28"
    assert projected[0]["agent_options"] == {}


@pytest.mark.parametrize(
    ("pinned", "observed"),
    (("1.2.4", "1.2.3"), ("1.2.3; id", "1.2.3; id"), (123, "123")),
)
def test_a_pin_harbor_did_not_echo_or_cannot_admit_is_unresolved(
    pinned: object, observed: str
) -> None:
    assert resolved_config(pinned_payload(pinned=pinned, observed=observed)) is None


def test_unapproved_historical_judge_values_are_never_projected() -> None:
    projected = resolved_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "secret-token",
            "REWARDKIT_MODEL": "also-secret",
        },
    )

    assert projected is None


def test_non_mapping_historical_payload_is_unresolved() -> None:
    assert resolved_config([]) is None  # type: ignore[arg-type]


def test_missing_observed_version_is_not_comparable() -> None:
    assert resolved_config(payload(version=None)) is None


@pytest.mark.parametrize("version", ("unknown", " Unknown ", "UNKNOWN"))
def test_unknown_observed_version_is_not_comparable(version: str) -> None:
    assert resolved_config(payload(version=version)) is None


def test_task_default_judge_credential_provider_is_recorded_not_identity() -> None:
    common = {"judge_credential_source": CredentialSource.BYO_API_KEY}
    openai = resolved_config(
        payload(),
        judge_credential_provider=CredentialProvider.OPENAI,
        **common,
    )
    anthropic = resolved_config(
        payload(),
        judge_credential_provider=CredentialProvider.ANTHROPIC,
        **common,
    )
    missing = resolved_config(payload(), **common)

    assert openai is not None and anthropic is not None
    assert openai[0]["judge"]["credential_provider"] == "openai"
    assert anthropic[0]["judge"]["credential_provider"] == "anthropic"
    assert openai[1] == anthropic[1]
    assert missing is None


def test_a_gateway_alias_alone_is_never_a_model_identity() -> None:
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    trial = payload()
    trial["agent_info"] = {
        "name": "kimi-code",
        "version": "0.43.1",
        "model_info": {"name": alias, "provider": None},
    }
    trial["config"]["agent"]["model_name"] = alias
    trial["config"]["agent"]["kwargs"] = {}

    assert resolved_config(trial, model_quantization="Q4_K_M") is None


def test_requested_route_must_match_observed_model_evidence() -> None:
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-opus-5"

    assert resolved_config(trial) is None


@pytest.mark.parametrize(
    "alias", ("sonnet", "opus", "best", "default", "anthropic/sonnet", "anthropic/opus")
)
def test_moving_anthropic_aliases_are_not_stable_resolved_evidence(alias: str) -> None:
    trial = payload()
    trial["agent_info"]["model_info"] = {
        "provider": "anthropic",
        "name": alias,
    }
    trial["config"]["agent"]["model_name"] = (
        alias if "/" in alias else f"anthropic/{alias}"
    )

    assert resolved_config(trial, resolved_model_name=alias) is None


def test_direct_cli_identity_uses_the_provider_registry() -> None:
    trial = {
        "agent_info": {
            "name": "antigravity-cli",
            "version": "0.22.0",
            "model_info": {
                "provider": "antigravity",
                "name": "gemini-3.8-flash-high",
            },
        },
        "config": {
            "agent": {
                "model_name": "antigravity/gemini-3.8-flash-high",
            }
        },
    }

    projected = resolved_config(trial)

    assert projected is not None
    assert projected[0]["model_provider"] == "antigravity"
    assert projected[0]["model_name"] == "gemini-3.8-flash-high"


def _agy_trial(provider: str, name: str, **agent: object) -> dict:
    """An antigravity-cli trial as Harbor records it, under the given model record."""
    return {
        "agent_info": {
            "name": "antigravity-cli",
            "version": "1.5.5",
            "model_info": {"provider": provider, "name": name},
        },
        "config": {
            "agent": {
                "name": "antigravity-cli",
                "model_name": "antigravity/gemini-4-carbon",
                "kwargs": {"reasoning_effort": "high"},
                **agent,
            }
        },
    }


def test_a_model_name_harbor_recorded_whole_keeps_its_round() -> None:
    """Harbor 0.25 keeps a name whole when LiteLLM cannot place its prefix, beside its
    adapter's default provider; the run is the same model in the same round."""
    split = evaluation_config(
        _agy_trial("antigravity", "gemini-4-carbon"),
        credential_source=CredentialSource.BYO_OAUTH,
    )
    whole = evaluation_config(
        _agy_trial(
            "gemini",
            "antigravity/gemini-4-carbon",
            base_url=None,
            model_api_format=None,
            model_api_key_name=None,
            skip_model_parsing=False,
        ),
        credential_source=CredentialSource.BYO_OAUTH,
    )

    assert split is not None and whole is not None
    assert (whole[0]["model_provider"], whole[0]["model_name"]) == (
        "antigravity",
        "gemini-4-carbon",
    )
    assert whole[1] == split[1]


def test_a_whole_name_of_another_model_is_not_this_run() -> None:
    """The whole name must be the one the launch asked for."""
    trial = _agy_trial("gemini", "antigravity/gemini-3.8-flash")

    assert (
        evaluation_config(trial, credential_source=CredentialSource.BYO_OAUTH) is None
    )


#: One model each provider row admits, for the record its harness writes of it.
_ROW_MODELS = {
    "codex": "gpt-5.5",
    "claude-code": "claude-haiku-5-5",
    "agy": "gemini-4-carbon",
    "grok": "grok-4.7",
    "cursor": "grok-4.7-high-fast",
    "muse": "muse-3",
}


def test_every_harness_row_has_a_model_for_the_record_check() -> None:
    """A new provider row with a harness joins the check below."""
    assert _ROW_MODELS.keys() == {
        row.id for row in MODEL_PROVIDERS.values() if row.harness
    }


@pytest.mark.parametrize("row_id", sorted(_ROW_MODELS))
def test_the_record_the_pinned_harbor_writes_is_this_rows_model(
    row_id: str, tmp_path
) -> None:
    """A pin move that changes what Harbor records for a native run fails here, not as
    scored runs that count nowhere."""
    row = MODEL_PROVIDERS[row_id]
    slug = f"{row.harbor_model_prefix}/{_ROW_MODELS[row_id]}"
    recorded = AgentFactory.create_agent_from_name(
        row.harness, logs_dir=tmp_path, model_name=slug
    ).to_agent_info()

    identity = evaluation_config_module._model_identity(
        row.harness,
        {"agent": {"name": row.harness, "model_name": slug}},
        recorded.model_info.model_dump(mode="json"),
        None,
    )

    assert identity == (row.harbor_model_prefix, _ROW_MODELS[row_id])


def test_funding_source_is_recorded_but_is_not_the_round_identity() -> None:
    """The document keeps who paid, and an API key and a sign-in share one digest."""
    trial = payload()

    oauth = evaluation_config(trial, credential_source=CredentialSource.BYO_OAUTH)
    api_key = evaluation_config(trial, credential_source=CredentialSource.BYO_API_KEY)

    assert oauth is not None and api_key is not None
    assert oauth[0]["credential_source"] == "byo_oauth"
    assert api_key[0]["credential_source"] == "byo_api_key"
    assert oauth[1] == api_key[1]


def test_unknown_funding_source_leaves_configuration_unresolved() -> None:
    assert evaluation_config(payload()) is None


def test_explicit_judge_credential_exposure_leaves_configuration_unresolved() -> None:
    assert resolved_config(payload(), judge_credential_exposed=True) is None
    before_isolation = datetime(2026, 9, 21, tzinfo=UTC)
    assert judge_credential_exposed_to_agent(
        "gcpbatch",
        before_isolation,
        {"agents": [{"name": "codex"}]},
        has_distinct_judge_credential=True,
    )
    assert not judge_credential_exposed_to_agent(
        "gcpbatch",
        before_isolation,
        {"source_jobs": [{"action": "regrade"}]},
        has_distinct_judge_credential=True,
    )


def test_moving_claude_judge_alias_leaves_configuration_unresolved() -> None:
    for alias in ("sonnet", "best", "default"):
        assert (
            resolved_config(
                payload(),
                judge_env={
                    "REWARDKIT_JUDGE": "claude-code",
                    "REWARDKIT_MODEL": alias,
                },
                judge_credential_source=CredentialSource.BYO_OAUTH,
            )
            is None
        )

    pinned = resolved_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "claude-sonnet-4-6",
        },
        judge_credential_source=CredentialSource.BYO_OAUTH,
    )
    assert pinned is not None
    assert pinned[0]["judge"]["model"] == "claude-sonnet-4-6"


def test_cli_judge_without_an_explicit_model_is_unresolved() -> None:
    for judge, credential_source in (
        ("codex", CredentialSource.BYO_OAUTH),
        ("claude-code", CredentialSource.BYO_OAUTH),
        ("agy", CredentialSource.BYO_OAUTH),
    ):
        assert (
            resolved_config(
                payload(),
                judge_env={"REWARDKIT_JUDGE": judge},
                judge_credential_source=credential_source,
            )
            is None
        )


def test_judge_funding_source_is_recorded_not_identity() -> None:
    judge_env = {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.5",
    }

    oauth = resolved_config(
        payload(),
        judge_env=judge_env,
        judge_credential_source=CredentialSource.BYO_OAUTH,
    )
    api_key = resolved_config(
        payload(),
        judge_env=judge_env,
        judge_credential_source=CredentialSource.BYO_API_KEY,
    )

    assert oauth is not None and api_key is not None
    assert oauth[0]["judge"]["credential_source"] == "byo_oauth"
    assert api_key[0]["judge"]["credential_source"] == "byo_api_key"
    assert oauth[1] == api_key[1]


def test_task_default_judge_funding_source_is_recorded_not_identity() -> None:
    unbound = resolved_config(payload())
    unresolved = resolved_config(
        payload(), judge_credential_source=CredentialSource.UNKNOWN
    )
    oauth = resolved_config(
        payload(),
        judge_credential_source=CredentialSource.BYO_OAUTH,
        judge_credential_provider=CredentialProvider.OPENAI,
    )
    api_key = resolved_config(
        payload(),
        judge_credential_source=CredentialSource.BYO_API_KEY,
        judge_credential_provider=CredentialProvider.OPENAI,
    )

    assert unresolved is None
    assert unbound is not None and oauth is not None and api_key is not None
    assert "credential_source" not in unbound[0]["judge"]
    assert oauth[0]["judge"]["credential_source"] == "byo_oauth"
    assert api_key[0]["judge"]["credential_source"] == "byo_api_key"
    assert unbound[1] == oauth[1] == api_key[1]


def test_resolved_model_identity_replaces_a_moving_alias() -> None:
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/sonnet"
    trial["agent_info"]["model_info"]["name"] = "sonnet"

    assert resolved_config(trial) is None

    projected = resolved_config(trial, resolved_model_name="claude-sonnet-5")

    assert projected is not None
    assert projected[0]["model_name"] == "claude-sonnet-5"


def test_observed_only_moving_alias_needs_resolution_evidence() -> None:
    trial = payload()
    trial["agent_info"]["model_info"] = {
        "provider": "anthropic",
        "name": "sonnet",
    }

    assert resolved_config(trial) is None
    projected = resolved_config(trial, resolved_model_name="claude-sonnet-5")
    assert projected is not None
    assert projected[0]["model_name"] == "claude-sonnet-5"


def test_observed_only_self_hosted_alias_is_unresolved() -> None:
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    trial = payload()
    trial["agent_info"]["model_info"] = {
        "provider": "openai",
        "name": alias,
    }

    assert resolved_config(trial) is None


def test_pinned_anthropic_model_identity_needs_no_resolution_evidence() -> None:
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-sonnet-5"

    projected = resolved_config(trial)

    assert projected is not None
    assert projected[0]["model_provider"] == "anthropic"
    assert projected[0]["model_name"] == "claude-sonnet-5"


def test_resolved_model_identity_rejects_a_different_provider_prefix() -> None:
    assert (
        resolved_config(payload(), resolved_model_name="openai/claude-sonnet-5") is None
    )


def test_resolved_model_identity_rejects_an_empty_model_component() -> None:
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/"
    trial["agent_info"]["model_info"]["name"] = "anthropic/"

    assert resolved_config(trial, resolved_model_name="anthropic/") is None


def test_a_quantization_does_not_name_an_alias_stored_trial() -> None:
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    trial = payload()
    trial["agent_info"] = {
        "name": "kimi-code",
        "version": "0.43.1",
        "model_info": {"name": alias, "provider": None},
    }
    trial["config"]["agent"]["model_name"] = alias
    trial["config"]["agent"]["kwargs"] = {}

    assert resolved_config(trial) is None
    assert resolved_config(trial, model_quantization="Q4_K_M") is None
    assert resolved_config(trial, model_quantization="BF16") is None


def test_self_hosted_judge_quantization_does_not_make_identity_comparable() -> None:
    judge_env = {"REWARDKIT_JUDGE": "openai/sh-a08ef901-judge-model"}

    assert resolved_config(payload(), judge_env=judge_env) is None
    assert (
        resolved_config(
            payload(), judge_env=judge_env, judge_model_quantization="Q4_K_M"
        )
        is None
    )
    assert (
        resolved_config(payload(), judge_env=judge_env, judge_model_quantization="BF16")
        is None
    )


_NEMOTRON = "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
_NEMOTRON_ALIAS = "sh-a08ef901-unsloth-nvidia-nemotron-3.5-lightning-30b-ud-q4-k-xl"
_QWEN_ALIAS = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"


def _self_hosted_trial(
    harness: str, version: str, model_info: dict, agent: dict
) -> dict:
    """The agent_info and config.agent a self-hosted trial stores (shared database,
    2026-10-06: jobs 1fbfc0e8 on claude-code and cb94b2ff on opencode)."""
    return {
        "agent_info": {"name": harness, "version": version, "model_info": model_info},
        "config": {"agent": {"name": harness, "import_path": None, **agent}},
    }


def _named_run(**kwargs):
    """A run stored under the model's own name, as ingest writes it since 2026-10-06."""
    trial = _self_hosted_trial(
        "claude-code",
        "2.1.291",
        {"name": f"self-hosted/{_NEMOTRON}", "provider": "self-hosted"},
        {
            "model_name": f"self-hosted/{_NEMOTRON}",
            "kwargs": {"version": "2.1.291"},
            "env": {
                "ANTHROPIC_API_KEY": "[redacted:credential]",
                "ANTHROPIC_BASE_URL": "https://gateway.example",
            },
        },
    )
    return evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        resolved_model_name=f"self-hosted/{_NEMOTRON}",
        uses_gateway_route=True,
        **kwargs,
    )


def test_a_self_hosted_run_compares_by_model_quant_and_every_frozen_parameter() -> None:
    parameters = {"context_length": 128000, "temperature": 0.65, "top_p": 0.95}
    base = _named_run(model_quantization="UD-Q4_K_XL", model_parameters=parameters)

    assert base is not None
    assert {
        key: base[0][key]
        for key in (
            "model_provider",
            "model_name",
            "model_quantization",
            "model_parameters",
        )
    } == {
        "model_provider": "self-hosted",
        "model_name": _NEMOTRON,
        "model_quantization": "UD-Q4_K_XL",
        "model_parameters": parameters,
    }
    # The same model, quant and parameters is the same configuration.
    again = _named_run(
        model_quantization="UD-Q4_K_XL",
        model_parameters=dict(reversed(parameters.items())),
    )
    assert again is not None and again[1] == base[1]
    # Any one of them changing is another configuration.
    for changed in (
        {"model_quantization": "Q8_0", "model_parameters": parameters},
        {
            "model_quantization": "UD-Q4_K_XL",
            "model_parameters": {**parameters, "temperature": 0.7},
        },
        {"model_quantization": "UD-Q4_K_XL", "model_parameters": None},
    ):
        other = _named_run(**changed)
        assert other is not None and other[1] != base[1]
    # The window is recorded but is not the configuration.
    window = _named_run(
        model_quantization="UD-Q4_K_XL",
        model_parameters={**parameters, "context_length": 32768},
    )
    assert window is not None and window[1] == base[1]


_COMPACTED = {"context_length": 128000, "compact_at": 115200}
_CLAUDE_WINDOW = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "148200"}


def _frozen(harness: str) -> dict:
    """A job's `gateway_compaction` as `task_job_config` freezes it for one agent:
    that agent's registry row at submit, through `CompactionSetting.as_mapping`."""
    from ge_core.harbor.provider_support import compaction_setting_for

    setting = compaction_setting_for(harness)
    assert setting is not None
    return {harness: setting.as_mapping()}


def _claude_run(
    own_env: dict[str, str], parameters: dict | None, frozen: dict | None = None
):
    """`_named_run` with the agent's own env as `supervisor._inject_channels`
    writes it beside the channel's, from `LocalRunner._credential_channels`."""
    trial = _self_hosted_trial(
        "claude-code",
        "2.1.291",
        {"name": f"self-hosted/{_NEMOTRON}", "provider": "self-hosted"},
        {
            "model_name": f"self-hosted/{_NEMOTRON}",
            "kwargs": {"version": "2.1.291"},
            "env": {
                "ANTHROPIC_API_KEY": "[redacted:credential]",
                "ANTHROPIC_BASE_URL": "https://gateway.example",
                **own_env,
            },
        },
    )
    return evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        resolved_model_name=f"self-hosted/{_NEMOTRON}",
        uses_gateway_route=True,
        model_quantization="UD-Q4_K_XL",
        model_parameters=parameters,
        compaction_settings=_frozen("claude-code") if frozen is None else frozen,
    )


def test_a_trial_with_its_agents_compaction_values_resolves_and_states_compact_at() -> (
    None
):
    """A trial holding its agent's filled env resolves and keeps `compact_at`."""
    resolved = _claude_run(_CLAUDE_WINDOW, _COMPACTED)

    assert resolved is not None
    assert resolved[0]["model_parameters"] == _COMPACTED
    # The agent's own values are checked, not recorded as options.
    assert resolved[0]["agent_options"] == {}


def test_compaction_on_and_off_are_one_configuration() -> None:
    """Off is also every run from before the switch: no values, no `compact_at`; a run
    told to compact records `compact_at` and is still the same round."""
    on = _claude_run(_CLAUDE_WINDOW, _COMPACTED)
    off = _claude_run({}, {"context_length": 128000})
    before = _named_run(
        model_quantization="UD-Q4_K_XL", model_parameters={"context_length": 128000}
    )

    assert on is not None and off is not None and before is not None
    assert off == before
    assert on[1] == off[1]
    assert on[0]["model_parameters"]["compact_at"] == 115200
    assert "compact_at" not in off[0]["model_parameters"]


def test_an_agent_switched_off_in_a_job_that_compacts_is_the_off_configuration() -> (
    None
):
    """The route says some agent in the job was told to compact; the job froze no
    setting for this one (`task_job_config` freezes only applied agents): it ran off."""
    off_in_job = _claude_run({}, _COMPACTED, {"goose": _frozen("goose")["goose"]})
    off = _claude_run({}, {"context_length": 128000})
    on = _claude_run(_CLAUDE_WINDOW, _COMPACTED)

    assert off_in_job is not None and off_in_job == off
    assert on is not None and on[1] == off_in_job[1]
    assert "compact_at" not in off_in_job[0]["model_parameters"]
    assert _terminus_run({}, _COMPACTED, {}) == _terminus_run(
        {}, {"context_length": 128000}
    )


def test_an_agent_the_job_froze_a_setting_for_must_hold_its_values() -> None:
    """A frozen setting means the launch applied it, so an entry holding none of its
    values is unresolved, never the off configuration."""
    assert _claude_run({}, _COMPACTED) is None
    assert _terminus_run({}, _COMPACTED) is None


@pytest.mark.parametrize(
    ("own_env", "parameters"),
    [
        # The route applied compaction and the trial shows another value.
        ({"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "128000"}, _COMPACTED),
        # The route applied none and the trial shows values anyway.
        (_CLAUDE_WINDOW, {"context_length": 128000}),
        (_CLAUDE_WINDOW, None),
    ],
)
def test_a_trial_whose_compaction_values_differ_from_its_route_is_unresolved(
    own_env: dict[str, str], parameters: dict | None
) -> None:
    """Another value, or values on a route that applied none, are unresolved."""
    assert _claude_run(own_env, parameters) is None


_QWEN = "self-hosted/unsloth/Qwen3.8-Flash-Next-GGUF"


def _terminus_run(kwargs: dict, parameters: dict | None, frozen: dict | None = None):
    """A terminus-2 run as ingest stores it since 2026-10-06: `model_name` is the
    model's own name, with no `openai/` prefix (`_canonical_model_name`)."""
    trial = _self_hosted_trial(
        "terminus-2",
        "2.0.0",
        {"name": _QWEN, "provider": "self-hosted"},
        {
            "model_name": _QWEN,
            "kwargs": kwargs,
            "env": {
                "OPENAI_API_KEY": "[redacted:credential]",
                "OPENAI_BASE_URL": "https://gateway.example/v1",
            },
        },
    )
    return evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        resolved_model_name=_QWEN,
        uses_gateway_route=True,
        model_parameters=parameters,
        compaction_settings=_frozen("terminus-2") if frozen is None else frozen,
    )


def _summarize_below(free: int) -> dict:
    """What terminus-2's row sends: the free tokens below which it summarizes."""
    return {"proactive_summarization_threshold": free}


def test_a_trial_with_its_agents_compaction_kwargs_resolves() -> None:
    """A trial holding its agent's filled kwarg resolves into the same round as off."""
    resolved = _terminus_run(_summarize_below(884800), _COMPACTED)
    off = _terminus_run({}, {"context_length": 128000})

    assert resolved is not None and off is not None
    assert resolved[0]["model_parameters"] == _COMPACTED
    assert resolved[0]["agent_options"] == {}
    assert resolved[1] == off[1]


@pytest.mark.parametrize(
    ("kwargs", "parameters"),
    [
        (_summarize_below(8000), _COMPACTED),
        (_summarize_below(884800), {"context_length": 128000}),
    ],
)
def test_a_trial_whose_compaction_kwargs_differ_from_its_route_is_unresolved(
    kwargs: dict, parameters: dict
) -> None:
    """Another kwarg value, or one on a route that applied none, is unresolved."""
    assert _terminus_run(kwargs, parameters) is None


def test_a_trial_is_checked_against_the_setting_its_job_froze() -> None:
    """The record reads the job's frozen setting, so a trial from before a registry
    row changed still resolves; today's row value against that copy does not."""
    earlier_row = {
        "terminus-2": {
            "env": {},
            "kwargs": {"proactive_summarization_threshold": "{compact_at}"},
            "reserve": 0,
            "assumed_window": None,
            "least_context": 0,
            "most_context": None,
        }
    }
    resolved = _terminus_run(_summarize_below(115200), _COMPACTED, earlier_row)

    assert resolved is not None
    assert resolved[0]["model_parameters"] == _COMPACTED
    assert _terminus_run(_summarize_below(884800), _COMPACTED, earlier_row) is None
    # A job that froze no setting for this agent told it nothing.
    assert _terminus_run(_summarize_below(884800), _COMPACTED, {}) is None


def _openai_channel_run(harness: str, version: str, agent: dict, parameters: dict):
    """A self-hosted run of an agent on the OpenAI channel, stored under the model's
    own name; `agent` adds that agent's own env and kwargs to the entry."""
    trial = _self_hosted_trial(
        harness,
        version,
        {"name": _QWEN, "provider": "self-hosted"},
        {
            "model_name": _QWEN,
            **{name: value for name, value in agent.items() if name != "env"},
            "env": {
                "OPENAI_API_KEY": "[redacted:credential]",
                "OPENAI_BASE_URL": "https://gateway.example/v1",
                **agent.get("env", {}),
            },
        },
    )
    return evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        resolved_model_name=_QWEN,
        uses_gateway_route=True,
        model_parameters=parameters,
        compaction_settings=_frozen(harness),
    )


def test_a_compaction_variable_harbor_redacts_still_resolves() -> None:
    """Harbor stores aider's `..._TOKENS` variable as `****` (its sensitive-name
    rule), so the record accepts that redaction of the value the row sends."""
    own = {"OPENAI_API_BASE": "https://gateway.example/v1"}
    stored = _openai_channel_run(
        "aider",
        "0.86.2",
        {"env": {**own, "AIDER_MAX_CHAT_HISTORY_TOKENS": "****"}},
        _COMPACTED,
    )
    other = _openai_channel_run(
        "aider",
        "0.86.2",
        {"env": {**own, "AIDER_MAX_CHAT_HISTORY_TOKENS": "[redacted:credential]"}},
        _COMPACTED,
    )

    assert stored is not None
    assert stored[0]["model_parameters"] == _COMPACTED
    assert other is None


def test_a_self_hosted_agent_with_fixed_channel_kwargs_resolves() -> None:
    """grok-build's channel fixes an agent kwarg; a run stored with it under the
    model's own name still matches the channel, compaction included."""
    from ge_core.harbor.provider_support import gateway_channel_for

    fixed = gateway_channel_for("grok-build").agent_kwargs_for(
        base_url="https://gateway.example", gateway_model=_QWEN
    )
    stored = _openai_channel_run(
        "grok-build",
        "1.0.46",
        {"kwargs": fixed, "env": {"GROK_AUTO_COMPACT_THRESHOLD_PERCENT": "57"}},
        _COMPACTED,
    )

    assert stored is not None
    assert stored[0]["model_parameters"] == _COMPACTED


def test_a_grok_run_recorded_before_harbor_0_25_still_matches_its_channel() -> None:
    """Harbor 0.24 took the gateway as a `grok_config` entry, written out here as it
    was stored; a run holding it resolves, and one naming another endpoint does not."""

    def stored(endpoint: str):
        """A self-hosted Grok run whose `grok_config` entry names this endpoint."""
        entry = {
            "base_url": endpoint,
            "api_backend": "chat_completions",
            "env_key": "OPENAI_API_KEY",
        }
        return _openai_channel_run(
            "grok-build",
            "1.0.46",
            {
                "kwargs": {"grok_config": {"model": {_QWEN: entry}}},
                "env": {"GROK_AUTO_COMPACT_THRESHOLD_PERCENT": "57"},
            },
            _COMPACTED,
        )

    assert stored("https://gateway.example/v1") is not None
    assert stored("https://other.example/v1") is None


@pytest.mark.parametrize(
    ("harness", "kwargs"),
    [("aider", {}), ("nemo-agent", {"llm_type": "litellm"})],
)
def test_a_run_named_before_harbor_0_25_keeps_its_model_identity(
    harness: str, kwargs: dict
) -> None:
    """Harbor 0.24 dropped one segment for these two, so their gateway runs carry
    `openai/` twice, as three production aider trials do."""
    model = "openrouter/anthropic/claude-haiku-5.5"
    identity = evaluation_config_module._model_identity

    def named(requested: str, observed: str):
        """A routed run's identity: stored under one name, reported as another."""
        agent = {"model_name": requested, "kwargs": kwargs}
        info = {"name": observed, "provider": "openai"}
        return identity(harness, {"agent": agent}, info, None, None, True)

    assert named(f"openai/openai/{model}", f"openai/{model}") == (
        "openrouter",
        "anthropic/claude-haiku-5.5",
    )
    assert named(f"openai/{model}", model) == (
        "openrouter",
        "anthropic/claude-haiku-5.5",
    )


def test_a_self_hosted_runs_frozen_reasoning_is_its_recorded_effort() -> None:
    """The route's reasoning literal replaces `provider_default`, is stated once,
    and two runs that differ only in it are two configurations."""
    parameters = {"context_length": 128000, "temperature": 0.65}
    on = _named_run(
        model_quantization="UD-Q4_K_XL",
        model_parameters={**parameters, "reasoning": "on"},
    )
    off = _named_run(
        model_quantization="UD-Q4_K_XL",
        model_parameters={**parameters, "reasoning": "off"},
    )
    unrecorded = _named_run(
        model_quantization="UD-Q4_K_XL", model_parameters=parameters
    )

    assert on is not None and off is not None and unrecorded is not None
    assert on[0]["reasoning_effort"] == "on"
    assert off[0]["reasoning_effort"] == "off"
    assert on[0]["model_parameters"] == parameters == off[0]["model_parameters"]
    assert unrecorded[0]["reasoning_effort"] == "provider_default"
    assert len({on[1], off[1], unrecorded[1]}) == 3
    # Reasoning alone frozen leaves no parameters key behind.
    only = _named_run(
        model_quantization="UD-Q4_K_XL", model_parameters={"reasoning": "off"}
    )
    assert only is not None and "model_parameters" not in only[0]
    assert only[0]["reasoning_effort"] == "off"


def test_frozen_reasoning_never_stays_among_the_parameters() -> None:
    """Whatever effort the document ends up with, `model_parameters` holds numbers
    only: the reasoning literal is taken out before the effort is chosen."""
    trial = _self_hosted_trial(
        "claude-code",
        "2.1.291",
        {"name": f"self-hosted/{_NEMOTRON}", "provider": "self-hosted"},
        {
            "model_name": f"self-hosted/{_NEMOTRON}",
            "kwargs": {"version": "2.1.291", "reasoning_effort": "high"},
            "env": {
                "ANTHROPIC_API_KEY": "[redacted:credential]",
                "ANTHROPIC_BASE_URL": "https://gateway.example",
            },
        },
    )
    resolved = evaluation_config(
        trial,
        credential_source=CredentialSource.OWNER_KEYS,
        resolved_model_name=f"self-hosted/{_NEMOTRON}",
        uses_gateway_route=True,
        model_quantization="UD-Q4_K_XL",
        model_parameters={"context_length": 128000, "reasoning": "off"},
    )

    assert resolved is not None
    assert resolved[0]["model_parameters"] == {"context_length": 128000}
    # The agent's own effort wins the effort key; the literal is still taken out.
    assert resolved[0]["reasoning_effort"] == "high"


def test_kv_cache_type_and_extra_arguments_define_a_self_hosted_configuration() -> None:
    """The two load settings that can change answers split rounds, under their own
    key; a run that set neither keeps the document and digest it had before."""
    parameters = {"context_length": 128000, "temperature": 0.65}
    runs = {
        name: _named_run(
            model_quantization="UD-Q4_K_XL", model_parameters={**parameters, **load}
        )
        for name, load in {
            "neither": {},
            "kv": {"cache_type_kv": "q8_0"},
            "arguments": {"llama_extra_args": ["--top-k", "1"]},
            "both": {"cache_type_kv": "q8_0", "llama_extra_args": ["--top-k", "1"]},
        }.items()
    }

    assert all(run is not None for run in runs.values())
    assert len({run[1] for run in runs.values()}) == 4
    assert "model_load_settings" not in runs["neither"][0]
    assert runs["neither"] == _named_run(
        model_quantization="UD-Q4_K_XL", model_parameters=parameters
    )
    assert runs["both"][0]["model_load_settings"] == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ["--top-k", "1"],
    }
    # They are taken out of the parameters, which stay numbers.
    assert runs["both"][0]["model_parameters"] == parameters


def test_a_run_with_no_frozen_parameter_keeps_its_document_and_digest() -> None:
    """A hosted run freezes none, so the new key never moves an existing digest."""
    plain = resolved_config(payload())
    assert plain is not None and "model_parameters" not in plain[0]
    assert resolved_config(payload(), model_parameters={}) == plain


@pytest.mark.parametrize(
    ("trial", "alias", "model"),
    [
        (
            _self_hosted_trial(
                "claude-code",
                "2.1.291",
                {"name": _NEMOTRON_ALIAS, "provider": "anthropic"},
                {
                    "model_name": _NEMOTRON_ALIAS,
                    "kwargs": {"version": "2.1.291"},
                    "env": {
                        "ANTHROPIC_API_KEY": "[redacted:credential]",
                        "ANTHROPIC_BASE_URL": "https://gateway.example",
                    },
                },
            ),
            _NEMOTRON_ALIAS,
            _NEMOTRON,
        ),
        (
            _self_hosted_trial(
                "opencode",
                "1.18.31",
                {"name": _QWEN_ALIAS, "provider": "openai"},
                {
                    "model_name": f"openai/{_QWEN_ALIAS}",
                    "kwargs": {},
                    "env": {
                        "OPENAI_API_KEY": "[redacted:credential]",
                        "OPENAI_BASE_URL": "https://gateway.example/v1",
                    },
                },
            ),
            _QWEN_ALIAS,
            "unsloth/Qwen3.8-Flash-Next-GGUF",
        ),
    ],
    ids=("claude-code", "opencode"),
)
def test_a_trial_stored_under_its_alias_is_named_by_its_endpoint_model(
    trial: dict, alias: str, model: str
) -> None:
    """A run from before 2026-10-06 stores the gateway alias as its model."""
    stored = {
        "credential_source": CredentialSource.OWNER_KEYS,
        "model_quantization": "UD-Q4_K_XL",
        "uses_gateway_route": True,
    }
    # The alias alone names nothing, and no other route's name can stand in for it.
    assert evaluation_config(trial, **stored) is None
    assert (
        evaluation_config(
            trial, **stored, self_hosted_model="openrouter/openai/gpt-5.5"
        )
        is None
    )

    named = evaluation_config(trial, **stored, self_hosted_model=f"self-hosted/{model}")

    assert named is not None
    assert (named[0]["model_provider"], named[0]["model_name"]) == (
        "self-hosted",
        model,
    )
    assert alias not in json.dumps(named[0])


def test_the_round_identity_ignores_the_judge_and_the_credential_route() -> None:
    """A round finishes under another judge or on another credential route; every
    model key still splits rounds."""
    projected = resolved_config(payload())
    assert projected is not None
    document, digest = projected
    other_judge = {**document, "judge": {"backend": "claude-code", "model": "x"}}
    other_route = {**document, "credential_source": "byo_oauth"}

    assert round_identity_digest(other_judge) == digest
    assert round_identity_digest(other_route) == digest
    for key in document.keys() - {"judge", "credential_source"}:
        changed = {**document, key: "changed"}
        assert round_identity_digest(changed) != digest, key


def test_the_round_identity_ignores_what_follows_the_task() -> None:
    """One setup is one round whether a task continued and however its image was made;
    another agent option or another lane still splits rounds."""
    projected = resolved_config(payload())
    assert projected is not None
    document, digest = projected
    options, environment = document["agent_options"], document["environment"]
    continued = {
        **document,
        "agent_options": {**options, "continue_until_budget": True},
    }
    built = {**document, "environment": {**environment, "source_build": True}}
    other_option = {**document, "agent_options": {**options, "max_turns": 3}}
    other_lane = {**document, "environment": {**environment, "type": "daytona"}}

    assert environment == {"type": "docker", "source_build": False}
    assert round_identity_digest(continued) == digest
    assert round_identity_digest(built) == digest
    assert round_identity_digest(other_option) != digest
    assert round_identity_digest(other_lane) != digest
    # The stored document is untouched: a run still shows what it recorded.
    assert continued["agent_options"]["continue_until_budget"] is True


def test_the_round_identity_ignores_the_window_and_compaction() -> None:
    """Runs on a 32k and a 128k window, compacting or not, are one round; another
    sampling value still splits rounds."""
    projected = resolved_config(payload())
    assert projected is not None
    document, _ = projected
    small = {
        **document,
        "model_parameters": {"context_length": 32768, "compact_at": 29491, "top_k": 20},
    }
    large = {**document, "model_parameters": {"context_length": 131072, "top_k": 20}}
    sampled = {**document, "model_parameters": {"context_length": 32768, "top_k": 40}}

    assert round_identity_digest(small) == round_identity_digest(large)
    assert round_identity_digest(sampled) != round_identity_digest(small)


def test_a_run_that_froze_only_a_window_is_the_round_of_one_that_froze_none() -> None:
    """The stored document leaves out an empty `model_parameters`, so a window alone
    leaves the identity of a run that froze nothing."""
    projected = resolved_config(payload())
    assert projected is not None
    document, _ = projected
    bare = {key: value for key, value in document.items() if key != "model_parameters"}
    windowed = {**bare, "model_parameters": {"context_length": 32768}}
    compacted = {
        **windowed,
        "model_parameters": {"context_length": 32768, "compact_at": 29491},
    }

    assert round_identity_digest(windowed) == round_identity_digest(bare)
    assert round_identity_digest(compacted) == round_identity_digest(bare)


def test_a_native_run_on_a_harness_with_a_gateway_channel_keeps_its_provider() -> None:
    """A grok-build run on the owner's xAI sign-in names `xai/grok-4.7`, not the gateway
    channel's `openai/` prefix; it is the native provider's model, not unresolved."""
    from pathlib import Path

    recorded = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "evaluation_config"
            / "grok-build-native-2026-10-19.json"
        ).read_text()
    )
    trial = {"agent_info": recorded["agent_info"], "config": recorded["config"]}

    resolved = evaluation_config(
        trial,
        credential_source=CredentialSource.BYO_OAUTH,
        agent_credential_provider=CredentialProvider.XAI,
    )

    assert resolved is not None
    config, _ = resolved
    assert (config["harness"], config["harness_version"]) == ("grok-build", "1.0.62")
    assert (config["model_provider"], config["model_name"]) == ("xai", "grok-4.7")


def test_a_gateway_routed_run_still_needs_the_channel_prefix() -> None:
    """The native fallback is for runs without a gateway route: a routed grok-build run
    that names another prefix stays unresolved."""
    from pathlib import Path

    recorded = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "evaluation_config"
            / "grok-build-native-2026-10-19.json"
        ).read_text()
    )
    trial = {"agent_info": recorded["agent_info"], "config": recorded["config"]}

    assert (
        evaluation_config(
            trial,
            credential_source=CredentialSource.OWNER_KEYS,
            uses_gateway_route=True,
        )
        is None
    )


def _without(trial: dict, key: str) -> dict:
    """`trial` with one `agent_info` key removed."""
    trial["agent_info"].pop(key)
    return trial


def _moving_alias() -> dict:
    """A run that asked for a moving alias, with nothing resolving it."""
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/sonnet"
    trial["agent_info"]["model_info"]["name"] = "sonnet"
    return trial


def _untracked_option() -> dict:
    """A run carrying an agent option the record does not accept."""
    trial = payload()
    trial["config"]["agent"]["kwargs"]["permission_mode"] = "dangerously-public-secret"
    return trial


_KEY = {"credential_source": CredentialSource.BYO_API_KEY}


@pytest.mark.parametrize(
    ("trial", "kwargs", "reason"),
    [
        (payload(), {}, "credential_source_unknown"),
        (
            payload(),
            {**_KEY, "judge_credential_exposed": True},
            "judge_exposed_to_agent",
        ),
        (payload(), {**_KEY, "judge_model_exposed": True}, "judge_exposed_to_agent"),
        ([], _KEY, "record_unreadable"),
        (_without(payload(), "model_info"), _KEY, "no_model_info"),
        (_without(payload(), "name"), _KEY, "cli_version_missing"),
        (payload(version=None), _KEY, "cli_version_missing"),
        (payload(version="unknown"), _KEY, "cli_version_missing"),
        (_moving_alias(), _KEY, "model_identity_unproven"),
        (_untracked_option(), _KEY, "agent_option_not_accepted"),
        (
            payload(),
            {**_KEY, "judge_env": {"REWARDKIT_JUDGE": "secret-token"}},
            "judge_setting_not_allowed",
        ),
        (
            payload(),
            {
                **_KEY,
                "judge_env": {"REWARDKIT_JUDGE": "openai/cheaperinference/gpt-5.5"},
            },
            "judge_setting_not_allowed",
        ),
        (
            payload(),
            {
                **_KEY,
                "judge_env": {
                    "REWARDKIT_JUDGE": "claude-code",
                    "REWARDKIT_MODEL": "sonnet",
                },
                "judge_credential_source": CredentialSource.BYO_OAUTH,
            },
            "judge_setting_not_allowed",
        ),
        (
            payload(),
            {
                **_KEY,
                "judge_env": {"REWARDKIT_JUDGE": "openai/sh-a08ef901-judge-model"},
            },
            "judge_self_hosted",
        ),
        (
            payload(),
            {
                **_KEY,
                "judge_env": {"REWARDKIT_JUDGE": "codex"},
                "judge_credential_source": CredentialSource.BYO_OAUTH,
            },
            "judge_model_unnamed",
        ),
        (
            payload(),
            {**_KEY, "judge_credential_source": CredentialSource.UNKNOWN},
            "judge_credential_source_unknown",
        ),
        (
            payload(),
            {**_KEY, "judge_credential_source": CredentialSource.BYO_API_KEY},
            "judge_credential_source_unknown",
        ),
        (
            payload(),
            {
                **_KEY,
                "judge_env": {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.5"},
            },
            "judge_credential_source_unknown",
        ),
        (
            payload(),
            {**_KEY, "model_parameters": {"temperature": float("nan")}},
            "record_unreadable",
        ),
    ],
)
def test_a_trial_with_no_record_names_the_check_that_stopped_it(
    trial: object, kwargs: dict, reason: str
) -> None:
    """Each exit returns its fixed label; the old reader still gives None."""
    assert evaluation_config_module.evaluate_configuration(trial, **kwargs) == reason
    assert evaluation_config(trial, **kwargs) is None  # type: ignore[arg-type]


def test_every_reason_has_a_sentence_to_show() -> None:
    """The reason a page shows is the server's own sentence, one per label."""
    reasons = evaluation_config_module.UnrecordedReason

    assert {reason.value for reason in reasons} == set(
        evaluation_config_module.UNRECORDED_REASON_TEXT
    )
    assert all(
        text.endswith(".")
        for text in evaluation_config_module.UNRECORDED_REASON_TEXT.values()
    )


def test_a_missing_model_block_says_only_the_model_information_is_missing() -> None:
    """An agent block that names its harness but has no model block is told as
    missing model information, not missing agent information (PR 1848 reviews)."""
    trial = _without(payload(), "model_info")
    reason = evaluation_config_module.evaluate_configuration(trial, **_KEY)

    assert trial["agent_info"]["name"] and trial["agent_info"]["version"]
    assert evaluation_config_module.UNRECORDED_REASON_TEXT[reason] == (
        "Harbor recorded no model information."
    )


def test_a_resolved_trial_returns_its_record() -> None:
    """The core reader returns the same record the old one does."""
    source = CredentialSource.BYO_API_KEY
    assert evaluation_config_module.evaluate_configuration(
        payload(), credential_source=source
    ) == evaluation_config(payload(), credential_source=source)


#: The campaign lock and the two production records (Argon on RandomBench, read
#: 2026-11-28): the same Haiku at the same level, by the CLI and by a saved API key.
HAIKU_CLI_MEDIUM = {
    "REWARDKIT_JUDGE": "claude-code",
    "REWARDKIT_MODEL": "claude-haiku-5-5",
    "CLAUDE_CODE_MODEL_EFFORT": "medium",
}
HAIKU_BY_API_KEY = {
    "model": "task_default",
    "effort": "provider_default",
    "backend": "openai/byok/anthropic/claude-haiku-5-5",
    "credential_source": "byo_api_key",
}
HAIKU_BY_CLI = {
    "model": "claude-haiku-5-5",
    "effort": "provider_default",
    "backend": "claude-code",
    "credential_source": "byo_api_key",
}


def test_a_judge_is_its_model_and_level_whatever_route_reaches_it() -> None:
    """Principal ruling (2026-11-28): one judge is one model at one reasoning level;
    the CLI or API-key route that reached it does not make it another judge."""
    assert same_judge(HAIKU_CLI_MEDIUM, HAIKU_BY_API_KEY)
    assert same_judge(HAIKU_CLI_MEDIUM, HAIKU_BY_CLI)
    assert same_judge_selectors(
        HAIKU_CLI_MEDIUM,
        {"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-haiku-5-5"},
    )
    # A provider whose platform and saved-key routes take different prefixes.
    assert same_judge_selectors(
        {"REWARDKIT_JUDGE": "openai/cheaperinference/m-1"},
        {"REWARDKIT_JUDGE": "openai/byok/cheaperinference/m-1"},
    )


def test_another_vendor_or_an_unresolved_route_is_another_judge() -> None:
    """Only the route prefix is dropped: a vendor's namespace stays in the model, and
    a selector the registry cannot resolve never reads as the task default."""
    assert not same_judge_selectors(
        {"REWARDKIT_JUDGE": "openrouter/meta-llama/model-x"},
        {"REWARDKIT_JUDGE": "openrouter/otherlab/model-x"},
    )
    assert not same_judge(
        {},
        {
            "backend": "openai/retired/foo",
            "model": "task_default",
            "effort": "provider_default",
        },
    )
    assert not same_judge(
        {"REWARDKIT_JUDGE": "claude-code"},
        {"backend": "codex", "model": "task_default", "effort": "provider_default"},
    )


def test_another_model_or_level_is_another_judge() -> None:
    """A different judge model, or the same one at another level, stays apart."""
    assert not same_judge(
        HAIKU_CLI_MEDIUM,
        {**HAIKU_BY_API_KEY, "backend": "openai/byok/anthropic/claude-opus-5-5"},
    )
    assert not same_judge(HAIKU_CLI_MEDIUM, {**HAIKU_BY_CLI, "effort": "high"})
    assert not same_judge_selectors(
        HAIKU_CLI_MEDIUM, {**HAIKU_CLI_MEDIUM, "CLAUDE_CODE_MODEL_EFFORT": "low"}
    )


def test_proxy_identity_cannot_join_the_claimed_vendor_round() -> None:
    """A proxy can supply any response under a familiar vendor model ID."""
    trial = retained_config_payload()
    vendor = resolved_config(trial)
    assert vendor is not None
    setups = {vendor[1]}
    for agent, judge in ((True, False), (False, True), (True, True)):
        result = resolved_config(trial, agent_proxy=agent, judge_proxy=judge)
        assert result is not None
        model, digest = result
        assert model["model_provider"] == "api-proxy"
        assert "proxy" in model["model_name"]
        assert vendor[0]["model_name"] in model["model_name"]
        setups.add(digest)
    assert len(setups) == 4


@pytest.mark.parametrize(
    ("agent", "judge"), [(True, False), (False, True), (True, True)]
)
def test_direct_proxy_records_cli_channels_without_endpoint_identity(agent, judge):
    """Proxy hosts are transport details and never enter a public round digest."""
    from ge_core.harbor.harness_hosts import run_hosts

    trial = retained_config_payload()
    config = trial["config"]
    entry = config["agent"]
    if agent:
        trial["agent_info"].update(
            name="codex", model_info={"provider": "openai", "name": "gpt-6-luna"}
        )
        entry.update(
            name="codex",
            model_name="openai/gpt-6-luna",
            kwargs={"reasoning_effort": "high"},
            env={
                "OPENAI_API_KEY": "[redacted:credential]",
                "OPENAI_BASE_URL": "https://private.example/v1",
            },
        )
        hosts = run_hosts("codex", entry["model_name"], ("https://private.example",))
        entry["extra_allowed_hosts"] = list(hosts.inference)
        config["environment"] = {"extra_allowed_hosts": list(hosts.setup)}
    if judge:
        config["verifier"] = {
            "extra_allowed_hosts": ["judge.example"],
            "env": {
                "REWARDKIT_JUDGE": "claude-code",
                "REWARDKIT_MODEL": "claude-haiku-5-5",
                "ANTHROPIC_API_KEY": "[redacted:credential]",
                "ANTHROPIC_BASE_URL": "https://judge.example",
            },
        }
    assert resolved_config(trial) is None
    result = resolved_config(
        trial,
        agent_proxy=agent,
        judge_proxy=judge,
        uses_gateway_route=False,
        judge_credential_source=CredentialSource.BYO_API_KEY if judge else None,
        judge_credential_provider=CredentialProvider.ANTHROPIC if judge else None,
    )
    assert result is not None and result[1]
    assert result[0]["model_provider"] == "api-proxy"
    assert ".example" not in json.dumps(result[0])


@pytest.mark.parametrize("override", [None, False])
def test_antigravity_proxy_uses_the_recorded_cli_protocol(override):
    """An OpenAI proxy can run a model outside the native Antigravity catalog."""
    trial = _agy_trial("openai", "gpt-5", model_name="openai/gpt-5")
    assert resolved_config(trial, judge_proxy=True) is None
    result = resolved_config(
        trial,
        agent_proxy=True,
        agent_uses_gateway_route=override,
        agent_credential_provider=CredentialProvider.OPENAI,
    )
    assert result is not None
    record, digest = result
    assert record["model_provider"] == "api-proxy"
    assert record["model_name"] == "proxy-agent/openai/gpt-5"
    assert digest
    trial["agent_info"]["model_info"]["name"] = "other"
    assert resolved_config(trial, agent_proxy=True) is None


_OWN_KEY_ROWS = [
    row
    for row in MODEL_PROVIDERS.values()
    if litellm_byok_provider_for_model(row.harbor_model_name("m")) is row
]


@pytest.mark.parametrize("row", _OWN_KEY_ROWS, ids=lambda row: row.harbor_model_prefix)
@pytest.mark.parametrize("harness", ("pi", "kimi-code", "openclaw", "vibe"))
def test_an_own_key_run_stored_under_its_canonical_name_is_recorded(
    harness: str, row
) -> None:
    """Ingest stores an own-key run as `<provider>/<model>` without the channel's prefix
    (2026-12-18: trial ee5357ea on pi and Gradiated was refused as an agent option)."""
    channel = gateway_channel_for(harness)
    canonical = row.harbor_model_name(
        "claude-haiku-5-5" if row.harbor_model_prefix == "anthropic" else "z-ai/glm-5.3"
    )
    agent_env = channel.runtime_env(key="unused", base_url="https://gateway.test")
    agent_env[channel.api_key_env] = "[redacted:credential]"
    trial = {
        "agent_info": {
            "name": harness,
            "version": "1.10.0",
            "model_info": {"name": canonical, "provider": row.harbor_model_prefix},
        },
        "config": {
            "agent": {
                "name": harness,
                "model_name": canonical,
                "env": agent_env,
                "kwargs": channel.agent_kwargs_for(
                    base_url="https://gateway.test", gateway_model=canonical
                ),
            }
        },
    }

    projected = evaluation_config(
        trial,
        credential_source=CredentialSource.BYO_API_KEY,
        resolved_model_name=canonical,
        uses_gateway_route=True,
    )

    assert projected is not None
    assert projected[0]["agent_options"] == {}
