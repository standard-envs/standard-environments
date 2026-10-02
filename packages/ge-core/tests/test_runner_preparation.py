"""Demand-driven runner preparation reuses only verified toolchains."""

import json
from pathlib import Path

import pytest

from ge_core import runner_contract


def test_recipe_change_moves_contract(monkeypatch):
    """A Dockerfile tool or base change must invalidate the runner image."""
    before = runner_contract.runner_contract_digest()
    monkeypatch.setattr(runner_contract, "recipe_ingredient", lambda: "f" * 16)
    assert runner_contract.runner_contract_digest() != before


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
