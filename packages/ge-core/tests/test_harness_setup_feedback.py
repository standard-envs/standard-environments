"""Source-build admission keeps installer access explicit and bounded."""

from uuid import uuid4

import pytest
from harbor.models.job.config import JobConfig
from harbor.models.task.config import TaskConfig, VerifierEnvironmentMode
from harbor.trial.network_policy import resolve_trial_network_plan

from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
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
    ("harness", "setup_host", "model_host"),
    [
        (
            "antigravity-cli",
            "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
            "cloudcode-pa.googleapis.com",
        ),
        ("aider", "pypi.org", "api.anthropic.com"),
        ("opencode", "registry.npmjs.org", "api.openai.com"),
    ],
)
def test_source_builder_admits_harnesses_without_a_release_row(
    tmp_path, harness, setup_host, model_host
):
    """Any offered harness builds on demand from derived hosts, not reviewed rows."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness}]},
        environment_kwargs={"source_build_images": {}},
    )
    rendered = runner._render_config(spec)
    assert setup_host in rendered["environment"]["extra_allowed_hosts"]
    assert model_host in rendered["agents"][0]["extra_allowed_hosts"]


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
    assert "gw.example.net" in rendered["agents"][0]["extra_allowed_hosts"]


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
