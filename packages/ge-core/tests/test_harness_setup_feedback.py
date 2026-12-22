"""Source-build admission keeps installer access explicit and bounded."""

from uuid import uuid4

import pytest
from harbor.models.job.config import JobConfig
from harbor.models.task.config import TaskConfig, VerifierEnvironmentMode
from harbor.trial.network_policy import resolve_trial_network_plan

from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.harbor.harness_hosts import run_hosts
from ge_core.ports.runner import JobSpec


@pytest.mark.parametrize(
    ("harness", "installer_hosts"),
    [
        (
            "claude-code",
            {"downloads.claude.ai", "registry.npmjs.org"},
        ),
        (
            "gemini-cli",
            {"raw.githubusercontent.com", "nodejs.org", "registry.npmjs.org"},
        ),
    ],
)
def test_source_builder_allows_installer_hosts_only_during_setup(
    tmp_path, harness, installer_hosts
):
    """Native and npm bootstrap endpoints reach setup, never inference."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness}]},
        environment_kwargs={"source_build_images": {}},
    )
    rendered = runner._render_config(spec)
    setup = set(rendered["environment"]["extra_allowed_hosts"])
    assert installer_hosts <= setup
    assert {
        "deb.debian.org",
        "debian.map.fastlydns.net",
        "security.debian.org",
    } <= setup
    assert not installer_hosts.intersection(
        rendered["agents"][0]["extra_allowed_hosts"]
    )


@pytest.mark.parametrize(
    ("harness", "model", "setup_host", "model_host"),
    [
        (
            "antigravity-cli",
            None,
            "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
            "cloudcode-pa.googleapis.com",
        ),
        ("aider", "anthropic/claude-sonnet-5-5", "pypi.org", "api.anthropic.com"),
        ("opencode", "openai/gpt-6-luna", "registry.npmjs.org", "api.openai.com"),
        ("terminus-2", "openai/gpt-6-luna", "ports.ubuntu.com", "api.openai.com"),
    ],
)
def test_source_builder_admits_harnesses_without_a_release_row(
    tmp_path, harness, model, setup_host, model_host
):
    """Any offered harness builds on demand from derived hosts, not reviewed rows."""
    rendered = render(tmp_path, [{"name": harness, "model_name": model}])
    assert setup_host in rendered["environment"]["extra_allowed_hosts"]
    assert model_host in rendered["agents"][0]["extra_allowed_hosts"]


def render(tmp_path, agents, **spec):
    """Render a source-build job for *agents* with any extra JobSpec fields."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    job = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": agents},
        environment_kwargs={"source_build_images": {}},
        **spec,
    )
    return runner._render_config(job)


def test_model_hosts_are_the_runs_route_only(tmp_path):
    """Cline on OpenRouter reaches OpenRouter, not every provider Cline accepts."""
    rendered = render(tmp_path, [{"name": "cline-cli", "model_name": "openrouter/x"}])
    hosts = rendered["agents"][0]["extra_allowed_hosts"]
    assert "openrouter.ai" in hosts
    assert not {"api.anthropic.com", "api.openai.com", "api.x.ai"} & set(hosts)


def test_no_agents_model_host_is_a_setup_host(tmp_path):
    """One environment serves every agent, so a model host never opens at setup."""
    rendered = render(
        tmp_path,
        [
            {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"},
            {"name": "cline-cli", "model_name": "openrouter/x"},
        ],
    )
    setup = set(rendered["environment"]["extra_allowed_hosts"])
    for agent in rendered["agents"]:
        assert not setup & set(agent["extra_allowed_hosts"])
    assert "openrouter.ai" not in setup


@pytest.mark.parametrize("harness", ["devin", "rovodev-cli"])
def test_an_opaque_vendor_cli_is_refused(tmp_path, harness):
    """A CLI whose model calls go to an unreviewed vendor service cannot build."""
    with pytest.raises(UnsafeModelRoute, match="no host coverage"):
        render(tmp_path, [{"name": harness, "model_name": "anthropic/claude"}])
    assert not (tmp_path / ".image-builds").exists()


def test_a_routes_own_endpoint_reaches_the_agent_phase(tmp_path):
    """A BYO route's configured base URL is the host the agent may call."""
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from ge_core.models.credential import CredentialProvider
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import (
        GatewayKind,
        ModelPrice,
        ModelRoute,
        ModelRouteTarget,
        ProviderRuntimeRoute,
    )

    observed = datetime.now(UTC)
    model = "openrouter/openai/gpt-4.1"
    route = ModelRoute(
        route_id=uuid4(),
        gateway_kind=GatewayKind.DIRECT_OPENROUTER,
        provider=CredentialProvider.OPENROUTER,
        credential_id=uuid4(),
        credential_source=CredentialSource.BYO_API_KEY,
        endpoint="https://snapshot.openrouter.example/api/v1",
        catalog_observed_at=observed,
        fresh_until=observed + timedelta(minutes=5),
        targets=(
            ModelRouteTarget(
                ordinal=0,
                harness="aider",
                provider_model_id="openai/gpt-4.1",
                harbor_model_name=model,
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000002"),
                    observed_at=observed,
                ),
            ),
        ),
        total_estimated_usd=Decimal("0.3"),
        runtime=ProviderRuntimeRoute(
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            base_url="https://snapshot.openrouter.example/api/v1",
        ),
    )
    rendered = render(
        tmp_path, [{"name": "aider", "model_name": model}], model_route=route
    )
    hosts = rendered["agents"][0]["extra_allowed_hosts"]
    assert "snapshot.openrouter.example" in hosts
    assert "openrouter.ai" not in hosts


