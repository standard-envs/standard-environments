"""Demand-driven runner preparation reuses only verified toolchains."""

import json
import subprocess
from pathlib import Path

import pytest

from ge_core import runner_contract


def test_source_process_abort_uses_configuration_hold(monkeypatch, tmp_path):
    """A failed Git child holds preparation and can recover on the next request."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core import runner_images, runner_publications
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    monkeypatch.setattr(runner_images, "hosted_metadata", lambda: {})
    monkeypatch.setattr(runner_images, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        runner_images, "worker_runner_contract_digest", lambda: "b" * 16
    )
    key = Ed25519PrivateKey.generate().public_key()
    monkeypatch.setattr(runner_publications, "public_key", lambda: key)
    calls = 0

    def git_head(command, **kwargs):
        """Replay the observed SIGABRT, followed by a successful source lookup."""
        nonlocal calls
        calls += 1
        assert command == ["git", "rev-parse", "HEAD"]
        assert kwargs["cwd"] == tmp_path
        if calls == 1:
            raise subprocess.CalledProcessError(-6, command)
        return subprocess.CompletedProcess(command, 0, stdout="a" * 40 + "\n")

    runner_contract.source_commit.cache_clear()
    monkeypatch.setattr(runner_contract.subprocess, "run", git_head)
    with pytest.raises(RunnerPublicationConfigurationError, match="SIGABRT"):
        runner_images.build_request("gcpbatch", "registry.test/ge/runner:main")
    request = runner_images.build_request("gcpbatch", "registry.test/ge/runner:main")
    assert request.source_commit == "a" * 40
    assert request.contract == "b" * 16
    assert calls == 2


@pytest.mark.parametrize("source_missing", [False, True])
def test_missing_build_metadata_uses_configuration_hold(monkeypatch, source_missing):
    """Unavailable metadata must not permanently fail an already queued trial."""
    from ge_core import runner_images
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    monkeypatch.setattr(
        runner_images,
        "hosted_metadata",
        lambda: {} if source_missing else {"source_commit": "a" * 40},
    )
    monkeypatch.setattr(runner_images, "repo_root", lambda: None)
    monkeypatch.setattr(
        runner_images,
        "worker_runner_contract_digest",
        lambda: "b" * 16 if source_missing else None,
    )
    with pytest.raises(
        RunnerPublicationConfigurationError,
        match="runner source or toolchain metadata is unavailable",
    ):
        runner_images.build_request("gcpbatch", "registry.test/ge/runner:main")


def test_hosted_contract_needs_no_checkout(tmp_path: Path, monkeypatch):
    """Hosted images carry the descriptor produced by the image builder."""
    metadata = tmp_path / "runner-contract.json"
    metadata.write_text(json.dumps({"contract": "f" * 16, "source_commit": "a" * 40}))
    monkeypatch.setenv("GE_RUNNER_METADATA", str(metadata))
    monkeypatch.setattr(runner_contract, "repo_root", lambda: None)
    assert runner_contract.worker_runner_contract_digest() == "f" * 16


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"source_commit": "a" * 40},
        {"source_commit": "a" * 40, "contract": None},
        {"source_commit": "a" * 40, "contract": ""},
        {"source_commit": "a" * 40, "contract": " "},
        {"source_commit": "a" * 40, "contract": 123},
    ],
)
def test_hosted_contract_rejects_incomplete_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata
) -> None:
    """A malformed hosted descriptor cannot disable image compatibility checks."""
    path = tmp_path / "runner-contract.json"
    path.write_text(json.dumps(metadata))
    monkeypatch.delenv("GE_RUNNER_CONTRACT", raising=False)
    monkeypatch.setenv("GE_RUNNER_METADATA", str(path))
    monkeypatch.setattr(runner_contract, "repo_root", lambda: None)
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: None)
    with pytest.raises(ValueError, match="hosted runner metadata.*contract"):
        runner_contract.worker_runner_contract_digest()


async def test_only_matching_provider_contract_is_reused():
    """A foreign bootstrap cannot satisfy GCP preparation."""
    from ge_core.runner_images import RunnerImageRequest, verify_image

    labels = {
        runner_contract.HARBOR_COMMIT_LABEL: "a" * 40,
        runner_contract.REQUIREMENTS_LABEL: "b" * 16,
        runner_contract.BOOTSTRAP_LABEL: "c" * 16,
        runner_contract.RECIPE_LABEL: "d" * 16,
    }
    contract = runner_contract.image_contract_digest(labels)
    assert contract is not None
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", contract, "b" * 40
    )
    config = {
        "Labels": labels,
        "Entrypoint": [
            "python",
            "/opt/ge/runner_bootstrap.py",
            "foreign.runner",
        ],
    }
    with pytest.raises(
        ValueError, match="^runner image has the wrong provider entrypoint$"
    ):
        verify_image(
            request, {"architecture": "amd64", "os": "linux", "config": config}
        )


def test_workflow_identity_shares_code_commits_but_separates_toolchains(
    monkeypatch,
) -> None:
    """Branches with the same toolchain reuse builds; providers cannot collide."""
    from ge_core.runner_images import RUNNER_MODULES, RunnerImageRequest

    monkeypatch.setitem(RUNNER_MODULES, "fixture", "fixture.runner")
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    other_commit = RunnerImageRequest(
        "gcpbatch", request.repository, request.contract, "c" * 40
    )
    other_toolchain = RunnerImageRequest(
        "gcpbatch", request.repository, "f" * 16, request.source_commit
    )
    other_provider = RunnerImageRequest(
        "fixture", request.repository, request.contract, request.source_commit
    )
    assert request.workflow_id == other_commit.workflow_id
    assert request.tag == other_commit.tag
    assert request.workflow_id != other_toolchain.workflow_id
    assert request.workflow_id != other_provider.workflow_id
    assert request.tag != other_provider.tag


def test_only_runner_refusals_are_repairable() -> None:
    """Preparation cannot turn missing configuration or a registry outage green."""
    from ge_core.runner_images import repairable

    assert repairable(
        [
            "runner_image_behind_contract: old",
            "runner_image_missing: gone",
            "runner_image_unverified: unsigned",
        ]
    )
    assert not repairable([])
    assert not repairable(
        ["runner_image_behind_contract: old", "missing service account"]
    )
    assert not repairable(["gcpbatch_probe_failed: registry unavailable"])


@pytest.mark.parametrize(
    "case", ["match", "contract", "provider", "registry", "no_labels", "untrusted"]
)
async def test_publication_lookup_adopts_only_the_expected_bootstrap(case):
    """Read-only discovery never adopts a stale or foreign-provider publication."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.gcp_batch.registry import ImageResolveError
    from ge_core.runner_images import compatible_publication, expected_entrypoint

    labels = {
        runner_contract.HARBOR_COMMIT_LABEL: "a" * 40,
        runner_contract.REQUIREMENTS_LABEL: "b" * 16,
        runner_contract.BOOTSTRAP_LABEL: "c" * 16,
        runner_contract.RECIPE_LABEL: "d" * 16,
    }
    contract = runner_contract.image_contract_digest(labels)
    digest = "registry.test/ge/runner@sha256:" + "f" * 64
    resolver = SimpleNamespace(
        digest_for=AsyncMock(return_value=digest),
        labels_for=AsyncMock(return_value=labels),
        entrypoint_for=AsyncMock(return_value=expected_entrypoint("gcpbatch")),
    )
    if case == "contract":
        resolver.labels_for.return_value = {}
    elif case == "provider":
        resolver.entrypoint_for.return_value = [
            "python",
            "/opt/ge/runner_bootstrap.py",
            "foreign.runner",
        ]
    elif case == "registry":
        resolver.digest_for.side_effect = ImageResolveError("unavailable")
    elif case == "no_labels":
        del resolver.labels_for
    result = await compatible_publication(
        resolver,
        "registry.test/ge/runner:old",
        "gcpbatch",
        contract=contract,
        publication_verifier=None
        if case == "untrusted"
        else AsyncMock(return_value=True),
    )
    assert result == (digest if case == "match" else None)
    if case != "no_labels":
        resolver.digest_for.assert_awaited_once_with(
            f"registry.test/ge/runner:toolchain-{contract}-gcpbatch"
        )


