"""The runner-image contract: the toolchain the image supplies, never the code,
which each job ships itself (`ge_core.runner_code`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core import runner_contract
from ge_core.runner_contract import (
    BOOTSTRAP_LABEL,
    HARBOR_COMMIT_LABEL,
    RECIPE_LABEL,
    REQUIREMENTS_LABEL,
    bootstrap_ingredient,
    contract_digest,
    contract_mismatch_reason,
    harbor_commit_ingredient,
    image_contract_digest,
    repo_root,
    requirements_ingredient,
    runner_contract_digest,
    worker_runner_contract_digest,
)


def test_failed_requirement_export_recovers_in_the_same_process(tmp_path, monkeypatch):
    """One failed export cannot disable runner preparation until restart."""
    import subprocess
    from unittest.mock import Mock

    from ge_core import runner_code

    monkeypatch.setattr(runner_contract, "repo_root", lambda: tmp_path)
    export = Mock(
        side_effect=[
            subprocess.CalledProcessError(1, ["uv", "export"]),
            "anyio==4.12.0\n",
            "anyio==4.12.0\n",
        ]
    )
    monkeypatch.setattr(runner_code, "export_requirements", export)
    assert requirements_ingredient() is None
    expected = runner_code.requirements_digest("anyio==4.12.0\n")
    assert requirements_ingredient() == expected
    assert requirements_ingredient() == expected
    assert export.call_count == 3


#: The recipe read parses the whole workspace on every call; its own tests cover it.
FIXED_RECIPE = "2" * 16


@pytest.fixture
def fixed_recipe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the slow recipe ingredient; the digest composition stays real."""
    monkeypatch.setattr(runner_contract, "recipe_ingredient", lambda: FIXED_RECIPE)


def _labels(**overrides: str) -> dict[str, str]:
    """What `images/batch-runner/Dockerfile` bakes for this checkout."""
    requirements = requirements_ingredient()
    assert requirements is not None
    return {
        HARBOR_COMMIT_LABEL: harbor_commit_ingredient(),
        REQUIREMENTS_LABEL: requirements,
        BOOTSTRAP_LABEL: bootstrap_ingredient(),
        RECIPE_LABEL: runner_contract.recipe_ingredient(),
        "ge.source_commit": "66b5410c4ac8b53085e18c7e192233a4299a6fcf",
        "ge.built_at": "2026-09-23T00:00:00Z",
        **overrides,
    }


@pytest.mark.usefixtures("fixed_recipe")
def test_the_digest_is_the_harbor_pin_the_lock_and_the_bootstrap() -> None:
    """The digest binds the pin, the lock, the bootstrap and the recipe."""
    requirements = requirements_ingredient()
    assert requirements is not None
    expected = contract_digest(
        harbor_commit=harbor_commit_ingredient(),
        requirements=requirements,
        bootstrap=bootstrap_ingredient(),
        recipe=FIXED_RECIPE,
    )
    assert runner_contract_digest() == expected
    assert worker_runner_contract_digest() == expected


@pytest.mark.usefixtures("fixed_recipe")
def test_an_image_built_from_this_checkout_matches() -> None:
    """An image built here carries the contract this worker computes."""
    assert image_contract_digest(_labels()) == runner_contract_digest()


@pytest.mark.usefixtures("fixed_recipe")
def test_a_harbor_pin_change_moves_the_digest(monkeypatch) -> None:
    """A different Harbor pin invalidates the runner image."""
    before = runner_contract_digest()
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "f" * 40)
    assert runner_contract_digest() != before


@pytest.mark.usefixtures("fixed_recipe")
def test_a_lock_change_moves_the_digest(monkeypatch) -> None:
    """A different lock export invalidates the runner image."""
    before = runner_contract_digest()
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: "0" * 16)
    assert runner_contract_digest() != before


@pytest.mark.usefixtures("fixed_recipe")
def test_a_bootstrap_change_moves_the_digest(monkeypatch) -> None:
    """A different entrypoint script invalidates the runner image."""
    before = runner_contract_digest()
    monkeypatch.setattr(runner_contract, "bootstrap_ingredient", lambda: "0" * 16)
    assert runner_contract_digest() != before


@pytest.mark.usefixtures("fixed_recipe")
def test_a_recipe_change_moves_the_digest(monkeypatch) -> None:
    """A Dockerfile tool or base change invalidates the runner image."""
    before = runner_contract_digest()
    monkeypatch.setattr(runner_contract, "recipe_ingredient", lambda: "f" * 16)
    assert runner_contract_digest() != before