def test_source_builder_refuses_a_harness_ge_does_not_offer(tmp_path):
    """An agent with no provider-support row has no derivable hosts and cannot build."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "not-an-offered-harness"}]},
        environment_kwargs={"source_build_images": {}},
    )
    with pytest.raises(UnsafeModelRoute, match="no host coverage"):
        runner._render_config(spec)
    assert not (tmp_path / ".image-builds").exists()


def test_the_gateway_host_reaches_the_agent_phase(tmp_path):
    """A gateway-routed run reaches the platform gateway from an allowlisted task."""
    from ge_core.ports.gateway_route import GatewayRuntime

    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "opencode"}]},
        environment_kwargs={"source_build_images": {}},
        gateway_runtime=GatewayRuntime(key="k", base_url="https://gw.example.net/v1"),
    )
    rendered = runner._render_config(spec)
    assert rendered["agents"][0]["extra_allowed_hosts"] == ["gw.example.net"]


@pytest.mark.parametrize(
    ("harness", "provider_hosts"),
    [
        ("claude-code", {"api.anthropic.com", "claude.ai", "platform.claude.com"}),
        (
            "gemini-cli",
            {
                "cloudcode-pa.googleapis.com",
                "oauth2.googleapis.com",
                "generativelanguage.googleapis.com",
            },
        ),
    ],
)
def test_source_builder_keeps_native_provider_hosts_out_of_setup(
    tmp_path, harness, provider_hosts
):
    """Native inference and token refresh retain their own phase policy."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness}]},
        environment_kwargs={"source_build_images": {}},
    )
    rendered = runner._render_config(spec)
    assert provider_hosts <= set(rendered["agents"][0]["extra_allowed_hosts"])
    assert not provider_hosts.intersection(
        rendered["environment"]["extra_allowed_hosts"]
    )


def test_claude_setup_refuses_shared_storage_origin(tmp_path):
    """The native installer needs Claude downloads, not arbitrary GCS buckets."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "claude-code"}]},
        environment_kwargs={"source_build_images": {}},
    )
    rendered = runner._render_config(spec)
    setup = set(rendered["environment"]["extra_allowed_hosts"])
    assert {"downloads.claude.ai", "registry.npmjs.org"} <= setup
    assert "storage.googleapis.com" not in setup


def test_gemini_inference_refuses_shared_storage_origins(tmp_path):
    """Gemini keeps inference and refresh without opening a shared GCS origin."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "gemini-cli"}]},
        environment_kwargs={"source_build_images": {}},
    )
    parsed = JobConfig.model_validate(runner._render_config(spec))
    task = TaskConfig.model_validate(
        {
            "agent": {"network_mode": "no-network"},
            "environment": {"network_mode": "no-network"},
            "verifier": {"network_mode": "no-network"},
        }
    )
    plan = resolve_trial_network_plan(
        task,
        parsed.agents[0],
        parsed.environment,
        parsed.verifier,
        None,
        verifier_mode=VerifierEnvironmentMode.SHARED,
    )
    inference = set(plan.agent_phase.allowed_hosts)
    assert {
        "cloudcode-pa.googleapis.com",
        "oauth2.googleapis.com",
        "accounts.google.com",
        "generativelanguage.googleapis.com",
    } <= inference
    assert not {
        "www.googleapis.com",
        "storage.googleapis.com",
        "content-storage.googleapis.com",
    }.intersection(inference)
    setup = {"raw.githubusercontent.com", "nodejs.org", "registry.npmjs.org"}
    assert setup <= set(plan.agent_env_baseline.allowed_hosts)
    assert not setup.intersection(inference)
    assert plan.verifier_phase.network_mode.value == "no-network"
    assert not plan.verifier_phase.allowed_hosts


