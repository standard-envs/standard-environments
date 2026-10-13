"""Every retained step is discoverable and combined playback keeps its provenance."""

import json
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from ge_api.services.run_outputs import StoredTree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    list_artifacts,
    open_artifact_download,
    read_artifact,
    read_sealed_trajectory,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest


def _trial(root):
    """Two agent trajectories reuse the same local step and tool-call IDs."""
    for name in ("first", "second"):
        agent = root / "trial/steps" / name / "agent"
        agent.mkdir(parents=True)
        document = {
            "schema_version": "ATIF-v1.7",
            "agent": {"name": "codex"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "tool_calls": [
                        {"tool_call_id": "call-1", "function_name": "shell"}
                    ],
                    "observation": {
                        "results": [{"source_call_id": "call-1", "content": "ok"}]
                    },
                }
            ],
            "final_metrics": {"total_prompt_tokens": 10},
        }
        (agent / "trajectory.json").write_text(json.dumps(document))
        (agent / "codex.txt").write_text(name)


def _assert_playback(resolved):
    """Discovery, synthetic root and downloads agree on both source trajectories."""
    names = {artifact.name for artifact in list_artifacts(resolved)}
    assert {
        "steps/first/agent/trajectory.json",
        "steps/second/agent/trajectory.json",
    } <= names
    combined = read_sealed_trajectory(resolved)
    assert combined["final_metrics"] == {"total_prompt_tokens": 20}
    assert [step["step_id"] for step in combined["steps"]] == [1, 2]
    assert [step["extra"]["trajectory_name"] for step in combined["steps"]] == [
        "steps/first",
        "steps/second",
    ]
    for step in combined["steps"]:
        assert (
            step["tool_calls"][0]["tool_call_id"]
            == step["observation"]["results"][0]["source_call_id"]
        )
    assert (
        combined["steps"][0]["tool_calls"][0]["tool_call_id"]
        != combined["steps"][1]["tool_calls"][0]["tool_call_id"]
    )
    content = read_artifact(resolved, "agent/trajectory.json")
    assert json.loads(content.text) == combined
    download = open_artifact_download(resolved, "agent/trajectory.json")
    assert json.loads("".join(download.chunks)) == combined


def test_local_step_artifacts_and_playback(tmp_path):
    """Local readers enumerate and join every expected agent step."""
    _trial(tmp_path)
    _assert_playback(
        ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    )


async def test_stored_step_artifacts_and_playback(tmp_path):
    """CAS readers use the same expected steps and verify each file by digest."""
    root = tmp_path / "source"
    _trial(root)
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(root)
    entries = decode_layer_manifest(await read_layer_manifest(storage, stored.digest))
    resolved = ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial"),
        PurePosixPath("."),
        "codex",
        StoredTree(storage, {entry.path: entry for entry in entries}),
    )
    _assert_playback(resolved)


@pytest.mark.parametrize("stored", [False, True])
async def test_mixed_inventory_keeps_original_root_artifact(tmp_path, stored):
    """Raw root evidence remains accessible beside synthetic step playback."""
    root = tmp_path / "source"
    _trial(root)
    agent = root / "trial/agent"
    agent.mkdir()
    original = {
        "session_id": "root-session",
        "steps": [],
        "final_metrics": {"total_prompt_tokens": 999},
    }
    (agent / "trajectory.json").write_text(json.dumps(original))
    resolved = ResolvedTrialArtifacts(uuid4(), root / "trial", root, "codex")
    if stored:
        storage = LocalFileStorage(tmp_path / "cas")
        layer = await storage.put_dir_layered(root)
        entries = decode_layer_manifest(
            await read_layer_manifest(storage, layer.digest)
        )
        resolved = ResolvedTrialArtifacts(
            uuid4(),
            PurePosixPath("trial"),
            PurePosixPath("."),
            "codex",
            StoredTree(storage, {entry.path: entry for entry in entries}),
        )
    assert "agent/root-trajectory.json" in {
        item.name for item in list_artifacts(resolved)
    }
    content = read_artifact(resolved, "agent/root-trajectory.json")
    assert json.loads(content.text) == original
    download = open_artifact_download(resolved, "agent/root-trajectory.json")
    assert json.loads("".join(download.chunks)) == original
    _assert_playback(resolved)


def test_catalog_enumerates_agent_steps_once(tmp_path, monkeypatch):
    """Transcript and trajectory discovery share one request-local inventory."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    original = trial_artifacts._agent_trajectory_entries
    calls = 0

    def counted(value):
        """Count inventory reads without replacing production discovery."""
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(trial_artifacts, "_agent_trajectory_entries", counted)
    assert list_artifacts(resolved)
    assert calls == 1
