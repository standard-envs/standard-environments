"""Receipt adoption follows executable build epochs through clean source reverts."""

import shutil
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_api import temporal_client
from ge_core import runner_contract
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import publication_authority, sign_publication

BUILD_SOURCES = (
    "scripts/build_batch_runner_image.py",
    "packages/ge-core/src/ge_core/runner_code.py",
    "packages/ge-core/hatch_build.py",
)
#: Only the real files the digest needs to reach those sources: this copy digests in
#: about 0.05 s, where the whole checkout takes 1.5 s a call (measured 2026-12-04).
RECIPE_FILES = (
    "pyproject.toml",
    "images/batch-runner/Dockerfile",
    "packages/ge-core/pyproject.toml",
    *BUILD_SOURCES,
)


def _contract() -> str:
    """The copied tree's runner contract, which a missing needed file leaves as None."""
    contract = runner_contract.runner_contract_digest()
    assert contract is not None
    return contract


@pytest.mark.parametrize("source_path", BUILD_SOURCES)
async def test_reverted_build_source_refuses_its_previously_signed_image(
    monkeypatch, tmp_path, source_path
):
    """A receipt signed for an altered source is refused once the source reverts."""
    root = runner_contract.repo_root()
    assert root is not None
    for name in RECIPE_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, tmp_path / name)
    monkeypatch.setattr(runner_contract, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "a" * 40)
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: "b" * 16)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(temporal_client, "public_key", key.public_key)

    source = tmp_path / source_path
    original = source.read_text()
    clean = _contract()
    source.write_text(original + "\nALTERED_IMAGE_BUILD = True\n")
    altered = _contract()

    repository = "registry.test/ge/runner"
    image = repository + "@sha256:" + "e" * 64
    authority = publication_authority(key.public_key())
    request = RunnerImageRequest("gcpbatch", repository, altered, "d" * 40, authority)
    client = temporal_client.RunnerPublicationClient(MagicMock())
    receipt = AsyncMock(return_value=sign_publication(request, image, key))
    monkeypatch.setattr(client, "_client", AsyncMock())
    monkeypatch.setattr(client, "_retained_receipt", receipt)
    assert await client.trusted_runner_publication(
        "gcpbatch", repository, altered, image
    )

    source.write_text(original)
    reverted = _contract()
    assert reverted == clean
    assert not await client.trusted_runner_publication(
        "gcpbatch", repository, reverted, image
    )
