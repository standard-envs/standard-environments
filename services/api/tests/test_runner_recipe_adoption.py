"""Receipt adoption follows executable build epochs through clean source reverts."""

import shutil
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core import runner_contract
from ge_core.config import TemporalSettings
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import publication_authority, sign_publication


@pytest.mark.parametrize(
    "source_path",
    [
        "scripts/build_batch_runner_image.py",
        "packages/ge-core/src/ge_core/runner_code.py",
        "packages/ge-core/hatch_build.py",
    ],
)
async def test_reverted_build_source_refuses_its_previously_signed_image(
    monkeypatch, tmp_path, source_path
):
    """A real signed malicious-epoch receipt cannot authorize clean-epoch adoption."""
    root = runner_contract.repo_root()
    assert root is not None
    shutil.copy2(root / "pyproject.toml", tmp_path / "pyproject.toml")
    shutil.copytree(root / "packages", tmp_path / "packages")
    shutil.copytree(root / "scripts", tmp_path / "scripts")
    shutil.copytree(root / "images", tmp_path / "images")
    monkeypatch.setattr(runner_contract, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "a" * 40)
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: "b" * 16)
    monkeypatch.setattr(runner_contract, "bootstrap_ingredient", lambda: "c" * 16)
    source = tmp_path / source_path
    original = source.read_text()

    def expected_contract():
        """The automatic preparation layer adds this recipe to the shared formula."""
        runner_contract.recipe_ingredient.cache_clear()
        digest = runner_contract.runner_contract_digest()
        assert digest is not None
        assert (
            runner_contract.image_contract_digest(
                {
                    runner_contract.HARBOR_COMMIT_LABEL: "a" * 40,
                    runner_contract.REQUIREMENTS_LABEL: "b" * 16,
                    runner_contract.BOOTSTRAP_LABEL: "c" * 16,
                    runner_contract.RECIPE_LABEL: runner_contract.recipe_ingredient(),
                }
            )
            == digest
        )
        return digest

    try:
        clean_contract = expected_contract()
        source.write_text(original + "\nALTERED_IMAGE_BUILD = True\n")
        altered_contract = expected_contract()
        key = Ed25519PrivateKey.generate()
        for target in (
            "ge_api.services.temporal_control.public_key",
            "ge_core.temporal_client.public_key",
        ):
            monkeypatch.setattr(target, key.public_key)
        request = RunnerImageRequest(
            "gcpbatch",
            "registry.test/ge/runner",
            altered_contract,
            "d" * 40,
            publication_authority(key.public_key()),
        )
        digest = request.repository + "@sha256:" + "e" * 64
        receipt = asdict(sign_publication(request, digest, key))
        handle = SimpleNamespace(query=AsyncMock(return_value=receipt))
        client = TemporalDatasetWorkflowClient(
            TemporalSettings(),
            client=SimpleNamespace(get_workflow_handle=lambda _: handle),
        )
        assert await client.trusted_runner_publication(
            request.provider,
            request.repository,
            altered_contract,
            digest,
        )
        source.write_text(original)
        reverted_contract = expected_contract()
        assert reverted_contract == clean_contract
        assert not await client.trusted_runner_publication(
            request.provider,
            request.repository,
            reverted_contract,
            digest,
        )
    finally:
        runner_contract.recipe_ingredient.cache_clear()
