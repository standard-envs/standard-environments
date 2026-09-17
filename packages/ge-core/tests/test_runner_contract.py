"""426: the runner-contract digest (schema + Harbor pin) and its mismatch helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core import runner_contract
from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash
from ge_core.runner_contract import (
    HARBOR_COMMIT_LABEL,
    RUNNER_CONTRACT_LABEL,
    contract_digest,
    contract_mismatch_reason,
    contract_unknown_side,
    harbor_commit_ingredient,
    image_contract_digest,
    repo_root,
    runner_contract_digest,
    worker_runner_contract_digest,
)

#: Production shape: the labels `images/batch-runner/Dockerfile` bakes.
_LIVE_GCP_LABELS = {
    MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
    HARBOR_COMMIT_LABEL: harbor_commit_ingredient(),
    "ge.source_commit": "66b5410c4ac8b53085e18c7e192233a4299a6fcf",
    "ge.built_at": "2026-09-16T23:33:51Z",
    RUNNER_CONTRACT_LABEL: "a6803a9d93a8c204",
}


def test_the_digest_is_the_schema_and_the_harbor_pin_only() -> None:
    expected = contract_digest(
        manifest_schema=manifest_schema_hash(),
        harbor_commit=harbor_commit_ingredient(),
    )
    assert runner_contract_digest() == expected
    assert worker_runner_contract_digest() == expected


def test_a_source_only_change_does_not_move_the_digest(monkeypatch) -> None:
    """426: 22 merges since 09-10 touched runner sources without touching the
    boundary; none of them may flip a lane to `rebuild_required`."""
    before = runner_contract_digest()

    def _no_reads(self: Path) -> bytes:
        raise AssertionError(f"the contract read {self}")

    monkeypatch.setattr(Path, "read_bytes", _no_reads)
    assert runner_contract_digest() == before


def test_a_schema_change_moves_the_digest(monkeypatch) -> None:
    before = runner_contract_digest()
    monkeypatch.setattr(runner_contract, "manifest_schema_hash", lambda: "0" * 16)
    assert runner_contract_digest() != before


def test_a_harbor_pin_change_moves_the_digest(monkeypatch) -> None:
    before = runner_contract_digest()
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "f" * 40)
    assert runner_contract_digest() != before


def test_an_image_built_before_426_matches_from_its_ingredient_labels() -> None:
    """The live GCP image carries an old-algorithm `ge.runner_contract`; the
    ingredient labels alone decide, so it needs no rebuild."""
    assert image_contract_digest(_LIVE_GCP_LABELS) == runner_contract_digest()


def test_an_image_with_an_older_schema_label_is_behind() -> None:
    labels = {**_LIVE_GCP_LABELS, MANIFEST_SCHEMA_LABEL: "2d1b4e740f99fb6f"}
    image = image_contract_digest(labels)
    assert image is not None and image != runner_contract_digest()


def test_image_contract_is_unknown_without_both_ingredient_labels() -> None:
    assert image_contract_digest({MANIFEST_SCHEMA_LABEL: "a" * 16}) is None
    assert image_contract_digest({HARBOR_COMMIT_LABEL: "b" * 40}) is None
    assert (
        image_contract_digest({MANIFEST_SCHEMA_LABEL: "", HARBOR_COMMIT_LABEL: "b"})
        is None
    )
    assert image_contract_digest({}) is None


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


def test_contract_mismatch_reason_is_none_when_the_image_label_is_absent() -> None:
    """A pre-233c image: the schema-label check alone governs it."""
    reason = contract_mismatch_reason(
        image_digest="repo@sha256:" + "a" * 64,
        image_contract=None,
        worker_contract="abc123",
        source_commit=None,
        built_at=None,
    )
    assert reason is None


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
    assert "make build-batch-runner" in reason


def test_contract_unknown_side_names_the_worker_when_its_digest_is_missing() -> None:
    assert (
        contract_unknown_side(image_contract="abc123", worker_contract=None) == "worker"
    )


def test_contract_unknown_side_names_the_image_when_its_label_is_missing() -> None:
    assert (
        contract_unknown_side(image_contract=None, worker_contract="abc123") == "image"
    )


def test_contract_unknown_side_is_none_when_both_are_known() -> None:
    assert (
        contract_unknown_side(image_contract="abc123", worker_contract="abc123") is None
    )


def test_contract_mismatch_reason_tells_a_digest_pinned_setting_to_repoint() -> None:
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
    assert "then point GE_GCPBATCH__RUNNER_IMAGE at the newly pushed image" in pinned
    assert "then point" not in tagged
