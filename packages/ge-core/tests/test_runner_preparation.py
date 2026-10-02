"""Demand-driven runner preparation reuses only verified toolchains."""

import json
from pathlib import Path

import pytest

from ge_core import runner_contract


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


def test_existing_toolchain_keeps_contract_until_automatic_activation(monkeypatch):
    """Foundation rollout keeps pre-recipe published toolchains compatible."""
    monkeypatch.delenv("GE_RUNNER_CONTRACT", raising=False)
    monkeypatch.delenv("GE_RUNNER_METADATA", raising=False)
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "a" * 40)
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: "b" * 16)
    monkeypatch.setattr(runner_contract, "bootstrap_ingredient", lambda: "c" * 16)
    labels = {
        "ge.harbor.commit": "a" * 40,
        "ge.requirements": "b" * 16,
        "ge.bootstrap": "c" * 16,
    }
    assert (
        runner_contract.worker_runner_contract_digest()
        == runner_contract.image_contract_digest(labels)
    )
