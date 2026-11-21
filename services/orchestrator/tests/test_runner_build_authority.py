"""Runner image builds keep their destination and workflow identity fences."""

import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from temporalio.exceptions import ApplicationError

from ge_core.config import Settings
from ge_core.runner_build_admission import authorize_request
from ge_core.runner_images import RunnerImageRequest
from ge_orchestrator import runner_image_activities as module

RUNNER = "registry.test/ge/runner"


def _authorize(monkeypatch, repository, workflow_id=None):
    """Sign a GCP Batch build request and run the activity's fences on it."""
    settings = Settings()
    settings.gcpbatch.runner_image = RUNNER + ":main"
    key = Ed25519PrivateKey.generate()
    request = authorize_request(
        RunnerImageRequest("gcpbatch", repository, "a" * 16, "b" * 40),
        key,
        expires_at=int(time.time()) + 3600,
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        "ge_core.runner_build_admission.admission_public_key", key.public_key
    )
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id=workflow_id or request.workflow_id),
    )
    module.RunnerImageActivities()._authorize_build(request)


def test_build_admits_the_configured_runner_repository(monkeypatch):
    """A signed request for the deployment's own runner repository is admitted."""
    _authorize(monkeypatch, RUNNER)


def test_build_refuses_a_foreign_repository(monkeypatch):
    """A signed request cannot push to a repository the deployment did not name."""
    with pytest.raises(ApplicationError, match="configured gcpbatch repository"):
        _authorize(monkeypatch, "attacker.test/private/image")


def test_build_keeps_the_exact_workflow_identity_fence(monkeypatch):
    """An authorized runner image still cannot build under a foreign workflow."""
    with pytest.raises(ApplicationError, match="workflow identity differs"):
        _authorize(monkeypatch, RUNNER, "foreign")


def test_retired_skill2env_phases_cannot_request_a_build():
    """With Skill2Env retired, `skill2env` is no longer a runner build provider."""
    with pytest.raises(ValueError, match="invalid runner provider"):
        RunnerImageRequest(
            "skill2env", "registry.test/ge/generator", "a" * 16, "b" * 40
        )
