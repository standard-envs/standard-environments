"""Conversion image preparation preserves phase pins and publication authority."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from test_runtime import harness as harness

from ge_core.adapters.factory import Services
from ge_core.gcp_batch.registry import (
    ImageMetadata,
    ImageMissingError,
    RegistryImageResolver,
)
from ge_core.gcp_batch.testing import current_labels
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.runner_contract import image_contract_digest
from ge_core.runner_images import (
    RunnerImagePreparation,
    RunnerImageRequest,
    expected_entrypoint,
)
from ge_core.runner_publications import (
    publication_authority,
    sign_publication,
    verify_publication,
)


class Images:
    """Serve exact immutable metadata and independently named contract publications."""

    def __init__(self, configured, replacement=None):
        """Keep registry visibility separate from the publication signature."""
        self.configured = configured
        self.replacement = replacement
        self.asked = []
        self.labels = current_labels()

    async def fresh_digest_for(self, reference):
        """Resolve the requested manifest without a mutable-tag cache."""
        self.asked.append(reference)
        if ":toolchain-" in reference:
            if self.replacement is None:
                raise ImageMissingError(reference)
            return self.replacement
        return reference

    async def metadata_for(self, reference):
        """The conversion entrypoint; a replaced configured pin has no labels."""
        old = self.replacement and reference == self.configured
        return ImageMetadata(
            {} if old else self.labels,
            [
                "python",
                "/opt/ge/runner_bootstrap.py",
                "ge_core.plugins.skill2env.runtime",
            ],
        )


async def install_images(runner, images):
    """Replace the immutable channel bundle without mutating its production shape."""
    channels = replace(await runner._clients(), images=images)
    runner._clients = AsyncMock(return_value=channels)


def test_conversion_declares_the_worker_image_preparation_port(harness):
    """The real worker's preparation gate can inspect and pin this adapter."""
    runner, *_ = harness
    configured = runner.settings.skill2env.generator_image
    assert isinstance(runner, RunnerImagePreparation)
    assert runner.runner_image_reference == configured


async def test_validation_profile_uses_its_own_image_without_mutating_generation(
    harness,
):
    """A phase checkpoint selects validation authority without sharing image pins."""
    runner, _, _, _, request, _ = harness
    validation_image = "registry.example.com/ge/validator@sha256:" + "d" * 64
    runner.settings.skill2env.validation_image = validation_image
    state = ConversionHandle(
        job_id=request.job_id,
        phase="validation",
        created_at=datetime.now(UTC),
        batch_name=runner._batch_name(request.job_id, "validation"),
        secret_id="not-a-credential",
    )
    validator = runner.for_preparation(state.model_dump_json(), {})
    assert validator.runner_image_reference == validation_image
    assert validator.runner_image_policy_key == "gcpbatch/skill2env/validation"
    assert runner.runner_image_policy_key == "gcpbatch/skill2env/generation"
    pin = validation_image.rsplit("@", 1)[0] + "@sha256:" + "e" * 64
    selected = validator.for_runner_image(pin)
    assert selected._prepared_runner_image == pin
    assert validator._prepared_runner_image is None
    assert runner._prepared_runner_image is None