@pytest.mark.parametrize("change", ["legacy", "digest", "repository", "version"])
def test_publication_receipts_reject_unbound_results(change: str) -> None:
    """Labels and old string results cannot stand in for an authenticated receipt."""
    from dataclasses import asdict

    from ge_core.runner_images import (
        RunnerImagePublication,
        RunnerImageRequest,
        publication_from,
    )

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    digest = request.repository + "@sha256:" + "c" * 64
    receipt = asdict(RunnerImagePublication(request, digest))
    assert publication_from(receipt) is not None
    if change == "legacy":
        receipt = digest
    elif change == "digest":
        receipt["digest"] = request.repository + ":latest"
    elif change == "repository":
        receipt["digest"] = "attacker.test/other@sha256:" + "c" * 64
    else:
        receipt["version"] = 0
    assert publication_from(receipt) is None


async def test_launch_guard_is_local_to_the_phase_boundary():
    """Observation outside a launch boundary cannot trigger shared preparation."""
    from unittest.mock import AsyncMock

    from ge_core.runner_images import prepare_before_launch, runner_launch_preparation

    prepare = AsyncMock()
    await prepare_before_launch()
    prepare.assert_not_awaited()
    with runner_launch_preparation(prepare):
        await prepare_before_launch()
    prepare.assert_awaited_once()
    await prepare_before_launch()
    prepare.assert_awaited_once()


