"""Every retained step is discoverable and combined playback keeps its provenance."""

import json
from pathlib import Path, PurePosixPath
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


def test_combined_playback_preserves_serialized_observation_call_scope(tmp_path):
    """Serialized results retain their encoding and match trajectory-scoped calls."""
    _trial(tmp_path)
    for name in ("first", "second"):
        path = tmp_path / "trial/steps" / name / "agent/trajectory.json"
        document = json.loads(path.read_text())
        document["steps"][0]["observation"] = json.dumps(
            document["steps"][0]["observation"]
        )
        path.write_text(json.dumps(document))
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    combined = read_sealed_trajectory(resolved)
    assert combined is not None
    for step, name in zip(combined["steps"], ("first", "second"), strict=True):
        observation = step["observation"]
        assert isinstance(observation, str)
        result = json.loads(observation)["results"][0]
        expected = f"steps/{name}:call-1"
        assert result["source_call_id"] == expected
        assert step["tool_calls"][0]["tool_call_id"] == expected
        assert result["content"] == "ok"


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


async def test_stored_steps_override_incomplete_live_snapshot(tmp_path):
    """Finished stored playback includes steps absent from the live publisher."""
    root = tmp_path / "source"
    _trial(root)
    live = root / "trial/.ge-live"
    live.mkdir()
    (live / "trajectory.json").write_text(
        json.dumps(
            {
                "stream_ref": "retained-stream",
                "trajectory": {"steps": [], "session_id": "incomplete-live"},
            }
        )
    )
    storage = LocalFileStorage(tmp_path / "cas")
    layer = await storage.put_dir_layered(root)
    entries = decode_layer_manifest(await read_layer_manifest(storage, layer.digest))
    resolved = ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial"),
        PurePosixPath("."),
        "codex",
        StoredTree(storage, {entry.path: entry for entry in entries}),
    )
    combined = read_sealed_trajectory(resolved, stream_ref="retained-stream")
    assert len(combined["steps"]) == 2
    assert combined["final_metrics"]["total_prompt_tokens"] == 20


def test_local_artifact_step_inventory_stops_before_materializing_all_entries(
    tmp_path, monkeypatch
):
    """Local enumeration stops at overflow before reading the entire directory."""
    from ge_api.services import trial_artifacts

    steps = tmp_path / "trial/steps"
    steps.mkdir(parents=True)
    for index in range(1002):
        (steps / str(index)).mkdir()
    original = trial_artifacts.os.scandir
    consumed = 0

    class CountedScan:
        """A real directory stream with an over-enumeration sentinel."""

        def __enter__(self):
            """Open the production directory stream."""
            self.scan = original(steps)
            return self

        def __iter__(self):
            """Fail if discovery consumes beyond the overflow entry."""
            nonlocal consumed
            for entry in self.scan:
                consumed += 1
                assert consumed <= 1001, "unbounded artifact inventory consumed"
                yield entry

        def __exit__(self, *args):
            """Close the underlying directory descriptor."""
            self.scan.close()

    def counted(path):
        """Supply the guarded scan only to the requested directory."""
        assert Path(path) == steps
        return CountedScan()

    monkeypatch.setattr(trial_artifacts.os, "scandir", counted)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    assert trial_artifacts._agent_trajectory_entries(resolved) == []
    assert consumed == 1001


def test_stored_artifact_step_inventory_stops_at_overflow(tmp_path):
    """Stored discovery rejects overflow before building every retained name."""
    from ge_api.services import trial_artifacts
    from ge_core.layer_manifest import tree_entries

    root = tmp_path / "source"
    for index in range(1002):
        (root / "trial/steps" / str(index)).mkdir(parents=True)
    consumed = 0

    class CountedEntries(dict):
        """Retain real manifest entries while observing reader consumption."""

        def __iter__(self):
            """Fail if discovery traverses beyond its overflow boundary."""
            nonlocal consumed
            for path in super().__iter__():
                if path.startswith("trial/steps/"):
                    consumed += 1
                    assert consumed <= 1001, "unbounded stored inventory consumed"
                yield path

    entries = CountedEntries({entry.path: entry for entry in tree_entries(root)})
    resolved = ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial"),
        PurePosixPath("."),
        "codex",
        StoredTree(LocalFileStorage(tmp_path / "cas"), entries),
    )
    assert trial_artifacts._agent_trajectory_entries(resolved) == []
    assert consumed == 1001