@pytest.mark.usefixtures("fixed_recipe")
def test_an_image_with_an_older_lock_is_behind() -> None:
    """An image built for another lock is behind this worker."""
    image = image_contract_digest(_labels(**{REQUIREMENTS_LABEL: "2d1b4e740f99fb6f"}))
    assert image is not None and image != runner_contract_digest()


@pytest.mark.usefixtures("fixed_recipe")
def test_an_image_that_still_bakes_code_has_no_contract() -> None:
    """The labels a pre-per-job image carries (187/426): schema plus Harbor."""
    before = {
        "ge.manifest_schema": "2d1b4e740f99fb6f",
        HARBOR_COMMIT_LABEL: harbor_commit_ingredient(),
        "ge.runner_contract": "a6803a9d93a8c204",
    }
    assert image_contract_digest(before) is None
    assert image_contract_digest({}) is None
    assert image_contract_digest(_labels(**{BOOTSTRAP_LABEL: ""})) is None


def test_the_lock_digest_ignores_annotations() -> None:
    from ge_core.runner_code import requirements_digest

    pinned = "anyio==4.12.0\nhttpx==0.28.1\n"
    annotated = "# generated by uv\nhttpx==0.28.1\n    # via ge-core\nanyio==4.12.0\n"
    assert requirements_digest(pinned) == requirements_digest(annotated)
    assert requirements_digest(pinned) != requirements_digest("anyio==4.12.1\n")


def test_repo_root_is_none_outside_any_checkout(tmp_path: Path) -> None:
    assert repo_root(cwd=tmp_path) is None


def test_worker_digest_env_override_wins_over_the_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GE_RUNNER_CONTRACT", "deployed-digest")
    assert worker_runner_contract_digest() == "deployed-digest"


def test_contract_mismatch_reason_is_none_on_a_match() -> None:
    reason = contract_mismatch_reason(
        image_digest="repo@sha256:" + "a" * 64,
        image_contract="abc123",
        worker_contract="abc123",
        source_commit="deadbeef",
        built_at="2026-09-09T00:00:00Z",
    )
    assert reason is None


def test_an_image_that_predates_per_job_code_is_refused() -> None:
    """Launching it would run the code baked into it, not the worker's."""
    reason = contract_mismatch_reason(
        image_digest="repo@sha256:" + "a" * 64,
        image_contract=None,
        worker_contract="abc123",
        source_commit=None,
        built_at=None,
    )
    assert reason is not None
    assert reason.startswith("runner_image_behind_contract:")
    assert "predates per-job runner code" in reason
    assert "a compatible runner image is required" in reason


def test_contract_mismatch_reason_is_none_when_the_worker_digest_is_unknown() -> None:
    reason = contract_mismatch_reason(
        image_digest="repo@sha256:" + "a" * 64,
        image_contract="abc123",
        worker_contract=None,
        source_commit=None,
        built_at=None,
    )
    assert reason is None


def test_contract_mismatch_reason_names_both_digests_commit_and_built_at() -> None:
    reason = contract_mismatch_reason(
        image_digest="repo@sha256:" + "e" * 64,
        image_contract="old-contract",
        worker_contract="new-contract",
        source_commit="abc1234",
        built_at="2026-09-01T00:00:00Z",
        configured_reference="repo:main",
    )
    assert reason is not None
    assert "runner_image_behind_contract" in reason
    assert "repo@sha256:" + "e" * 64 in reason
    assert "old-contract" in reason
    assert "new-contract" in reason
    assert "abc1234" in reason
    assert "2026-09-01T00:00:00Z" in reason
    assert "a compatible runner image is required" in reason


def test_contract_mismatch_reason_prepares_pinned_and_tagged_references() -> None:
    """Pinned and mutable references both request compatible publications."""
    common = dict(
        image_digest="repo@sha256:" + "e" * 64,
        image_contract="old-contract",
        worker_contract="new-contract",
        source_commit="abc1234",
        built_at="2026-09-01T00:00:00Z",
        reference_setting="GE_GCPBATCH__RUNNER_IMAGE",
    )
    pinned = contract_mismatch_reason(
        configured_reference="repo@sha256:" + "e" * 64, **common
    )
    tagged = contract_mismatch_reason(configured_reference="repo:main", **common)
    assert pinned is not None and tagged is not None
    assert "a compatible runner image is required" in pinned
    assert pinned == tagged


def test_contract_refusal_leaves_recovery_to_the_callers():
    """Terminal refusal messages leave recovery decisions to the caller."""
    reason = contract_mismatch_reason(
        image_digest="repo@sha256:" + "a" * 64,
        image_contract="old",
        worker_contract="new",
        source_commit=None,
        built_at=None,
    )
    assert reason is not None
    assert "automatically" not in reason
    assert "a compatible runner image is required" in reason
