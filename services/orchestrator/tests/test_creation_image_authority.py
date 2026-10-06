"""Creation image builds retain the existing destination and admission fences."""

import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from temporalio.exceptions import ApplicationError

from ge_core.config import Settings
from ge_core.runner_build_admission import authorize_request
from ge_core.runner_images import RunnerImageRequest
from ge_orchestrator import runner_image_activities as module


@pytest.mark.parametrize(
    "destination", ["generation", "validation", "foreign", "ordinary"]
)
def test_creation_build_authority_only_admits_registered_phase_repositories(
    monkeypatch, destination
):
    """A signed request cannot borrow the generic runner or an arbitrary repository."""
    settings = Settings()
    images = {
        "generation": "registry.test/ge/generator",
        "validation": "registry.test/ge/validator",
        "foreign": "attacker.test/private/image",
        "ordinary": "registry.test/ge/runner",
    }
    settings.skill2env.generator_image = images["generation"] + "@sha256:" + "a" * 64
    settings.skill2env.validation_image = images["validation"] + "@sha256:" + "b" * 64
    settings.gcpbatch.runner_image = images["ordinary"] + ":main"
    key = Ed25519PrivateKey.generate()
    request = authorize_request(
        RunnerImageRequest("skill2env", images[destination], "a" * 16, "b" * 40),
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
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    activities = module.RunnerImageActivities()
    if destination in {"generation", "validation"}:
        activities._authorize_build(request)
    else:
        with pytest.raises(ApplicationError, match="configured skill2env repository"):
            activities._authorize_build(request)


def test_creation_build_keeps_the_exact_workflow_identity_fence(monkeypatch):
    """An authorized phase image still cannot execute under a foreign workflow."""
    settings = Settings()
    repository = "registry.test/ge/generator"
    settings.skill2env.generator_image = repository + "@sha256:" + "a" * 64
    key = Ed25519PrivateKey.generate()
    request = authorize_request(
        RunnerImageRequest("skill2env", repository, "a" * 16, "b" * 40),
        key,
        expires_at=int(time.time()) + 3600,
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        "ge_core.runner_build_admission.admission_public_key", key.public_key
    )
    monkeypatch.setattr(
        module.activity, "info", lambda: SimpleNamespace(workflow_id="foreign")
    )
    with pytest.raises(ApplicationError, match="workflow identity differs"):
        module.RunnerImageActivities()._authorize_build(request)
