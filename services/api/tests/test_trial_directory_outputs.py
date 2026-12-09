"""Retained Harbor directory outputs remain discoverable and scrubbed."""

import asyncio
import json
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from ge_api import performance
from ge_api.services.run_outputs import JobOutputReference, load_stored_tree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    list_artifacts,
    read_artifact,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import digest_bytes, encode_layer_manifest


@pytest.mark.parametrize("shipped", [False, True])
async def test_manifest_directory_lists_only_retained_descendants(tmp_path, shipped):
    """Local and stored readers list declared directory outputs."""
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


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("operation", ["list", "read"])
async def test_output_directory_survives_unrelated_run_file_cap(
    tmp_path, monkeypatch, shipped, operation
):
    """Declared outputs retain their own budget when agent files fill the run cap
    (scaled to 20 files)."""
    from ge_api.services import trial_artifacts as artifacts

    monkeypatch.setattr(artifacts, "MAX_RUN_FILES", 20)
    trial = tmp_path / "job/trial"
    output = trial / "artifacts/output"
    output.mkdir(parents=True)
    (output / "result.json").write_text('{"result":"ok"}\n')
    agent = trial / "agent"
    agent.mkdir()
    for index in range(artifacts.MAX_RUN_FILES):
        (agent / f"{index:05}.txt").touch()
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [{"destination": "artifacts/output", "type": "directory", "status": "ok"}]
        )
    )
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "store")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial,
        PurePosixPath(".") if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    if operation == "list":
        assert [row.name for row in list_artifacts(resolved)] == [
            "artifacts/output/result.json"
        ]
    else:
        content = read_artifact(resolved, "artifacts/output/result.json")
        assert content is not None and content.text == '{"result":"ok"}\n'


@pytest.mark.parametrize("invalid_type", [[], {}, None, 5])
@pytest.mark.parametrize("operation", ["list", "read"])
def test_malformed_manifest_type_does_not_hide_valid_output(
    tmp_path, invalid_type, operation
):
    """Malformed records are skipped without breaking valid artifact reads."""
    trial = tmp_path / "job/trial"
    output = trial / "artifacts/output"
    output.mkdir(parents=True)
    (output / "result.json").write_text("valid output\n")
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "destination": "artifacts/invalid",
                    "type": invalid_type,
                    "status": "ok",
                },
                {
                    "destination": "artifacts/output/result.json",
                    "type": "file",
                    "status": "ok",
                },
            ]
        )
    )
    resolved = ResolvedTrialArtifacts(uuid4(), trial, trial.parent, "codex")
    if operation == "list":
        assert [row.name for row in list_artifacts(resolved)] == [
            "artifacts/output/result.json"
        ]
    else:
        content = read_artifact(resolved, "artifacts/output/result.json")
        assert content is not None and content.text == "valid output\n"


async def test_reading_a_stored_tree_manifest_counts_as_bucket_time():
    """The tree manifest read, where a fresh lane client mints its token and opens its
    connection, lands in the request's `bucket_ms`."""
    manifest = encode_layer_manifest([])
    digest = digest_bytes(manifest)

    class SlowStorage:
        """A bucket whose manifest GET takes 30 ms."""

        async def get_prefix(self, name, max_bytes):
            """Return the manifest after a 30 ms wait."""
            assert name == digest
            await asyncio.sleep(0.03)
            return manifest

    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        tree = await load_stored_tree(JobOutputReference(None, SlowStorage(), digest))
    finally:
        performance._timings.reset(token)
    assert tree is not None
    assert timings.bucket_ms >= 25
