"""Source-build admission keeps installer access explicit and bounded."""

from uuid import uuid4

import pytest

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


@pytest.mark.parametrize("harness", ["antigravity-cli", "aider"])
def test_source_builder_refuses_missing_installer_metadata_before_build_state(
    tmp_path, harness
):
    """A known harness without a reviewed download policy cannot start a build."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": harness}]},
        environment_kwargs={"source_build_images": {}},
    )
    with pytest.raises(UnsafeModelRoute, match="setup host metadata"):
        runner._render_config(spec)
    assert not (tmp_path / ".image-builds").exists()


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
