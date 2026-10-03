"""Retained Harbor directory outputs remain discoverable and scrubbed."""

import json
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from ge_api.services.run_outputs import JobOutputReference, load_stored_tree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    list_artifacts,
    read_artifact,
)
from ge_core.adapters.local_storage import LocalFileStorage


@pytest.mark.parametrize("shipped", [False, True])
async def test_manifest_directory_lists_only_retained_descendants(tmp_path, shipped):
    """Local and stored readers expose declared directory outputs through the catalog."""
    trial_dir = tmp_path / "job" / "trial"
    output = trial_dir / "artifacts/workspace/output"
    output.mkdir(parents=True)
    key = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
    (output / "review.json").write_text(json.dumps({"result": "ok", "key": key}))
    (output / "nested").mkdir()
    (output / "nested/probe.py").write_text("print('probe')\n")
    sibling = trial_dir / "artifacts/workspace/output-other"
    sibling.mkdir()
    (sibling / "private.txt").write_text("not a declared output")
    (trial_dir / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "destination": "artifacts/workspace/output",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/workspace/output/review.json",
                    "type": "file",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/workspace/output-other",
                    "type": "directory",
                    "status": "error",
                },
                {
                    "destination": "artifacts/../workspace",
                    "type": "directory",
                    "status": "ok",
                },
            ]
        )
    )
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "store")
        archive = await storage.put_dir_layered(trial_dir.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial_dir,
        PurePosixPath(".") if shipped else trial_dir.parent,
        "codex",
        tree=tree,
    )
    rows = list_artifacts(resolved)
    assert [row.name for row in rows] == [
        "artifacts/workspace/output/nested/probe.py",
        "artifacts/workspace/output/review.json",
    ]
    content = read_artifact(resolved, "artifacts/workspace/output/review.json")
    assert content is not None and content.kind == "output-file"
    assert key not in content.text and "[redacted:" in content.text
    assert (
        read_artifact(resolved, "artifacts/workspace/output-other/private.txt") is None
    )


def test_directory_output_refuses_symlinks(tmp_path):
    """A declared output directory cannot expose a symlinked host file."""
    trial_dir = tmp_path / "job/trial"
    output = trial_dir / "artifacts/workspace/output"
    output.mkdir(parents=True)
    target = tmp_path / "private.txt"
    target.write_text("private host data")
    (output / "leak.txt").symlink_to(target)
    (trial_dir / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "destination": "artifacts/workspace/output",
                    "type": "directory",
                    "status": "ok",
                }
            ]
        )
    )
    resolved = ResolvedTrialArtifacts(uuid4(), trial_dir, trial_dir.parent, "codex")
    assert list_artifacts(resolved) == []
    assert read_artifact(resolved, "artifacts/workspace/output/leak.txt") is None
