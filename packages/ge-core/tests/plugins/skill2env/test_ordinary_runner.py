"""Conversions reuse the lane image while retaining phase and bootstrap authority."""

from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_runtime import harness as harness

from ge_core.gcp_batch.client import GoogleBatchClient
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.plugins.skill2env.plugin import PLUGIN
from ge_core.runner_images import expected_entrypoint


@pytest.fixture(autouse=True)
def publication_key(monkeypatch):
    """Use isolated publication authority rather than operator signing settings."""
    from ge_core import runner_publications

    key = Ed25519PrivateKey.generate().public_key()
    monkeypatch.setattr(runner_publications, "public_key", lambda: key)


async def _frozen(named, request) -> None:  # noqa: ANN001
    """Store the request as submit does before any phase launches (#1796 reads it)."""
    path = object_name(request.job_id, "control", "request.json")
    await named.write(path, request.model_dump_json().encode())


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_ordinary_runner_builds_and_launches_the_conversion_module(
    harness, phase
):
    """Absent phase images use the lane image and launch the packaged converter."""
    runner, batch, _, named, request, spec = harness
    settings = runner.settings
    settings.skill2env.generator_image = settings.skill2env.validation_image = None
    configured = settings.gcpbatch.runner_image
    assert configured is not None
    images = (await runner._clients()).images
    images.entrypoint = expected_entrypoint("gcpbatch")
    assert settings.skill2env_missing() == []
    state = ConversionHandle(
        job_id=request.job_id,
        phase=phase,
        created_at=datetime.now(UTC),
        batch_name=runner._batch_name(request.job_id, phase),
        secret_id="unused-validation-login",
    )
    selected = runner.for_preparation(state.model_dump_json(), {})
    assert selected.runner_image_reference == configured
    assert set(runner.runner_image_profiles()) == {
        "gcpbatch/skill2env/generation",
        "gcpbatch/skill2env/validation",
    }
    assert configured in PLUGIN.image_references(settings)
    build = selected.runner_image_request("gcpbatch")
    assert build.provider == "gcpbatch"
    assert build.repository == configured.split("@", 1)[0]
    if phase == "generation":
        await runner.submit(spec)
    else:
        await _frozen(named, request)
        await selected._launch(state)
    launch = batch.requests[0]
    assert launch.image == configured
    assert launch.entrypoint == "python"
    assert list(launch.args) == [
        "/opt/ge/runner_bootstrap.py",
        PLUGIN.runner_module,
        "--job-id",
        str(request.job_id),
        "--phase",
        phase,
    ]
    assert launch.secret_env == {}
    assert bool(launch.plain_env["GE_SKILL2ENV_AUTH_VERSION"]) == (
        phase == "generation"
    )
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    runnable = client._build(launch).task_groups[0].task_spec.runnables[-1]
    assert runnable.container.image_uri == configured
    assert runnable.container.entrypoint == launch.entrypoint
    assert list(runnable.container.commands) == list(launch.args)


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_explicit_phase_image_retains_its_own_publication_authority(
    harness, phase
):
    """A configured override still requires the conversion image's publication."""
    runner, batch, _, named, request, spec = harness
    selected = runner.for_preparation(
        None,
        {"skill2env": {"revalidate_task_id": "task"}} if phase == "validation" else {},
    )
    configured = getattr(runner.settings.skill2env, dict(PLUGIN.runner_images)[phase])
    assert selected.runner_image_reference == configured
    assert selected.runner_image_request("gcpbatch").provider == "skill2env"
    if phase == "generation":
        await selected.submit(spec)
    else:
        await _frozen(named, request)
        await selected._launch(
            ConversionHandle(
                job_id=request.job_id,
                phase=phase,
                created_at=datetime.now(UTC),
                batch_name=runner._batch_name(request.job_id, phase),
                secret_id="unused-validation-login",
            )
        )
    launch = batch.requests[0]
    assert launch.entrypoint is None
    assert list(launch.args) == ["--job-id", str(request.job_id), "--phase", phase]


@pytest.mark.parametrize("provider", ["gcpbatch", "skill2env"])
async def test_ordinary_image_pin_requires_the_lane_bootstrap(
    harness, monkeypatch, provider
):
    """The entrypoint override does not bypass the selected image's provider check."""
    runner, *_ = harness
    runner.settings.skill2env.generator_image = None
    images = (await runner._clients()).images
    images.entrypoint = expected_entrypoint(provider)
    monkeypatch.setattr(images, "fresh_digest_for", images.digest_for, raising=False)
    reasons, digest = await runner.inspect_runner_image(runner.runner_image_reference)
    if provider == "gcpbatch":
        assert reasons == []
        assert digest == runner.runner_image_reference
    else:
        assert len(reasons) == 1
        assert reasons[0].startswith("runner_image_wrong_provider:")
        assert digest is None


@pytest.mark.parametrize("phase", ["generation", "validation"])
def test_blank_phase_override_uses_the_ordinary_image(harness, phase):
    """A cleared env value selects the same default in readiness and resolution."""
    runner, *_ = harness
    setattr(runner.settings.skill2env, dict(PLUGIN.runner_images)[phase], "")
    assert runner.settings.skill2env_missing() == []
    selected = runner.for_preparation(
        None,
        {"skill2env": {"revalidate_task_id": "task"}} if phase == "validation" else {},
    )
    assert selected.runner_image_reference == runner.settings.gcpbatch.runner_image
    assert selected.runner_image_provider == "gcpbatch"


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_enabled_conversion_reuses_normal_runner_identity(harness, phase):
    """Enabling the tool needs no separate phase images, accounts or CLI image."""
    import json

    from ge_core.config import Skill2EnvSettings

    runner, batch, secrets, named, request, spec = harness
    runner.settings.skill2env = Skill2EnvSettings(enabled=True)
    images = (await runner._clients()).images
    images.entrypoint = expected_entrypoint("gcpbatch")
    assert runner.settings.skill2env_missing() == []
    if phase == "generation":
        await runner.submit(spec)
        assert set(secrets.accessors.values()) == {
            runner.settings.gcpbatch.runner_service_account
        }
    else:
        await _frozen(named, request)
        await runner._launch(
            ConversionHandle(
                job_id=request.job_id,
                phase=phase,
                created_at=datetime.now(UTC),
                batch_name=runner._batch_name(request.job_id, phase),
                secret_id="unused-validation-login",
            )
        )
        assert not secrets.accessors
    launch = batch.requests[0]
    assert launch.service_account == runner.settings.gcpbatch.runner_service_account
    assert launch.image == runner.settings.gcpbatch.runner_image
    assert json.loads(launch.plain_env["GE_SKILL2ENV_POLICY"])["codex_image"] is None
    assert launch.secret_env == {}
    assert bool(launch.plain_env["GE_SKILL2ENV_AUTH_VERSION"]) == (
        phase == "generation"
    )
