"""Per-step output catalogs retain namespace and final executed-step identity."""

import asyncio
import json
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pytest
from test_trial_artifacts_api import (
    LEAKED,
    RUNNER,
    STRANGER,
    _private,
    _run,
    _task,
    _write_output_archive,
    _write_output_file,
)

from ge_api.services.run_outputs import StoredTree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    list_artifacts,
    read_artifact,
    read_output_member,
)
from ge_api.testing import as_user
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest
from ge_core.models.task import TaskVisibility


def _directory_output(root: Path, content: str) -> None:
    """Write Harbor's relative directory manifest under one step's artifacts root."""
    output = root / "artifacts/writing/output/revised.html"
    output.parent.mkdir(parents=True)
    output.write_text(content)
    _private(output)
    manifest = root / "artifacts/manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "source": "/logs/artifacts/writing",
                    "destination": "artifacts/writing",
                    "type": "directory",
                    "status": "ok",
                    "service": "main",
                }
            ]
        )
    )
    _private(manifest)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "stored"])
async def test_step_outputs_keep_root_direct_directory_and_archive_parity(
    tmp_path, stored
):
    """Local and shipped catalogs read root and step declarations through safe paths."""
    root = tmp_path / "source"
    trial = root / "trial"
    _write_output_file(trial, payload=b"legacy root output")
    first = trial / "steps/z-first"
    final = trial / "steps/a-final"
    _directory_output(first, f"<h1>Earlier {LEAKED}</h1>")
    _write_output_archive(final)
    tree = None
    if stored:
        storage = LocalFileStorage(tmp_path / "cas")
        layer = await storage.put_dir_layered(root)
        entries = decode_layer_manifest(
            await read_layer_manifest(storage, layer.digest)
        )
        tree = StoredTree(storage, {entry.path: entry for entry in entries})
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("trial") if stored else trial,
        job_dir=PurePosixPath(".") if stored else root,
        agent_name="agent",
        tree=tree,
    )
    rows = await asyncio.to_thread(list_artifacts, resolved)
    names = {row.name for row in rows}
    assert "artifacts/final.md" in names
    assert "steps/z-first/artifacts/writing/output/revised.html" in names
    assert "steps/a-final/artifacts/tmp/apex_final.tar.gz" in names
    earlier = await asyncio.to_thread(
        read_artifact, resolved, "steps/z-first/artifacts/writing/output/revised.html"
    )
    assert (
        earlier is not None and "Earlier" in earlier.text and LEAKED not in earlier.text
    )
    archived = await asyncio.to_thread(
        read_output_member,
        resolved,
        "steps/a-final/artifacts/tmp/apex_final.tar.gz",
        "app/answer.md",
    )
    assert (
        archived is not None
        and "retained result" in archived.text
        and LEAKED not in archived.text
    )


async def test_listing_exposes_only_recorded_final_step_to_redacted_readers(
    client, session, users, tmp_path
):
    """Early stop uses executed order and reveals no private Harbor control payload."""
    task = await _task(
        session, name="step-output-identity", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    trial.harbor_payload = {
        "step_results": [{"step_name": "z-first"}, {"step_name": "a-stopped"}],
        "config": {
            "steps": [
                {"name": "z-first"},
                {"name": "a-stopped"},
                {"name": "unexecuted-last"},
            ],
            "control_secret": LEAKED,
        },
    }
    await session.flush()
    directory = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_file(directory)
    _directory_output(directory / "steps/z-first", "<h1>Earlier</h1>")
    _directory_output(directory / "steps/a-stopped", "<h1>Final executed</h1>")
    listing = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(STRANGER)
    )
    assert listing.status_code == 200, listing.text
    rows = listing.json()
    assert all(row["final_step_name"] == "a-stopped" for row in rows)
    assert LEAKED not in listing.text and "control_secret" not in listing.text
    final = await client.get(
        f"/trials/{trial.trial_id}/artifacts/steps/a-stopped/artifacts/writing/output/revised.html",
        headers=as_user(STRANGER),
    )
    assert final.status_code == 200, final.text
    assert final.json()["text"] == "<h1>Final executed</h1>"
    trial.harbor_payload = {
        "step_results": [
            {"step_name": "z-first"},
            {"exception_info": {"message": "bad step record"}},
        ]
    }
    await session.flush()
    malformed = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    assert malformed.status_code == 200, malformed.text
    assert all(row["final_step_name"] is None for row in malformed.json())
