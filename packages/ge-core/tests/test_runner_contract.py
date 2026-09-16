"""233c: the runner-contract digest and its mismatch-reason helpers."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from ge_core import runner_contract
from ge_core.runner_contract import (
    CONTRACT_PATHS,
    contract_mismatch_reason,
    contract_unknown_side,
    repo_root,
    runner_contract_digest,
    worker_runner_contract_digest,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _write_tree(root: Path) -> None:
    for rel in CONTRACT_PATHS:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"content of {rel}\n")


def test_digest_is_stable_across_an_unrelated_file_change(tmp_path: Path) -> None:
    _write_tree(tmp_path)
    before = runner_contract_digest(tmp_path)

    (
        tmp_path / "packages" / "ge-core" / "src" / "ge_core" / "other_module.py"
    ).write_text("unrelated = 1\n", encoding="utf-8")
    (
        tmp_path / "packages" / "ge-core" / "src" / "ge_core" / "other_module.py"
    ).parent.mkdir(parents=True, exist_ok=True)

    after = runner_contract_digest(tmp_path)
    assert after == before


def test_a_changed_contract_path_changes_the_digest(tmp_path: Path) -> None:
    _write_tree(tmp_path)
    before = runner_contract_digest(tmp_path)

    for rel in CONTRACT_PATHS:
        variant = tmp_path.parent / (tmp_path.name + "-variant")
        shutil.copytree(tmp_path, variant)
        (variant / rel).write_text("changed\n")

        after = runner_contract_digest(variant)
        assert after != before, f"editing {rel} did not move the digest"
        shutil.rmtree(variant)


def test_the_manifest_object_path_helpers_move_the_digest(tmp_path: Path) -> None:
    """Codex review round 1 finding 3: manifest_schema_hash() covers the
    model schemas, not manifest_object()/done_object()/error_object()."""
    _write_tree(tmp_path)
    before = runner_contract_digest(tmp_path)

    manifest_path = tmp_path / "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("def manifest_object(job_id, phase): return 'changed'\n")

    after = runner_contract_digest(tmp_path)
    assert after != before


def test_build_time_and_runtime_digests_agree_for_the_real_checkout() -> None:
    """No mocks: both call paths hash the same files on disk in this repo."""
    build_time = runner_contract_digest(REPO_ROOT)

    detected_root = repo_root(cwd=REPO_ROOT)
    assert detected_root is not None
    runtime = runner_contract_digest(detected_root)

    assert build_time == runtime
    assert build_time == worker_runner_contract_digest()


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


def test_worker_digest_is_unknown_when_a_contract_path_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("GE_RUNNER_CONTRACT", raising=False)
    monkeypatch.setattr(runner_contract, "repo_root", lambda cwd=None: tmp_path)
    runner_contract._INCOMPLETE_LOGGED.clear()
    with caplog.at_level(logging.INFO, logger="ge_core.runner_contract"):
        assert worker_runner_contract_digest() is None
        assert worker_runner_contract_digest() is None
    unknown = [r for r in caplog.records if "runner contract unknown" in r.message]
    assert len(unknown) == 1
    assert "images/batch-runner/Dockerfile" in unknown[0].message


def test_contract_hashes_the_named_object_store_the_live_relay_depends_on() -> None:
    assert "packages/ge-core/src/ge_core/gcp_batch/objects.py" in CONTRACT_PATHS