@pytest.mark.parametrize("trusted", [False, True])
async def test_replacement_requires_the_exact_signed_conversion_publication(
    harness, trusted
):
    """Matching labels authorize replacement only with the correct builder signature."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    runner, *_ = harness
    configured = runner.settings.skill2env.generator_image
    replacement = configured.rsplit("@", 1)[0] + "@sha256:" + "b" * 64
    images = Images(configured, replacement)
    await install_images(runner, images)
    key = Ed25519PrivateKey.generate()
    contract = image_contract_digest(images.labels)
    assert contract is not None
    request = RunnerImageRequest(
        "skill2env",
        configured.rsplit("@", 1)[0],
        contract,
        "a" * 40,
        publication_authority(key.public_key()),
    )
    receipt = sign_publication(request, replacement, key)

    async def verified(provider, repository, contract, digest):
        """Verify real signed bytes before comparing their requested identity."""
        return (
            trusted
            and verify_publication(receipt, key.public_key())
            and (provider, repository, contract, digest)
            == (request.provider, request.repository, request.contract, receipt.digest)
        )

    runner.publication_verifier = verified
    reasons, digest = await runner.inspect_runner_image()
    assert images.asked[0] == configured
    if trusted:
        assert reasons == []
        assert digest == replacement
    else:
        assert reasons and reasons[0].startswith("runner_image_behind_contract:")
        assert digest is None
    assert runner._prepared_runner_image is None


async def test_explicit_pin_inspection_cannot_replace_it_with_a_signed_neighbor(
    harness,
    monkeypatch,
):
    """A disappeared saved pin cannot silently adopt another successful publication."""
    runner, *_ = harness
    configured = runner.settings.skill2env.generator_image
    replacement = configured.rsplit("@", 1)[0] + "@sha256:" + "b" * 64
    images = Images(configured, replacement)
    monkeypatch.setattr(
        images,
        "fresh_digest_for",
        AsyncMock(side_effect=ImageMissingError("missing pin")),
    )
    await install_images(runner, images)
    runner.publication_verifier = AsyncMock(return_value=True)
    reasons, digest = await runner.inspect_runner_image(configured)
    assert reasons and reasons[0].startswith("runner_image_missing:")
    assert digest is None
    runner.publication_verifier.assert_not_awaited()


async def test_a_pin_deleted_before_its_config_read_is_missing_by_digest(
    harness,
    monkeypatch,
):
    """A pin the registry drops between its HEAD and its config read is reported
    missing by that digest, the reason the worker matches to prepare again."""
    runner, *_ = harness
    configured = runner.settings.skill2env.generator_image
    images = Images(configured)
    monkeypatch.setattr(
        images, "metadata_for", AsyncMock(side_effect=ImageMissingError("deleted"))
    )
    await install_images(runner, images)
    runner.publication_verifier = AsyncMock(return_value=True)
    reasons, digest = await runner.inspect_runner_image(configured)
    assert reasons == [f"runner_image_missing: {configured}"]
    assert digest is None
    assert images.asked == [configured]
    runner.publication_verifier.assert_not_awaited()


def test_worker_trust_survives_profile_pinning_and_phase_admission(harness):
    """Actual creation adapters receive the worker's verified-publication client."""
    from ge_api.services.temporal_control import configure_runner_publications

    runner, *_ = harness
    services = SimpleNamespace(
        runner=object(),
        runners={},
        kind_runners={"creation": runner},
        settings=runner.settings,
    )
    configure_runner_publications(cast(Services, services))
    assert runner.publication_verifier is not None
    profile = runner.for_preparation(None, {"skill2env": {"revalidate_task_id": "id"}})
    bound = profile.for_runner_image(
        profile.runner_image_reference
    ).for_phase_admission(AsyncMock())
    assert bound.publication_verifier is runner.publication_verifier
    assert bound.runner_image_policy_key == "gcpbatch/skill2env/validation"


async def test_foreign_job_capture_cannot_override_a_prepared_validation_pin(
    harness, monkeypatch
):
    """Another job's task-local selection cannot replace this launch's image."""
    runner, batch, _, named, request, _ = harness
    # Submit stores the frozen request before any phase launches (#1796 reads it).
    await named.write(
        object_name(request.job_id, "control", "request.json"),
        request.model_dump_json().encode(),
    )
    images = (await runner._clients()).images
    monkeypatch.setattr(images, "fresh_digest_for", images.digest_for, raising=False)
    foreign = runner.for_preparation(
        None,
        {"skill2env": {"job_id": str(uuid4()), "revalidate_task_id": "foreign-task"}},
    )
    foreign.select_runner_image("registry.example.com/ge/other@sha256:" + "b" * 64)
    state = ConversionHandle(
        job_id=request.job_id,
        phase="validation",
        created_at=datetime.now(UTC),
        batch_name=runner._batch_name(request.job_id, "validation"),
        secret_id="unused-login-channel",
    )
    expected = runner.settings.skill2env.validation_image
    assert expected is not None
    validator = (
        runner.for_preparation(state.model_dump_json(), {})
        .for_runner_image(expected)
        .for_phase_admission(AsyncMock())
        .for_runner_image_admission(AsyncMock())
    )
    await validator._launch(state)
    assert len(batch.requests) == 1
    assert batch.requests[0].image == expected
    assert batch.requests[0].secret_env == {}


