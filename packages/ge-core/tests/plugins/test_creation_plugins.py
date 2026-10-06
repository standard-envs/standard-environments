"""Verify the bundled creation tool's namespace and distributable assets."""

from importlib.resources import files

from ge_core.config import Settings, Skill2EnvSettings


def test_local_conversion_configuration_needs_no_cloud_authority():
    """Local conversion requires immutable creator and sidecar images plus isolation."""
    config = Skill2EnvSettings(
        enabled=True,
        backend="docker",
        codex_image="sha256:" + "a" * 64,
        isolation_policy_version="1",
    )
    assert config.missing() == ["egress_sidecar_image"]
    assert (
        config.missing(egress_sidecar_image="example.invalid/egress@sha256:" + "b" * 64)
        == []
    )


def test_local_conversion_routing_is_explicit(tmp_path):
    """A local creation runner cannot execute a persisted cloud conversion."""
    from ge_core.adapters.factory import build_services
    from ge_core.plugins.skill2env.contracts import GENERATION_KIND

    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        runner={"environment": "docker"},
        skill2env={
            "enabled": True,
            "backend": "docker",
            "codex_image": "sha256:" + "a" * 64,
            "isolation_policy_version": "1",
        },
    )
    services = build_services(settings)
    conversion = services.runner_for("docker", GENERATION_KIND)
    assert conversion is not None and conversion is not services.runner
    assert services.runner_for("gcpbatch", GENERATION_KIND) is None


def test_bundled_skill2env_has_resources_and_registered_routing():
    """A plugin must carry attribution, assets and routing metadata in its package."""
    from ge_core.plugins.registry import plugin_for, task_creation_plugins
    from ge_core.plugins.skill2env.contracts import GENERATION_KIND

    plugin = plugin_for(GENERATION_KIND)
    assert plugin is not None
    assert plugin.plugin_id == "skill2env"
    assert plugin.environment == "gcpbatch"
    assert plugin.owns_native_auth
    assert plugin.attribution_url == "https://github.com/NVlabs/Skill2Env"
    assert plugin in task_creation_plugins()
    assert plugin_for("harbor_run") is None
    root = files("ge_core.plugins.skill2env")
    assert root.joinpath("README.md").is_file()
    assert "Apache License" in root.joinpath("_upstream/LICENSE").read_text()
    assert root.joinpath("_upstream/generator.Dockerfile").is_file()
