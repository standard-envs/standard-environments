"""Local image staging uses the configured central repository."""

from uuid import uuid4

from ge_core.adapters.factory import build_job_runner
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import RunnerSettings, Settings
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.ports.runner import JobSpec


def test_repository_setting_defaults_and_reads_environment(monkeypatch):
    """The old default remains and the nested environment setting overrides it."""
    assert RunnerSettings().central_repository == CENTRAL_REPOSITORY
    monkeypatch.setenv("GE_RUNNER__CENTRAL_REPOSITORY", "registry.example/project")
    assert (
        Settings(_env_file=None).runner.central_repository == "registry.example/project"
    )


def test_local_runner_passes_configured_repository_to_staging(tmp_path, monkeypatch):
    """A local runner forwards its configured repository with frozen images."""
    repository = "us-central1-docker.pkg.dev/other-proj-123/ge"
    remote = f"{repository}/task@sha256:{'a' * 64}"
    seen = {}

    def stage(images, **kwargs):
        """Record the staging inputs."""
        seen.update(images=images, **kwargs)
        return []

    monkeypatch.setattr("ge_core.adapters.local_runner.stage_local_images", stage)
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        runner=RunnerSettings(central_repository=repository),
    )
    runner = build_job_runner(settings)
    assert isinstance(runner, LocalHarborRunner)
    runner._stage_frozen_images(
        JobSpec(
            job_id=uuid4(),
            harbor_job_config={},
            environment_kwargs={"images": {"task:1": remote}},
        )
    )
    assert seen["images"] == {"task:1": remote}
    assert seen["repository"] == repository