async def test_readiness_reads_entrypoint_and_labels_from_one_tag_digest(harness):
    """A moved tag cannot pair one build's entrypoint with another build's labels."""
    runner, *_ = harness
    host = runner.settings.gcpbatch.registry_host
    runner.settings.skill2env.generator_image = None
    runner.settings.skill2env.validation_image = None
    runner.settings.gcpbatch.runner_image = f"{host}/proj/ge/batch-runner:main"
    runner.settings.gcpbatch.egress_sidecar_image = (
        f"{host}/proj/ge/harbor-egress-sidecar@sha256:" + "3" * 64
    )
    old, new = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    configs = {old: "sha256:" + "a" * 64, new: "sha256:" + "b" * 64}
    blobs = {
        configs[old]: {"Entrypoint": expected_entrypoint("gcpbatch")},
        configs[new]: {"Entrypoint": ["wrong"], "Labels": current_labels()},
    }
    tag_heads: list[str] = []
    manifests: list[str] = []

    def registry(request: httpx.Request) -> httpx.Response:
        """Move `main` from the old build to the new one after its first HEAD."""
        reference = request.url.path.rsplit("/", 1)[-1]
        if request.method == "HEAD":
            if reference == "main":
                tag_heads.append(reference)
                reference = old if len(tag_heads) == 1 else new
            return httpx.Response(200, headers={"Docker-Content-Digest": reference})
        if "/manifests/" in request.url.path:
            manifests.append(reference)
            config = {"digest": configs[reference]}
            return httpx.Response(200, json={"config": config, "layers": []})
        return httpx.Response(200, json={"config": blobs[reference]})

    await install_images(
        runner,
        RegistryImageResolver(
            token=AsyncMock(return_value="token"),
            http=httpx.AsyncClient(transport=httpx.MockTransport(registry)),
        ),
    )
    with pytest.raises(ValueError, match="toolchain differs"):
        await runner.ensure_ready()
    assert manifests == [old]


async def test_one_inspection_reads_the_conversion_config_once(harness):
    """Spec 43: inspection takes the entrypoint and labels from one config read."""
    runner, *_ = harness
    host = runner.settings.gcpbatch.registry_host
    digest = "sha256:" + "a" * 64
    configured = f"{host}/proj/ge/conversion@{digest}"
    runner.settings.skill2env.generator_image = configured
    blobs: list[str] = []

    def registry(request: httpx.Request) -> httpx.Response:
        """Serve the configured pin as a current conversion image."""
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": digest})
        if "/manifests/" in request.url.path:
            config = {"digest": "sha256:" + "c" * 64}
            return httpx.Response(200, json={"config": config, "layers": []})
        blobs.append(request.url.path)
        entrypoint = expected_entrypoint(runner.runner_image_provider)
        config = {"Entrypoint": entrypoint, "Labels": current_labels()}
        return httpx.Response(200, json={"config": config})

    await install_images(
        runner,
        RegistryImageResolver(
            token=AsyncMock(return_value="token"),
            http=httpx.AsyncClient(transport=httpx.MockTransport(registry)),
        ),
    )
    assert await runner.inspect_runner_image(configured) == ([], configured)
    assert len(blobs) == 1