def test_antigravity_reaches_its_eligibility_check_under_an_empty_allowlist(tmp_path):
    """RandomBench, 2026-11-24: agy's sign-in check calls www.googleapis.com/oauth2/v2/
    userinfo and every allowlisted task failed with EOF before any model call."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [
                {"name": "antigravity-cli", "model_name": "antigravity/gemini-4-argon"}
            ]
        },
    )
    parsed = JobConfig.model_validate(runner._render_config(spec))
    allowlist = {"network_mode": "allowlist", "allowed_hosts": []}
    task = TaskConfig.model_validate(
        {
            "environment": allowlist,
            "agent": allowlist,
            "verifier": {"network_mode": "no-network"},
        }
    )
    plan = resolve_trial_network_plan(
        task,
        parsed.agents[0],
        parsed.environment,
        parsed.verifier,
        None,
        verifier_mode=VerifierEnvironmentMode.SHARED,
    )
    assert {
        "cloudcode-pa.googleapis.com",
        "oauth2.googleapis.com",
        "www.googleapis.com",
    } <= set(plan.agent_phase.allowed_hosts)
    assert not {
        "storage.googleapis.com",
        "content-storage.googleapis.com",
    }.intersection(plan.agent_phase.allowed_hosts)
    assert not plan.verifier_phase.allowed_hosts


#: The allowlist DeepSWE 1.1 fork tasks declare on `[environment]` and `[agent]`.
_MODEL_ONLY_ALLOWLIST = {
    "network_mode": "allowlist",
    "allowed_hosts": [
        "*.anthropic.com",
        "*.openai.com",
        "chatgpt.com",
        "*.chatgpt.com",
        "antigravity.google",
        "*.googleapis.com",
        "accounts.google.com",
        "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
        "*.googleusercontent.com",
    ],
}


@pytest.mark.parametrize(
    ("harness", "model"),
    [
        ("codex", "openai/gpt-6.1-terra"),
        ("antigravity-cli", "antigravity/gemini-4-argon"),
        ("grok-build", "xai/grok-4.7"),
    ],
)
def test_a_prebuilt_image_task_gets_install_and_model_hosts(tmp_path, harness, model):
    """A task on a prebuilt image can be allowlisted too: its agents install at setup
    and reach their model, as on a source build (jobs f3010a00, e3f6fd14, f0acfe2d)."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness, "model_name": model}]},
    )
    parsed = JobConfig.model_validate(runner._render_config(spec))
    task = TaskConfig.model_validate(
        {
            "environment": {
                "docker_image": "public.ecr.aws/d3j8x8q7/swe-bench-202605:v1.1",
                **_MODEL_ONLY_ALLOWLIST,
            },
            "agent": _MODEL_ONLY_ALLOWLIST,
        }
    )
    plan = resolve_trial_network_plan(
        task,
        parsed.agents[0],
        parsed.environment,
        parsed.verifier,
        None,
        verifier_mode=VerifierEnvironmentMode.SHARED,
    )
    setup = set(plan.agent_env_baseline.allowed_hosts)
    assert {"github.com", "deb.debian.org", "archive.ubuntu.com"} <= setup
    hosts = run_hosts(harness, model)
    assert hosts is not None
    assert set(hosts.inference) <= set(plan.agent_phase.allowed_hosts)
    # The task's own [agent] policy holds during the run: installers stay closed.
    assert "github.com" not in plan.agent_phase.allowed_hosts


@pytest.mark.parametrize("harness", ["devin", "not-an-offered-harness"])
def test_a_prebuilt_image_task_still_runs_an_agent_without_derived_hosts(
    tmp_path, harness
):
    """Only a source build refuses an agent with no derivable hosts; a prebuilt task
    runs it as before, with nothing added."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness, "model_name": "anthropic/x"}]},
    )
    rendered = runner._render_config(spec)
    assert not rendered["agents"][0].get("extra_allowed_hosts")
    assert not (tmp_path / ".image-builds").exists()


@pytest.mark.parametrize("harness", ["codex", "oracle", "nop"])
def test_source_builder_preserves_supported_and_installer_free_harnesses(
    tmp_path, harness
):
    """The guard preserves the validated solver and installer-free gate agents."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness}]},
        environment_kwargs={"source_build_images": {}},
    )
    assert (
        runner._render_config(spec)["environment"]["import_path"]
        == "ge_core.harbor.source_environment:SourceDockerEnvironment"
    )


def test_a_gateway_run_closes_the_release_rows_vendor_api(tmp_path):
    """Claude Code through the gateway keeps sign-in hosts, not api.anthropic.com."""
    from ge_core.ports.gateway_route import GatewayRuntime

    rendered = render(
        tmp_path,
        [{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
        gateway_runtime=GatewayRuntime(key="k", base_url="https://gw.example.net/v1"),
    )
    hosts = rendered["agents"][0]["extra_allowed_hosts"]
    assert {"gw.example.net"} <= set(hosts)
    assert "api.anthropic.com" not in hosts