@pytest.mark.parametrize("provider", ["gcpbatch"])
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize(
    "command", ["missing", "empty", "custom", "wrapper", "direct", "extra", "exact"]
)
async def test_provider_gate_requires_the_exact_bootstrap_command(
    provider, refresh, command
):
    """Readable image entrypoints must match the complete provider bootstrap."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.runner_images import expected_entrypoint, provider_reason

    expected = expected_entrypoint(provider)
    entrypoint = {
        "missing": None,
        "empty": [],
        "custom": ["/custom-entrypoint"],
        "wrapper": ["/custom-wrapper", *expected],
        "direct": ["python", "-m", expected[-1]],
        "extra": [*expected, "--custom-argument"],
        "exact": expected,
    }[command]
    images = SimpleNamespace(entrypoint_for=AsyncMock(return_value=entrypoint))
    reason = await provider_reason(
        images, "registry.test/ge/runner@sha256:" + "a" * 64, provider, refresh=refresh
    )
    if command == "exact":
        assert reason is None
    else:
        assert reason is not None and reason.startswith("runner_image_wrong_provider:")


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("fault", ["missing", "transport"])
async def test_provider_gate_preserves_metadata_fault_policy(refresh, fault):
    """Unreadable metadata stays tolerated ordinarily; fresh probes hold or repair."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.gcp_batch.registry import ImageMissingError, ImageResolveError
    from ge_core.runner_images import provider_reason

    error = (
        ImageMissingError("deleted")
        if fault == "missing"
        else ImageResolveError("unavailable")
    )
    images = SimpleNamespace(entrypoint_for=AsyncMock(side_effect=error))
    if refresh and fault == "transport":
        with pytest.raises(ImageResolveError, match="unavailable"):
            await provider_reason(
                images, "registry.test/ge/runner:main", "gcpbatch", refresh=True
            )
    else:
        reason = await provider_reason(
            images, "registry.test/ge/runner:main", "gcpbatch", refresh=refresh
        )
        assert reason == (
            "runner_image_missing: registry.test/ge/runner:main" if refresh else None
        )


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("reference_kind", ["pin", "tag"])
@pytest.mark.parametrize("provider", ["gcpbatch"])
async def test_publication_lookup_requires_fresh_resolution_capability(
    refresh, reference_kind, provider
):
    """Signed compatible publications require fresh availability at a phase gate."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.gcp_batch.registry import ImageResolveError
    from ge_core.runner_images import compatible_publication, expected_entrypoint

    labels = {
        runner_contract.HARBOR_COMMIT_LABEL: "a" * 40,
        runner_contract.REQUIREMENTS_LABEL: "b" * 16,
        runner_contract.BOOTSTRAP_LABEL: "c" * 16,
        runner_contract.RECIPE_LABEL: "d" * 16,
    }
    contract = runner_contract.image_contract_digest(labels)
    digest = "registry.test/ge/runner@sha256:" + "f" * 64
    reference = digest if reference_kind == "pin" else "registry.test/ge/runner:main"
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=digest),
        labels_for=AsyncMock(return_value=labels),
        entrypoint_for=AsyncMock(return_value=expected_entrypoint(provider)),
    )
    verifier = AsyncMock(return_value=True)
    if refresh:
        with pytest.raises(ImageResolveError, match="fresh resolution"):
            await compatible_publication(
                images,
                reference,
                provider,
                contract=contract,
                publication_verifier=verifier,
                refresh=True,
            )
        images.digest_for.assert_not_awaited()
        verifier.assert_not_awaited()
    else:
        assert (
            await compatible_publication(
                images,
                reference,
                provider,
                contract=contract,
                publication_verifier=verifier,
            )
            == digest
        )
        verifier.assert_awaited_once_with(
            provider, "registry.test/ge/runner", contract, digest
        )


@pytest.mark.parametrize(
    "change", ["comment", "catalog", "toolchain", "provider", "directive"]
)
def test_recipe_tracks_only_runner_build_inputs(tmp_path, monkeypatch, change):
    """Only executable runner inputs invalidate the recipe contract."""
    root = runner_contract.repo_root()
    assert root is not None
    recipe = (root / "images/batch-runner/Dockerfile").read_text()
    path = tmp_path / "images/batch-runner/Dockerfile"
    path.parent.mkdir(parents=True)
    path.write_text(recipe)
    build_script = tmp_path / "scripts/build_batch_runner_image.py"
    build_script.parent.mkdir()
    build_script.write_text("# Stable executable-source fixture\n")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers=["packages/*"]\n'
    )
    project = tmp_path / "packages/ge-core"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        '[project]\nname="ge-core"\nversion="0.1"\n'
        '[build-system]\nrequires=["hatchling==1.32.0"]\n'
        'build-backend="hatchling.build"\n'
    )
    monkeypatch.setattr(runner_contract, "repo_root", lambda: tmp_path)
    runner_contract.recipe_ingredient.cache_clear()
    try:
        before = runner_contract.recipe_ingredient()
        if change == "comment":
            recipe = "# Clarify image build documentation\n" + recipe
        elif change == "catalog":
            recipe = recipe.replace(
                '"-m", "ge_core.adapters.cheaperinference_sync_cli"',
                '"-u", "-m", "ge_core.adapters.cheaperinference_sync_cli"',
            )
        elif change == "toolchain":
            recipe = recipe.replace(
                "ARG DENO_VERSION=v2.9.5", "ARG DENO_VERSION=v2.9.6"
            )
        elif change == "provider":
            recipe = recipe.replace(
                '"ge_core.gcp_batch.runner"', '"ge_core.gcp_batch.changed_runner"'
            )
        else:
            recipe = "# syntax=docker/dockerfile:1.7\n" + recipe
        path.write_text(recipe)
        runner_contract.recipe_ingredient.cache_clear()
        assert (runner_contract.recipe_ingredient() != before) == (
            change not in {"comment", "catalog"}
        )
    finally:
        runner_contract.recipe_ingredient.cache_clear()


def test_recipe_contract_public_exports_are_complete():
    """Star imports expose the same ingredients as named public imports."""
    assert {"RECIPE_LABEL", "recipe_ingredient", "hosted_metadata"} <= set(
        runner_contract.__all__
    )


def test_recipe_change_moves_contract(monkeypatch):
    """A Dockerfile tool or base change must invalidate the runner image."""
    before = runner_contract.runner_contract_digest()
    monkeypatch.setattr(runner_contract, "recipe_ingredient", lambda: "f" * 16)
    assert runner_contract.runner_contract_digest() != before


def test_retired_provider_cannot_request_publication():
    """Retired lanes cannot authorize new image builds through legacy identities."""
    from ge_core.runner_images import RunnerImageRequest

    with pytest.raises(ValueError, match="invalid runner provider"):
        RunnerImageRequest("awsbatch", "registry.test/ge/runner", "a" * 16, "b" * 40)
