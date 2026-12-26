"""Every retained step is discoverable and combined playback keeps its provenance."""

import json
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.routers import trials
from ge_api.services import transfer_metering
from ge_api.services.run_outputs import StoredTree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    list_artifacts,
    open_artifact_download,
    read_artifact,
    read_sealed_trajectory,
)
from ge_cli_core.scrubber import scrub, scrub_structure
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest


@pytest.fixture
def metered_download(monkeypatch):
    """Provide the caller's attribution and capture the response's meter write."""
    record = AsyncMock()
    monkeypatch.setattr(transfer_metering, "_record_best_effort", record)
    return (
        transfer_metering.TransferMeta(
            user_id="owner",
            organization_id="f834127f-bfff-4def-a8ca-6da66931c3b9",
            feature="artifact_download",
            subject_kind="trial",
            subject_id="f6160d41-ea41-43b5-bc3b-76075c83057b",
        ),
        record,
    )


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

    def counted(value, **options):
        """Count inventory reads without replacing production discovery."""
        nonlocal calls
        calls += 1
        return original(value, **options)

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


@pytest.mark.parametrize("stored", [False, True])
async def test_combined_preview_tail_is_bounded_in_utf8_bytes(
    tmp_path, monkeypatch, stored
):
    """Multibyte messages obey the same byte cap as ordinary artifact previews."""
    from ge_api.services import trial_artifacts

    root = tmp_path / "source"
    _trial(root)
    for path in (root / "trial/steps").glob("*/agent/trajectory.json"):
        document = json.loads(path.read_text())
        document["steps"][0]["message"] = "🐬" * 200
        path.write_text(json.dumps(document, ensure_ascii=False))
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
    monkeypatch.setattr(trial_artifacts, "MAX_ARTIFACT_BYTES", 1001)
    preview = read_artifact(resolved, "agent/trajectory.json")
    assert preview is not None and preview.truncated
    download = open_artifact_download(resolved, "agent/trajectory.json")
    assert download is not None
    encoded = "".join(download.chunks).encode("utf-8")
    assert preview.size_bytes == len(encoded)
    assert len(preview.text.encode("utf-8")) <= 1001
    assert preview.text == encoded[-1001:].decode("utf-8", errors="ignore")


def test_combined_expansion_is_refused_before_rewriting(tmp_path, monkeypatch):
    """Small source files cannot multiply long names into an oversized allocation."""
    from ge_api.services import trial_artifacts

    name = "x" * 200
    path = tmp_path / "trial/steps" / name / "agent/trajectory.json"
    path.parent.mkdir(parents=True)
    document = {"steps": [{"step_id": 1, "tool_calls": [{"tool_call_id": "a"}] * 50}]}
    path.write_text(json.dumps(document))
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    monkeypatch.setattr(
        trial_artifacts, "MAX_AUTHORITATIVE_BYTES", path.stat().st_size + 2000
    )

    def refuse_combination(*args, **kwargs):
        """The growth guard must run before allocating rewritten references."""
        raise AssertionError("oversized combination allocated")

    monkeypatch.setattr(trial_artifacts, "combine_trajectories", refuse_combination)
    assert read_sealed_trajectory(resolved) is None
    assert open_artifact_download(resolved, "agent/trajectory.json") is None
    assert (
        open_artifact_download(resolved, f"steps/{name}/agent/trajectory.json")
        is not None
    )


def test_combined_download_scrubs_complete_values_lazily(tmp_path, monkeypatch):
    """Download construction never eagerly serializes and scrubs the whole trace."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    for path in (tmp_path / "trial/steps").glob("*/agent/trajectory.json"):
        document = json.loads(path.read_text())
        document["steps"][0]["message"] = "visible " * 500
        path.write_text(json.dumps(document))
    calls = []

    def observe_scrub(text):
        """Record complete value sizes without changing the JSON fixture."""
        calls.append(len(text))
        return text

    resolved = ResolvedTrialArtifacts(
        uuid4(), tmp_path / "trial", tmp_path, "codex", scrubber=observe_scrub
    )
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 64)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 128)
    monkeypatch.setattr(trial_artifacts, "_MAX_BUFFER_CHARS", 256)
    download = open_artifact_download(resolved, "agent/trajectory.json")
    assert download is not None
    assert calls == []
    parsed = json.loads("".join(download.chunks))
    assert len(parsed["steps"]) == 2
    assert len(calls) > 1
    assert calls.count(len("visible " * 500)) == 2
    assert max(calls) == len("visible " * 500)


def test_combined_encoded_observation_obeys_final_byte_budget(tmp_path, monkeypatch):
    """Nested JSON escaping cannot exceed the final combined-document byte limit."""
    from ge_api.services import trial_artifacts

    path = tmp_path / "trial/steps/first/agent/trajectory.json"
    path.parent.mkdir(parents=True)
    observation = json.dumps(
        {"results": [{"source_call_id": "a", "content": "🐬" * 400}]},
        ensure_ascii=False,
    )
    path.write_text(
        json.dumps(
            {"steps": [{"step_id": 1, "observation": observation}]}, ensure_ascii=False
        )
    )
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    monkeypatch.setattr(
        trial_artifacts, "MAX_AUTHORITATIVE_BYTES", path.stat().st_size * 2
    )
    assert read_sealed_trajectory(resolved) is None


@pytest.mark.parametrize("padding", [235, 247, 495])
def test_combined_json_masks_credentials_across_old_chunk_boundaries(
    monkeypatch, padding
):
    """Whole-value masking preserves credentials that straddle former hard cuts."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.scrubber import scrub, scrub_structure

    secret = "sk-" + "aB3xY9" * 8
    document = {
        "message": "x" * padding + " " + secret + " trailing" * 100,
        "authorization": "opaque credential",
    }
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 64)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 128)
    monkeypatch.setattr(trial_artifacts, "_MAX_BUFFER_CHARS", 256)
    rendered = "".join(trial_artifacts._scrubbed_json_chunks(document, scrub))
    assert secret not in rendered
    assert "opaque credential" not in rendered
    assert json.loads(rendered) == scrub_structure(document, scrub)


def test_combined_structure_is_refused_before_json_allocation(tmp_path, monkeypatch):
    """Tiny-object expansion is rejected before the JSON object graph is allocated."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    monkeypatch.setattr(trial_artifacts, "MAX_TRAJECTORY_STRUCTURE", 10, raising=False)

    def refuse_parsing(*args, **kwargs):
        """Parsing must not start after the structural budget is exhausted."""
        raise AssertionError("JSON allocated before structural check")

    monkeypatch.setattr(trial_artifacts.json, "loads", refuse_parsing)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    assert read_sealed_trajectory(resolved) is None


def test_combined_structure_budget_is_shared_between_steps(tmp_path, monkeypatch):
    """Individually acceptable steps still obey one combined structural budget."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    payload = (tmp_path / "trial/steps/first/agent/trajectory.json").read_bytes()
    used = 1000 - trial_artifacts.trajectory_structure_budget(payload, 1000)
    monkeypatch.setattr(trial_artifacts, "MAX_TRAJECTORY_STRUCTURE", used)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    assert read_sealed_trajectory(resolved) is None


def test_trajectory_structure_ignores_escaped_string_punctuation():
    """String contents cannot consume the container budget or conceal nesting."""
    from ge_api.services import trial_artifacts

    payload = json.dumps({"message": '"{}[],: ' * 100}).encode()
    assert trial_artifacts.trajectory_structure_budget(payload, 2) == 0
    nested = b"[" * 65 + b"0" + b"]" * 65
    assert trial_artifacts.trajectory_structure_budget(nested, 1000) == -1


def test_concurrent_trajectory_reads_never_return_none(tmp_path, monkeypatch):
    """STA-1583: concurrent trajectory reads never drop to None from a busy slot."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    root_only = ResolvedTrialArtifacts(
        uuid4(), tmp_path / "trial/steps/first", tmp_path, "codex"
    )
    barrier = threading.Barrier(4, timeout=5)
    real_read = trial_artifacts._read_bounded_trajectories

    def synced_read(entries, *, max_bytes=None):
        """Hold all four readers inside the read path simultaneously."""
        barrier.wait()
        return real_read(entries, max_bytes=max_bytes)

    monkeypatch.setattr(trial_artifacts, "_read_bounded_trajectories", synced_read)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(read_sealed_trajectory, resolved),
            pool.submit(trial_artifacts.read_trajectory_metrics_source, resolved),
            pool.submit(
                trial_artifacts.read_root_trajectory_source,
                root_only,
                max_bytes=1024 * 1024,
            ),
            pool.submit(read_sealed_trajectory, resolved),
        ]
        results = [future.result(timeout=5) for future in futures]
    assert all(result is not None for result in results)


@pytest.mark.parametrize("encoded", [json.dumps([{}] * 200), "[" * 65 + "0" + "]" * 65])
def test_encoded_observation_is_bounded_before_parsing(tmp_path, monkeypatch, encoded):
    """Encoded observations obey structure and depth caps before nested allocation."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    path = tmp_path / "trial/steps/first/agent/trajectory.json"
    document = json.loads(path.read_text())
    document["steps"][0]["observation"] = encoded
    path.write_text(json.dumps(document))
    loads = json.loads

    def guarded_loads(value, *args, **kwargs):
        """Catch a nested allocation that must be rejected by the budget first."""
        assert value != encoded, "nested observation parsed before structure check"
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(trial_artifacts, "MAX_TRAJECTORY_STRUCTURE", 150)
    monkeypatch.setattr(trial_artifacts.json, "loads", guarded_loads)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    assert read_sealed_trajectory(resolved) is None


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize(
    "name", ["steps/first/agent/trajectory.json", "agent/root-trajectory.json"]
)
async def test_direct_trajectory_download_masks_boundary_credentials(
    tmp_path, monkeypatch, stored, name
):
    """Direct step and original-root downloads preserve whole-value scrub context."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.scrubber import scrub, scrub_structure

    root = tmp_path / "source"
    _trial(root)
    secret = "sk-" + "aB3xY9" * 8
    document = {
        "message": "x" * 235 + " " + secret + " trailing" * 100,
        "authorization": "opaque credential",
    }
    relative = "agent/trajectory.json" if name.startswith("agent/") else name
    path = root / "trial" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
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
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 64)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 128)
    monkeypatch.setattr(trial_artifacts, "_MAX_BUFFER_CHARS", 256)
    download = open_artifact_download(resolved, name)
    assert download is not None
    rendered = "".join(download.chunks)
    assert secret not in rendered
    assert "opaque credential" not in rendered
    assert json.loads(rendered) == scrub_structure(document, scrub)


@pytest.mark.parametrize(
    "malformed",
    [
        '{"api_key": ,"SECRET"}',
        '{"api_key" "SECRET"}',
        '{"api_key": "x" "SECRET": 1}',
        '["a": "SECRET"]',
        '{"a": 1}} {"SECRET": 1}',
        '{"api_key": "x",}',
    ],
)
def test_streamed_scrub_refuses_json_out_of_grammar(malformed, monkeypatch):
    """A value is never read as a key: malformed JSON ends the stream before it."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 1)
    tokens = trial_artifacts._JsonTokens([malformed])
    emitted = []
    with pytest.raises(ValueError):
        for piece in trial_artifacts._scrubbed_json_tokens(tokens, scrub):
            emitted.append(piece)
    assert "SECRET" not in "".join(emitted)


def test_direct_trajectory_download_streams_past_parse_limits(tmp_path, monkeypatch):
    """A step trace past the old parse budget streams concurrently, still scrubbed."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    document = {
        "steps": [{"message": "m" * 4096, "api_key": "opaque credential"}] * 8,
        "nested": {"api_key": {"value": ["inner secret"]}},
    }
    path = tmp_path / "trial" / "steps/first/agent/trajectory.json"
    path.write_text(json.dumps(document))
    monkeypatch.setattr(trial_artifacts, "MAX_AUTHORITATIVE_BYTES", 1024)
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 97)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 128)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    downloads = [
        open_artifact_download(resolved, "steps/first/agent/trajectory.json")
        for _ in range(3)
    ]
    assert all(download is not None for download in downloads)
    for download in downloads:
        rendered = "".join(download.chunks)
        assert "opaque credential" not in rendered
        assert "inner secret" not in rendered
        assert json.loads(rendered) == scrub_structure(document, scrub)


def test_trajectory_download_slot_lasts_until_close(tmp_path, monkeypatch):
    """Unstarted and suspended responses hold admission until explicit close."""
    import threading

    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(
        trial_artifacts, "_TRAJECTORY_DOWNLOAD_SLOTS", slots, raising=False
    )
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    name = "agent/trajectory.json"
    download = open_artifact_download(resolved, name)
    assert download is not None
    try:
        assert not slots.acquire(blocking=False), "parsed response released admission"
        assert open_artifact_download(resolved, name) is None
        next(download.chunks)
        assert open_artifact_download(resolved, name) is None
    finally:
        download.chunks.close()
    replacement = open_artifact_download(resolved, name)
    assert replacement is not None
    replacement.chunks.close()
    replacement.chunks.close()
    assert slots.acquire(blocking=False)
    slots.release()


@pytest.mark.parametrize("block_at", ["http.response.start", "http.response.body"])
@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_trajectory_download_deadline_closes_blocked_response(
    tmp_path, monkeypatch, block_at, asgi_version, metered_download
):
    """The HTTP deadline cancels stalled sends and releases either body state."""
    import asyncio
    import threading

    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(
        trial_artifacts, "_TRAJECTORY_DOWNLOAD_SLOTS", slots, raising=False
    )
    monkeypatch.setattr(trials, "_TRAJECTORY_DOWNLOAD_SECONDS", 0.01, raising=False)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    closed = AsyncMock()
    monkeypatch.setattr(ResolvedTrialArtifacts, "aclose", closed)
    download = open_artifact_download(resolved, "agent/trajectory.json")
    assert download is not None
    transfer, record = metered_download
    response = trials._AttachmentResponse(download, resolved, transfer)

    async def receive():
        """Keep the client connected until the response's own deadline fires."""
        await asyncio.Event().wait()

    async def send(message):
        """Simulate backpressure at the selected ASGI send boundary."""
        if message["type"] == block_at:
            await asyncio.Event().wait()

    try:
        await asyncio.wait_for(
            response(
                {"type": "http", "asgi": {"spec_version": asgi_version}}, receive, send
            ),
            timeout=0.5,
        )
        closed.assert_awaited_once()
        record.assert_not_awaited()
        assert slots.acquire(blocking=False)
        slots.release()
    finally:
        download.chunks.close()


async def test_direct_trajectory_download_is_never_cut_by_the_deadline(
    tmp_path, monkeypatch, metered_download
):
    """A slow client still receives a direct step trace whole: only the combined
    download, which holds a process slot, has a response deadline."""
    import asyncio

    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    document = {"steps": [{"message": "m" * 2000}] * 20}
    path = tmp_path / "trial" / "steps/first/agent/trajectory.json"
    path.write_text(json.dumps(document))
    monkeypatch.setattr(trials, "_TRAJECTORY_DOWNLOAD_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 1000)
    monkeypatch.setattr(ResolvedTrialArtifacts, "aclose", AsyncMock())
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, "steps/first/agent/trajectory.json")
    assert download is not None
    transfer, record = metered_download
    response = trials._AttachmentResponse(download, resolved, transfer)
    body: list[bytes] = []

    async def receive():
        """Stay connected."""
        await asyncio.Event().wait()

    async def send(message):
        """A slow client: each body chunk takes longer than the deadline."""
        if message["type"] == "http.response.body":
            await asyncio.sleep(0.02)
            body.append(message.get("body", b""))

    await asyncio.wait_for(
        response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send),
        timeout=5,
    )
    data = b"".join(body)
    assert json.loads(data) == document
    record.assert_awaited_once_with(transfer, len(data), None)


@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_direct_download_closes_its_file_when_the_client_leaves(
    tmp_path, monkeypatch, asgi_version, metered_download
):
    """A client gone mid-body closes the open trace file at once, not at GC."""
    import asyncio
    from contextlib import suppress

    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    path = tmp_path / "trial" / "steps/first/agent/trajectory.json"
    path.write_text(json.dumps({"steps": [{"message": "m" * 2000}] * 20}))
    closed: list[bool] = []
    original = trial_artifacts._LocalFile.close

    def close(self):
        """Record the close, then close."""
        closed.append(True)
        original(self)

    monkeypatch.setattr(trial_artifacts._LocalFile, "close", close)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 1000)
    monkeypatch.setattr(ResolvedTrialArtifacts, "aclose", AsyncMock())
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, "steps/first/agent/trajectory.json")
    assert download is not None
    transfer, _ = metered_download
    response = trials._AttachmentResponse(download, resolved, transfer)
    gone = asyncio.Event()

    async def receive():
        """Report the disconnect once the first body chunk went out."""
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        """The client leaves after one body chunk."""
        if message["type"] == "http.response.body":
            if gone.is_set():
                raise OSError("client gone")
            gone.set()
            await asyncio.sleep(0.05)

    with suppress(Exception):
        await asyncio.wait_for(
            response(
                {"type": "http", "asgi": {"spec_version": asgi_version}}, receive, send
            ),
            timeout=5,
        )
    assert closed, "the trace file stayed open after the client left"
    assert download.chunks is not None


async def test_trajectory_close_waits_for_inflight_scrubbing(monkeypatch):
    """Cancellation cannot release admission while a worker still owns the document."""
    import asyncio
    import threading

    from ge_api.services import trial_artifacts

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(trial_artifacts, "_TRAJECTORY_DOWNLOAD_SLOTS", slots)
    entered, release, closing = threading.Event(), threading.Event(), threading.Event()

    def delayed_chunks(document, scrubber):
        """Hold a parsed document while simulating in-flight scalar scrubbing."""
        entered.set()
        assert release.wait(timeout=2)
        yield str(document)

    monkeypatch.setattr(trial_artifacts, "_scrubbed_json_chunks", delayed_chunks)
    slots.acquire()
    chunks = trial_artifacts._TrajectoryDownloadChunks({"message": "held"}, scrub)

    def close_chunks():
        """Signal that response cleanup has started in another worker."""
        closing.set()
        chunks.close()

    reading = asyncio.create_task(asyncio.to_thread(next, chunks))
    cleanup = None
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        cleanup = asyncio.create_task(asyncio.to_thread(close_chunks))
        assert await asyncio.to_thread(closing.wait, 1)
        await asyncio.sleep(0.01)
        assert not cleanup.done()
        assert not slots.acquire(blocking=False)
    finally:
        release.set()
        await reading
        if cleanup is not None:
            await cleanup
        chunks.close()
    assert slots.acquire(blocking=False)
    slots.release()


def test_fold_in_small_batches_matches_one_whole_feed(tmp_path, monkeypatch):
    """Pending-turn state carries across `feed` calls: batches of two fold the same."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.native_projection_registry import agent_log_name

    fixture = Path(__file__).parents[3] / "packages/ge-core/tests/fixtures"
    lines = (fixture / "goose-1.49-stream.jsonl").read_text()
    agent = tmp_path / "trial" / "agent"
    agent.mkdir(parents=True)
    (agent / agent_log_name("goose")).write_text(lines)
    (agent / "trajectory.json").write_text(
        json.dumps({"session_id": "s", "steps": [{"source": "agent", "message": "x"}]})
    )
    whole = trial_artifacts.project_single_step_transcript(tmp_path / "trial", "goose")
    monkeypatch.setattr(trial_artifacts, "_FOLD_BATCH_LINES", 2)
    batched = trial_artifacts.project_single_step_transcript(
        tmp_path / "trial", "goose"
    )
    assert whole is not None and len(whole.steps) > 2
    assert batched == whole


@pytest.mark.parametrize(
    "body", ['{"steps": [{"message": "ok"}', '{"steps": [}', '{"a": 1}]']
)
def test_truncated_direct_download_ends_with_an_error_and_releases_the_file(
    tmp_path, monkeypatch, body
):
    """A cut or unbalanced trace ends the stream with ValueError and closes the file."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    secret = "sk-" + "aB3xY9" * 8
    path = tmp_path / "trial" / "steps/first/agent/trajectory.json"
    path.write_text(body.replace("ok", secret))
    closed = []
    original = trial_artifacts._LocalFile.close

    def close(self):
        """Record the close, then close."""
        closed.append(True)
        original(self)

    monkeypatch.setattr(trial_artifacts._LocalFile, "close", close)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 1)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, "steps/first/agent/trajectory.json")
    assert download is not None
    emitted = []
    with pytest.raises(ValueError):
        for piece in download.chunks:
            emitted.append(piece)
    assert secret not in "".join(emitted)
    assert closed


@pytest.mark.parametrize(
    "name", ["steps/first/agent/trajectory.json", "steps/first/agent/codex.txt"]
)
def test_a_download_closed_before_its_first_chunk_closes_its_file(
    tmp_path, monkeypatch, name
):
    """A client gone before the body starts still releases the open file."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    closed: list[bool] = []
    original = trial_artifacts._LocalFile.close

    def close(self):
        """Record the close, then close."""
        closed.append(True)
        original(self)

    monkeypatch.setattr(trial_artifacts._LocalFile, "close", close)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, name)
    assert download is not None
    download.chunks.close()
    assert closed


def test_cline_probe_blank_lines_split_the_stored_fold_like_live(tmp_path):
    """The stored fold feeds every physical line, as the live tail does, so the
    warning paragraphs are separate steps instead of one joined step."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.native_projection_registry import incremental_projector_for

    fixture = (
        Path(__file__).parents[3]
        / "packages/ge-core/tests/fixtures/cline-cli-stream.jsonl"
    )
    lines = fixture.read_text().splitlines()[:254]
    log = tmp_path / "trial" / "agent" / "cline-cli.txt"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(lines) + "\n")
    entry = trial_artifacts._Entry(
        name="agent/cline-cli.txt",
        kind="agent-transcript",
        root=tmp_path / "trial",
        segments=("agent",),
        filename="cline-cli.txt",
        tree=None,
    )
    opened = trial_artifacts._open_entry(entry)
    assert opened is not None
    with opened:
        folded = trial_artifacts._fold_stream(
            incremental_projector_for("cline-cli"), opened
        )
    assert folded is not None
    _, steps = folded
    assert len(steps) == 10
    assert len(steps[1]["message"].splitlines()) == 4
    assert len(steps[2]["message"].splitlines()) == 4


def test_the_fold_reads_only_what_the_file_held_when_opened(tmp_path):
    """Lines appended after the open are never fed: the fold stops at that size."""
    from ge_api.services import trial_artifacts

    log = tmp_path / "trial" / "agent" / "goose.txt"
    log.parent.mkdir(parents=True)
    log.write_text("first\nsecond\n")
    entry = trial_artifacts._Entry(
        name="agent/goose.txt",
        kind="agent-transcript",
        root=tmp_path / "trial",
        segments=("agent",),
        filename="goose.txt",
        tree=None,
    )
    opened = trial_artifacts._open_entry(entry)
    assert opened is not None
    with log.open("a") as handle:
        handle.write("appended\n" * 1_000)

    class Recorder:
        """A projector that records every line it is fed."""

        def __init__(self):
            """Start with nothing fed."""
            self.lines: list[str] = []

        def feed(self, lines, *, finalize=False):
            """Record the lines; project nothing."""
            self.lines.extend(lines)
            return type("Projection", (), {"steps": []})()

    recorder = Recorder()
    with opened:
        assert trial_artifacts._fold_stream(recorder, opened) is None
    assert "appended" not in recorder.lines


def test_streamed_json_reads_nesting_as_deep_as_json_loads_and_no_deeper():
    """The stream reads nesting up to the depth limit, under what `json.loads` read."""
    from ge_api.services import trial_artifacts

    def scrubbed(depth: int) -> str:
        """The streamed scrub of an array nested *depth* deep."""
        text = "[" * depth + "]" * depth
        tokens = trial_artifacts._JsonTokens([text])
        return "".join(trial_artifacts._scrubbed_json_tokens(tokens, scrub))

    depth = trial_artifacts.MAX_JSON_DEPTH
    assert scrubbed(depth) == "[" * depth + "]" * depth
    with pytest.raises(ValueError):
        scrubbed(depth + 1)
    with pytest.raises(RecursionError):
        json.loads("[" * 100_000 + "]" * 100_000)


def test_a_long_literal_across_chunks_is_not_recopied_per_chunk():
    """Each chunk of a long number is copied once, as a long string's are."""
    from ge_api.services import trial_artifacts

    class Counted(trial_artifacts._JsonTokens):
        """Tokens that count the characters each refill carries over."""

        carried = 0

        def _refill(self, keep_from: int) -> bool:
            """Count what stays buffered, then refill."""
            Counted.carried += len(self._buffer) - keep_from
            return super()._refill(keep_from)

    chunks = ["[", *("1234567890" for _ in range(2_000)), "]"]
    tokens = list(Counted(chunks))
    assert tokens == ["[", "1234567890" * 2_000, "]"]
    assert Counted.carried < 100_000


@pytest.mark.parametrize("space", [" ", " ", " "])
def test_whitespace_json_does_not_allow_is_refused_as_json_loads_did(tmp_path, space):
    """Only space, tab, CR and LF separate tokens; other spaces are malformed."""
    from ge_api.services import trial_artifacts

    body = '{"steps":' + space + '[{"source": "agent"}]}'
    with pytest.raises(ValueError):
        json.loads(body)
    with pytest.raises(ValueError):
        "".join(
            trial_artifacts._scrubbed_json_tokens(
                trial_artifacts._JsonTokens([body]), scrub
            )
        )
    trial = tmp_path / "trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "trajectory.json").write_text(body)
    assert trial_artifacts._single_agent_step_trajectory(trial, None) is None


def test_a_wide_object_of_plain_keys_is_streamed_without_holding_its_keys(monkeypatch):
    """Only collision keys are kept; forced plain-key retention makes this fail."""
    from ge_api.services import trial_artifacts

    frames = []
    frame_type = trial_artifacts._ScrubFrame

    def capture_frame(is_object, containing):
        """Keep the production frame so the test can inspect collision tracking."""
        frame = frame_type(is_object, containing)
        frames.append(frame)
        return frame

    monkeypatch.setattr(trial_artifacts, "_ScrubFrame", capture_frame)
    document = {f"key{index}": index for index in range(10_000)}
    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([json.dumps(document)]), scrub
        )
    )

    assert frames[0].safe_keys == set()
    assert json.loads(streamed) == document


def test_a_streamed_scrub_consumes_a_large_trajectory_in_bounded_memory():
    """A full multi-megabyte pass stays below the scrubber's held-memory bound."""
    import tracemalloc

    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN, indent=2)])
    steps = 5_000
    message = "ordinary agent text " * 32
    read_steps = 0
    input_characters = 0

    def chunks():
        """Yield a large trajectory one small step at a time."""
        nonlocal input_characters, read_steps
        yield '{"steps": ['
        for index in range(steps):
            step = {"step_id": index, "message": message}
            encoded = ("," if index else "") + json.dumps(step)
            read_steps += 1
            input_characters += len(encoded)
            yield encoded
        yield "]}"

    tokens = trial_artifacts._JsonTokens(chunks())
    tracemalloc.start()
    try:
        first_piece = None
        last_piece = None
        for piece in trial_artifacts._scrubbed_json_tokens(tokens, run):
            if first_piece is None:
                first_piece = piece
            last_piece = piece
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert read_steps == steps
    assert input_characters > 3 * 1024 * 1024
    assert first_piece is not None
    assert json.loads(first_piece) == "[redacted:credential]"
    assert last_piece == first_piece
    assert peak < 3 * 1024 * 1024


#: The session file a trial gets from `grok login` (grok 1.0.62), no refresh token.
SAVED_LOGIN = {
    "https://auth.x.ai::b1a00492-073a-47ea-816f-4c329264a828": {
        "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3OTAwMDAwMDB9.c2lnbmF0dXJlc2lnbmF0dXJl",
        "auth_mode": "oidc",
        "create_time": "2026-10-18T23:02:20.040311Z",
        "user_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "email": "someone@example.com",
        "first_name": "Someone",
        "profile_image_asset_id": "users/41fa0659/profile-picture.webp",
        "principal_type": "User",
        "principal_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "team_id": "dd267197-2536-41a4-8d27-4850fa70c302",
        "coding_data_retention_opt_out": True,
        "expires_at": "2026-10-19T05:02:20.040311Z",
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
}


def test_a_streamed_trajectory_masks_a_saved_json_login_whole():
    """A saved JSON login standing as an object in a streamed trajectory is one marker,
    whatever its key order, spacing or depth, as the parsed path makes it."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    wider = {"wrapped": SAVED_LOGIN, "padding": "p" * 10_000}
    run, _ = scrubber_for_materials(
        [json.dumps(SAVED_LOGIN, indent=2), json.dumps(wider)]
    )
    ((scope, entry),) = SAVED_LOGIN.items()
    reordered = {scope: dict(reversed(entry.items()))}
    documents = [
        SAVED_LOGIN,
        {"steps": [{"observation": {"parsed": reordered}}, {"n": 2}]},
        {
            "steps": [
                {"message": "m" * 5000, "seen": [1, [SAVED_LOGIN], {"a": reordered}]}
            ]
        },
    ]
    for document in documents:
        for indent in (None, 2):
            text = json.dumps(document, indent=indent)
            chunks = [text[start : start + 64] for start in range(0, len(text), 64)]
            tokens = trial_artifacts._JsonTokens(chunks)
            streamed = "".join(trial_artifacts._scrubbed_json_tokens(tokens, run))
            parsed = "".join(trial_artifacts._scrubbed_json_chunks(document, run))
            assert json.loads(streamed) == json.loads(parsed)
            assert "someone@example.com" not in streamed
            assert "41fa0659" not in streamed and "[redacted:" in streamed


def test_a_long_atif_stream_still_masks_a_nested_saved_login():
    """Large ATIF structure leaves nested credential matching active."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    document = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "codex"},
        "steps": [
            {
                "step_id": 1,
                "source": "agent",
                "message": "ordinary content " * 200,
                "observation": SAVED_LOGIN,
            }
        ],
    }
    late_schema = {
        key: value for key, value in document.items() if key != "schema_version"
    }
    late_schema["schema_version"] = document["schema_version"]
    tokens = trial_artifacts._JsonTokens([json.dumps(document)])

    for trajectory in (document, late_schema):
        tokens = trial_artifacts._JsonTokens([json.dumps(trajectory)])
        streamed = "".join(
            trial_artifacts._scrubbed_json_tokens(
                tokens, run, preserve_atif_structure=True
            )
        )
        parsed = "".join(trial_artifacts._scrubbed_json_chunks(trajectory, run))

        assert json.loads(streamed) == json.loads(parsed)
        assert "someone@example.com" not in streamed and "41fa0659" not in streamed


def test_a_unicode_escaped_saved_login_stays_matchable_in_atif():
    """Equivalent escaped JSON spelling still matches the registered login."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    login = json.dumps(SAVED_LOGIN).replace("a", r"\u0061")
    text = '{"schema_version":"ATIF-v1.7","steps":[{"observation":' + login + "}] }"
    document = json.loads(text)

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([text]),
            run,
            preserve_atif_structure=True,
        )
    )
    parsed = "".join(trial_artifacts._scrubbed_json_chunks(document, run))

    assert len(login) > max(run.composite_lengths())
    assert json.loads(streamed) == json.loads(parsed)
    assert "someone@example.com" not in streamed and "41fa0659" not in streamed


def test_a_long_duplicate_candidate_inside_atif_fails_closed():
    """An over-bound nested credential candidate cannot lose duplicate detection."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    padding = "x" * (max(run.composite_lengths()) + 1)
    fields = [f"{json.dumps('first_name')}: {json.dumps(padding)}"]
    fields.extend(
        f"{json.dumps(key)}: {json.dumps(value)}"
        for key, value in entry.items()
        if key != "first_name"
    )
    fields.append(f"{json.dumps('first_name')}: {json.dumps(entry['first_name'])}")
    login = "{" + json.dumps(scope) + ": {" + ", ".join(fields) + "}}"
    text = (
        '{"schema_version":"ATIF-v1.7","steps":[{"step_id":1,'
        '"source":"agent","observation":' + login + "}]}"
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([text]),
            run,
            preserve_atif_structure=True,
        )
    )

    assert (
        json.loads(streamed)["steps"][0]["observation"][scope]
        == "[redacted:credential]"
    )
    assert "someone@example.com" not in streamed and "41fa0659" not in streamed


def test_an_over_bound_atif_candidate_crossing_on_nested_open_fails_closed():
    """An opening token over the hold span cannot expose the candidate's tail."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    padding = max(run.composite_lengths()) - 19
    assert padding > 0
    text = (
        '{"schema_version":"ATIF-v1.7","steps":[{"step_id":1,'
        '"source":"agent","observation":{"results":[{"large_payload":{"pad":"'
        + "x"
        * padding
        + '","nested":{},"email":"someone@example.com",'
        '"user_id":"41fa0659"}}]}}]}'
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([text]),
            run,
            preserve_atif_structure=True,
        )
    )

    assert (
        json.loads(streamed)["steps"][0]["observation"]["results"][0]["large_payload"]
        == "[redacted:credential]"
    )
    assert "someone@example.com" not in streamed and "41fa0659" not in streamed


def test_a_streamed_trajectory_nested_past_the_stack_fails_closed(monkeypatch):
    """A deep trajectory streams within the hold span and fails closed beyond it."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    # A signed session token as issued runs past a kilobyte, so 600 levels fit its size.
    login = {scope: {**entry, "key": entry["key"] + "c2lnbmF0dXJl" * 60}}
    run, _ = scrubber_for_materials([json.dumps(login, indent=2)])
    frame_type = trial_artifacts._CompositeFrame
    path_lengths: list[int | None] = []

    def record_frame(path, is_object, seen_keys=None, schema_draft3=False):
        """Record each path size without retaining the path tuple."""
        path_lengths.append(None if path is None else len(path))
        return frame_type(
            path,
            is_object,
            seen_keys=seen_keys,
            schema_draft3=schema_draft3,
        )

    monkeypatch.setattr(trial_artifacts, "_CompositeFrame", record_frame)

    def streamed(text: str, scrubber, *, preserve_atif_structure: bool = False) -> str:
        """*text* through the streamed scrub, in 64-character chunks."""
        chunks = [text[start : start + 64] for start in range(0, len(text), 64)]
        tokens = trial_artifacts._JsonTokens(chunks)
        return "".join(
            trial_artifacts._scrubbed_json_tokens(
                tokens, scrubber, preserve_atif_structure=preserve_atif_structure
            )
        )

    for depth in (600, 3000):
        opened, closed = '{"steps":[{"observation":' + "[" * depth, "]" * depth + "}]}"
        output = streamed(f"{opened}0{closed}", run)
        if depth == 600:
            assert output == streamed(f"{opened}0{closed}", lambda text: text)
        else:
            assert json.loads(output) == "[redacted:credential]"
        masked = streamed(opened + json.dumps(login) + closed, run)
        assert "someone@example.com" not in masked and "[redacted:" in masked
    assert all(path is None for path in path_lengths)

    path_lengths.clear()
    opened, closed = '{"steps":[{"observation":' + "[" * 3000, "]" * 3000 + "}]}"
    streamed(opened + "0" + closed, run, preserve_atif_structure=True)
    assert all(path is None or path <= 8 for path in path_lengths)


def test_a_streamed_trajectory_masks_a_login_spelled_with_repeated_keys():
    """An object that repeats a key reads as its last value, as `json.loads` reads it,
    so a login spelled that way is one marker, and a saved outer login masks whole."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    outer = {"wrapped": [SAVED_LOGIN], "note": "n"}
    wider = {"wrapped": outer, "padding": "p" * 1000}
    run, _ = scrubber_for_materials(
        [json.dumps(SAVED_LOGIN), json.dumps(outer), json.dumps(wider)]
    )
    fields = ", ".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in entry.items())
    # The repeated member and trajectory stay within the registered outer
    # credential span.
    repeated = f'{{"key": 0, "key": 1, {fields}}}'
    text = f'{{"steps": [{{{json.dumps(scope)}: {repeated}}}]}}'
    tokens = trial_artifacts._JsonTokens([text])
    streamed = "".join(trial_artifacts._scrubbed_json_tokens(tokens, run))
    parsed = "".join(trial_artifacts._scrubbed_json_chunks(json.loads(text), run))
    assert (
        json.loads(streamed)
        == json.loads(parsed)
        == {"steps": ["[redacted:credential]"]}
    )
    assert "41fa0659" not in streamed and "[redacted:" in streamed
    # The outer login masks whole: its marker stands where the array's only item was.
    tokens = trial_artifacts._JsonTokens([json.dumps([outer])])
    streamed = json.loads("".join(trial_artifacts._scrubbed_json_tokens(tokens, run)))
    assert len(streamed) == 1 and isinstance(streamed[0], str)


def test_a_repeated_key_in_an_atif_step_masks_the_step_only():
    """A duplicate in one ATIF step leaves the rest of the document readable."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    ((scope, entry),) = SAVED_LOGIN.items()
    credential_entry = json.dumps(entry, separators=(",", ":"))
    document = (
        '{"schema_version":"ATIF-v1.7","agent":{"name":"codex"},'
        '"steps":[{"step_id":1,"source":"agent","opaque":0,"opaque":'
        + credential_entry
        + "}]}"
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            run,
            preserve_atif_structure=True,
        )
    )

    assert json.loads(streamed) == {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "codex"},
        "steps": ["[redacted:credential]"],
    }
    assert "someone@example.com" not in streamed


def test_duplicate_keys_stay_protected_after_an_atif_container_overflows():
    """A duplicate after structural overflow cannot expose its saved composite."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    ((scope, entry),) = SAVED_LOGIN.items()
    number = "9" * (max(run.composite_lengths()) + 1)
    credential_entry = json.dumps(entry, separators=(",", ":"))
    document = (
        '{"schema_version":"ATIF-v1.7","extra":{"scope":'
        + number
        + ',"scope":'
        + credential_entry
        + "}}"
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            run,
            preserve_atif_structure=True,
        )
    )

    result = json.loads(streamed)
    assert result["schema_version"] == "ATIF-v1.7"
    assert result["extra"]["scope"] == "[redacted:credential]"
    assert "someone@example.com" not in streamed


def test_duplicate_scalar_after_atif_overflow_keeps_download_valid():
    """A duplicate scalar after structural overflow leaves later fields readable."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    padding = "x" * (max(run.composite_lengths()) + 1)
    document = (
        '{"schema_version":"ATIF-v1.7","extra":{"padding":'
        + json.dumps(padding)
        + ',"label":0,"label":1},"final_metrics":{"done":true}}'
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            run,
            preserve_atif_structure=True,
        )
    )

    assert json.loads(streamed) == {
        "schema_version": "ATIF-v1.7",
        "extra": {"padding": padding, "label": "[redacted:credential]"},
        "final_metrics": {"done": True},
    }


def test_duplicate_object_is_masked_before_a_later_sibling_flushes():
    """A buffered later step cannot flush an earlier duplicate object raw."""
    from ge_api.services import trial_artifacts

    class StubScrubber:
        """Hold forty canonical characters without matching a composite value."""

        def composite_lengths(self):
            """The match span used to reproduce structural overflow."""
            return [40]

        def scrub_composite(self, value):
            """No input fixture is itself a registered credential."""
            return None

        def __call__(self, value):
            """Leave scalar values unchanged for this event-level fixture."""
            return value

    document = (
        '{"schema_version":"ATIF-v1.7","steps":['
        '{"label":1,"label":2},{"message":"xxxxxxxxxx"}]}'
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            StubScrubber(),
            preserve_atif_structure=True,
        )
    )

    assert json.loads(streamed) == {
        "schema_version": "ATIF-v1.7",
        "steps": ["[redacted:credential]", {"message": "xxxxxxxxxx"}],
    }


def test_duplicate_object_is_masked_before_a_later_sibling_fails_closed():
    """A later over-bound step cannot flush an earlier duplicate object raw."""
    from ge_api.services import trial_artifacts

    class StubScrubber:
        """Hold forty canonical characters without matching a composite value."""

        def composite_lengths(self):
            """The match span used to reproduce structural overflow."""
            return [40]

        def scrub_composite(self, value):
            """No input fixture is itself a registered credential."""
            return None

        def __call__(self, value):
            """Leave scalar values unchanged for this event-level fixture."""
            return value

    document = (
        '{"schema_version":"ATIF-v1.7","steps":['
        '{"label":1,"label":2},{"later":{"padding":"' + "x" * 80 + '"}}]}'
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            StubScrubber(),
            preserve_atif_structure=True,
        )
    )

    assert json.loads(streamed) == {
        "schema_version": "ATIF-v1.7",
        "steps": [
            "[redacted:credential]",
            {"later": "[redacted:credential]"},
        ],
    }


def test_duplicate_siblings_do_not_reorder_all_prior_masks(monkeypatch):
    """Many duplicate siblings install masks without repeatedly sorting ranges."""
    from ge_api.services import trial_artifacts

    class StubScrubber:
        """Hold the full sibling list without matching any composite value."""

        def composite_lengths(self):
            """The registered span keeps every sibling buffered until the end."""
            return [5000]

        def scrub_composite(self, value):
            """No input fixture is itself a registered credential."""
            return None

        def __call__(self, value):
            """Leave scalar values unchanged for this event-level fixture."""
            return value

    sizes = []
    original_sorted = sorted

    def count_sorted(values, *args, **kwargs):
        """Count how many range entries a sorting pass revisits."""
        values = list(values)
        sizes.append(len(values))
        return original_sorted(values, *args, **kwargs)

    monkeypatch.setattr(trial_artifacts, "sorted", count_sorted, raising=False)
    document = "[" + ",".join('{"label":1,"label":2}' for _ in range(40)) + "]"
    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]), StubScrubber()
        )
    )

    assert json.loads(streamed) == ["[redacted:credential]"] * 40
    assert sum(sizes) <= 40


def test_atif_duplicate_key_tracking_stops_when_keys_cannot_match_a_credential(
    monkeypatch,
):
    """A wide object drops its key index but still masks a nested saved login."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])

    frames = []
    frame_type = trial_artifacts._CompositeFrame

    def capture_frame(path, is_object, seen_keys=None, schema_draft3=False):
        """Retain the structural frame to inspect its bounded key index."""
        frame = frame_type(
            path,
            is_object,
            seen_keys=seen_keys,
            schema_draft3=schema_draft3,
        )
        frames.append(frame)
        return frame

    monkeypatch.setattr(trial_artifacts, "_CompositeFrame", capture_frame)
    extra = {f"key-{index}": index for index in range(100)}
    members = [f"{json.dumps(key)}:{json.dumps(value)}" for key, value in extra.items()]
    members.extend(
        [
            '"late":0',
            '"late":1',
            f'"saved":{json.dumps(SAVED_LOGIN, separators=(",", ":"))}',
        ]
    )
    document = '{"schema_version":"ATIF-v1.7","extra":{' + ",".join(members) + "}}"

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            run,
            preserve_atif_structure=True,
        )
    )

    extra_frame = next(frame for frame in frames if frame.path == ("extra",))
    assert extra_frame.seen_keys is None
    expected_extra = {**extra, "late": 1, "saved": "[redacted:credential]"}
    assert json.loads(streamed) == {
        "schema_version": "ATIF-v1.7",
        "extra": expected_extra,
    }


def test_atif_duplicate_key_tracking_counts_canonical_key_spelling(monkeypatch):
    """Escaped key spelling counts toward the bounded duplicate index."""
    from ge_api.services import trial_artifacts

    class StubScrubber:
        """Keep the matcher span small enough to expose escaped key lengths."""

        def composite_lengths(self):
            """Use a nine-character registered composite span."""
            return [9]

        def scrub_composite(self, value):
            """This fixture has no registered composite value."""
            return None

        def __call__(self, value):
            """Leave ordinary scalar values unchanged."""
            return value

    frames = []
    frame_type = trial_artifacts._CompositeFrame

    def capture_frame(path, is_object, seen_keys=None, schema_draft3=False):
        """Retain structural frames to inspect their bounded key indexes."""
        frame = frame_type(
            path, is_object, seen_keys=seen_keys, schema_draft3=schema_draft3
        )
        frames.append(frame)
        return frame

    monkeypatch.setattr(trial_artifacts, "_CompositeFrame", capture_frame)
    document = '{"extra":{"pad":"' + "x" * 20 + '","a\\n":0,"a\\n":1}}'
    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]),
            StubScrubber(),
            preserve_atif_structure=True,
        )
    )

    assert json.loads(streamed)["extra"]["a\n"] == 1
    assert any(frame.path == ("extra",) and frame.seen_keys is None for frame in frames)


def test_a_streamed_atif_skips_lengths_without_open_candidates(monkeypatch):
    """A value after structural overflow streams without a second scan."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.scrubber import Scrubber

    credential = json.dumps({"scope": {"refresh_token": "saved", "account": "acct"}})
    scrubber = Scrubber([credential])
    before = "x" * (max(scrubber.composite_lengths()) + 1)
    after = "z" * (max(scrubber.composite_lengths()) + 1)
    document = json.dumps(
        {
            "schema_version": "ATIF-v1.7",
            "before": before,
            "after": after,
            "steps": [{"step_id": 1, "source": "agent", "message": "done"}],
        },
        separators=(",", ":"),
    )
    original = trial_artifacts.canonical_json_length
    scanned_after: list[int] = []

    def count_after(value):
        """Record any redundant scan of the later value."""
        if value == after:
            scanned_after.append(len(value))
        return original(value)

    monkeypatch.setattr(trial_artifacts, "canonical_json_length", count_after)
    output = json.loads(
        "".join(
            trial_artifacts._scrubbed_json_tokens(
                trial_artifacts._JsonTokens([document]),
                scrubber,
                preserve_atif_structure=True,
            )
        )
    )

    assert output["before"] == before
    assert output["after"] == after
    assert output["steps"][0]["message"] == "done"
    assert scanned_after == []


def test_streamed_composite_matches_nan_overwritten_by_a_duplicate_key():
    """A discarded non-finite value must not change the last-key-wins composite."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    credential = {scope: {**entry, "expires": None}}
    run, _ = scrubber_for_materials([json.dumps(credential)])
    fields = ", ".join(
        f"{json.dumps(key)}: {json.dumps(value)}"
        for key, value in credential[scope].items()
        if key != "expires"
    )
    document = (
        "{" + json.dumps(scope) + ': {"expires": NaN, "expires": null, ' + fields + "}}"
    )

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]), run
        )
    )
    parsed = "".join(trial_artifacts._scrubbed_json_chunks(json.loads(document), run))

    assert json.loads(streamed) == json.loads(parsed)
    assert "someone@example.com" not in streamed and "[redacted:" in streamed


def test_streamed_composite_outgrowing_hold_span_masks_the_whole_object():
    """An over-bound candidate fails closed instead of exposing saved-login fields."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    credential = {scope: entry}
    run, _ = scrubber_for_materials([json.dumps(credential)])
    padding = "x" * (max(run.composite_lengths()) + 1)
    document = json.dumps({scope: {**entry, "padding": padding}})

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([document]), run
        )
    )
    parsed = "".join(trial_artifacts._scrubbed_json_chunks(json.loads(document), run))

    assert "someone@example.com" in parsed
    assert json.loads(streamed) == "[redacted:credential]"


def test_a_long_numeric_value_cannot_escape_the_composite_hold_span():
    """A long number in a changed login still makes its candidate fail closed."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN)])
    changed = {scope: {**entry, "first_name": int("9" * 2_000)}}

    streamed = "".join(
        trial_artifacts._scrubbed_json_tokens(
            trial_artifacts._JsonTokens([json.dumps(changed)]), run
        )
    )

    assert json.loads(streamed) == "[redacted:credential]"
    assert "someone@example.com" not in streamed and "41fa0659" not in streamed


def test_a_streamed_trajectory_checks_only_a_matching_container_length(monkeypatch):
    """A nested login is materialized once; unrelated container lengths are skipped."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    ((scope, entry),) = SAVED_LOGIN.items()
    login = {scope: {**entry, "key": entry["key"] + "c2lnbmF0dXJl" * 500}}
    wider = {"wrapped": login, "padding": "p" * 20_000}
    run, _ = scrubber_for_materials([json.dumps(login, indent=2), json.dumps(wider)])
    materialize = trial_artifacts._held_value
    materialized = 0

    def count_materialized(events):
        """Count candidate containers that the matcher reconstructs."""
        nonlocal materialized
        materialized += 1
        return materialize(events)

    monkeypatch.setattr(trial_artifacts, "_held_value", count_materialized)
    depth = 6000
    text = "[" * depth + json.dumps(login) + "]" * depth
    tokens = trial_artifacts._JsonTokens([text])
    masked = "".join(trial_artifacts._scrubbed_json_tokens(tokens, run))

    assert "someone@example.com" not in masked and "[redacted:" in masked
    assert materialized == 1


def test_a_streamed_trajectory_matches_wide_siblings_once(monkeypatch):
    """A wide sibling list checks each saved JSON candidate exactly once."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.scrubber import Scrubber

    small = {"abc": "xy"}
    small_secret = json.dumps(small) + (" " * 40)
    large = {"large": "abc123XYZ-" * 60_000}
    large_secret = json.dumps(large, separators=(",", ":"))
    wider_secret = json.dumps(
        {"large": large["large"], "padding": "p" * 200_000}, separators=(",", ":")
    )
    run = Scrubber([small_secret, large_secret, wider_secret])

    siblings = 8_000
    small_json = json.dumps(small)
    document = "[" + ",".join([small_json] * siblings + [large_secret]) + "]"
    materialized_events = 0
    held_value = trial_artifacts._held_value

    def count_materialized(held):
        """Count candidate events reconstructed by the composite matcher."""
        nonlocal materialized_events
        materialized_events += len(held)
        return held_value(held)

    monkeypatch.setattr(trial_artifacts, "_held_value", count_materialized)
    tokens = trial_artifacts._JsonTokens([document])
    output = "".join(trial_artifacts._scrubbed_json_tokens(tokens, run))

    parsed = json.loads(output)
    assert parsed == ["[redacted:credential]"] * (siblings + 1)
    small_events = len(
        list(trial_artifacts._json_events(trial_artifacts._JsonTokens([small_json])))
    )
    large_events = len(
        list(trial_artifacts._json_events(trial_artifacts._JsonTokens([large_secret])))
    )
    assert materialized_events == siblings * small_events + large_events


def test_a_streamed_scrub_fails_closed_before_consuming_later_steps():
    """The scrubber masks a credential before reading 20,000 later trajectory steps."""
    from ge_api.services import trial_artifacts
    from ge_api.services.job_logs import scrubber_for_materials

    run, _ = scrubber_for_materials([json.dumps(SAVED_LOGIN, indent=2)])
    read_steps = 0

    def chunks():
        """Yield a small trajectory while recording which steps the parser reads."""
        nonlocal read_steps
        yield '{"steps": ['
        for index in range(20_000):
            step = {"step_id": index, "message": "ordinary agent text " * 12}
            read_steps += 1
            yield ("," if index else "") + json.dumps(step)
        yield "]}"

    streamed = trial_artifacts._scrubbed_json_tokens(
        trial_artifacts._JsonTokens(chunks()), run
    )
    first_chunk = next(streamed)
    assert read_steps < 100
    assert json.loads(first_chunk) == "[redacted:credential]"
    close_stream = getattr(streamed, "close", None)
    assert callable(close_stream)
    close_stream()


def test_streamed_collision_names_are_found_in_linear_work(monkeypatch):
    """Each colliding key takes the next free name; earlier names are not rescanned."""
    from ge_api.services import trial_artifacts

    names: list[int] = []
    original = trial_artifacts.credential_key_name

    def counted(rank):
        """Count each candidate name, then make it."""
        names.append(rank)
        return original(rank)

    monkeypatch.setattr(trial_artifacts, "credential_key_name", counted)
    keys = ["sk-" + "aB3xY9" * 7 + f"{index:06d}" for index in range(2_000)]
    document = {key: index for index, key in enumerate(keys)}
    rendered = json.loads(
        "".join(
            trial_artifacts._scrubbed_json_tokens(
                trial_artifacts._JsonTokens([json.dumps(document)]), scrub
            )
        )
    )
    assert len(rendered) == 2_000
    assert sorted(rendered.values()) == list(range(2_000))
    assert len(names) < 3 * 2_000


def test_streamed_scrub_masks_colliding_credential_keys_like_the_parsed_path():
    """Two credential-shaped keys in one object stay distinct and masked either way."""
    from ge_api.services import trial_artifacts

    first, second = "sk-" + "aB3xY9" * 8, "sk-" + "Qw7Er2" * 8
    document = {"outer": {first: "a", second: "b", "plain": 1}}
    streamed = json.loads(
        "".join(
            trial_artifacts._scrubbed_json_tokens(
                trial_artifacts._JsonTokens([json.dumps(document)]), scrub
            )
        )
    )
    parsed = json.loads("".join(trial_artifacts._scrubbed_json_chunks(document, scrub)))
    for rendered in (streamed, parsed):
        keys = rendered["outer"]
        assert first not in json.dumps(rendered) and second not in json.dumps(rendered)
        assert sorted(keys.values(), key=str) == [1, "a", "b"]
        assert len(keys) == 3


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (
            {
                "session_id": "s-1",
                "steps": [{"step_id": 1, "source": "agent", "message": "m" * 5000}],
                "final_metrics": {"total_steps": 1},
            },
            {"session_id": "s-1", "final_metrics": {"total_steps": 1}},
        ),
        ({"steps": [{"source": "agent"}, {"source": "agent"}]}, None),
        ({"steps": [{"source": "user"}]}, None),
        ({"steps": [{"extra": {"source": "agent"}, "source": "user"}]}, None),
        ({"steps": {"source": "agent"}}, None),
        ({"session_id": "s-2"}, None),
    ],
)
def test_sealed_metadata_streams_the_single_agent_step_shape(
    tmp_path, monkeypatch, document, expected
):
    """The fold's shape check keeps two fields and never reads the trajectory whole."""
    from ge_api.services import trial_artifacts

    trial = tmp_path / "trial"
    path = trial / "agent" / "trajectory.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document))

    def whole_read(self):
        """Fail any whole-file read on this path."""
        raise AssertionError("the sealed trajectory was read whole")

    monkeypatch.setattr(trial_artifacts._LocalFile, "read_exact", whole_read)
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 97)
    assert trial_artifacts._single_agent_step_trajectory(trial, None) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"steps": [{"source": "agent"}]} trailing', None),
        ('{"steps": [{"source": "agent"}]}{"steps": []}', None),
        ('{"steps": [{"source": "agent", "source": "user"}]}', None),
        (
            '{"steps": [{"source": "user", "source": "agent"}]}',
            {"session_id": None, "final_metrics": None},
        ),
        ('{"steps": [{"source": "agent", "n": tru}]}', None),
    ],
)
def test_sealed_metadata_reads_the_whole_document_as_json_does(
    tmp_path, body, expected
):
    """Trailing data and bad literals refuse the fold; a repeated key's last wins."""
    from ge_api.services import trial_artifacts

    trial = tmp_path / "trial"
    path = trial / "agent" / "trajectory.json"
    path.parent.mkdir(parents=True)
    path.write_text(body)
    assert trial_artifacts._single_agent_step_trajectory(trial, None) == expected


def test_invalid_utf8_refuses_the_download_and_the_fold(tmp_path):
    """Undecodable bytes end the JSON stream instead of becoming U+FFFD evidence."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    body = b'{"steps": [{"source": "agent", "message": "ok \xff\xfe"}]}'
    for relative in ("steps/first/agent/trajectory.json", "agent/trajectory.json"):
        path = tmp_path / "trial" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, "steps/first/agent/trajectory.json")
    assert download is not None
    with pytest.raises(ValueError):
        "".join(download.chunks)
    trial = tmp_path / "trial"
    assert trial_artifacts._single_agent_step_trajectory(trial, None) is None


def test_a_trace_rewritten_while_streaming_ends_the_download(tmp_path, monkeypatch):
    """A local file that changes mid-read is refused, not served as mixed bytes."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    path = tmp_path / "trial" / "steps/first/agent/trajectory.json"
    path.write_text(json.dumps({"steps": [{"message": "m" * 400}] * 4}))
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 64)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 1)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, "steps/first/agent/trajectory.json")
    assert download is not None
    next(download.chunks)
    with path.open("a") as handle:
        handle.write(" ")
    with pytest.raises(OSError):
        for _ in download.chunks:
            pass


def test_a_growing_text_log_still_downloads_what_it_held_when_opened(
    tmp_path, monkeypatch
):
    """Only a JSON document is refused for changing; an appended log serves its head."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    path = tmp_path / "trial" / "steps/first/agent/codex.txt"
    path.write_text("line\n" * 100)
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", 64)
    monkeypatch.setattr(trial_artifacts, "_FLUSH_CHARS", 32)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    download = open_artifact_download(resolved, "steps/first/agent/codex.txt")
    assert download is not None
    first = next(download.chunks)
    with path.open("a") as handle:
        handle.write("appended\n")
    assert first + "".join(download.chunks) == "line\n" * 100


def test_metrics_reader_returns_explicit_source_metadata(tmp_path):
    """Metrics receives original per-source finals without mutating the viewer API."""
    from ge_api.services import trial_artifacts

    _trial(tmp_path)
    path = tmp_path / "trial/steps/first/agent/trajectory.json"
    document = json.loads(path.read_text())
    document["final_metrics"]["total_cost_usd"] = 0.25
    path.write_text(json.dumps(document))
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    source = trial_artifacts.read_trajectory_metrics_source(
        resolved, step_names=["first", "second", "missing"]
    )
    assert source is not None
    assert source.source_final_metrics == (
        {"total_prompt_tokens": 10, "total_cost_usd": 0.25},
        {"total_prompt_tokens": 10},
        None,
    )
    assert source.document == read_sealed_trajectory(
        resolved, step_names=["first", "second", "missing"]
    )


@pytest.mark.parametrize(
    "scope,count",
    [
        ("agent/trajectory.json", 2),
        ("steps/first/agent/trajectory.json", 1),
        ("steps/second/agent/trajectory.json", 1),
    ],
)
def test_prepared_step_scopes_reuse_general_reader(tmp_path, scope, count):
    """Prepared playback preserves the existing root and per-step artifact contracts."""
    from ge_api.services.trial_display import extract_playback
    from ge_cli_core.scrubber import Scrubber

    _trial(tmp_path)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    metadata, chunks, total = extract_playback(resolved, scope, Scrubber())
    assert metadata["step_count"] == count
    assert len(chunks) == count
    assert total > 0
    assert all(json.loads(chunk["content"])["source"] == "agent" for chunk in chunks)


def test_combined_download_masks_a_registered_json_credential_whole():
    """TM-03: a saved JSON credential held as an object in a parsed trace is masked
    whole, as `scrub_structure` masks it, so its non-secret leaves go with it."""
    from ge_api.services import trial_artifacts
    from ge_cli_core.scrubber import Scrubber

    credential = {"access_token": "Qx7vR2mT9pLw4ZbN8cYh3KdF", "account_id": "acct-77"}
    document = {"steps": [{"observation": credential}]}
    scrubber = Scrubber([json.dumps(credential)])

    parsed = json.loads(
        "".join(trial_artifacts._scrubbed_json_chunks(document, scrubber))
    )

    assert parsed == scrub_structure(document, scrubber)
    assert "acct-77" not in json.dumps(parsed)


def test_a_blank_heavy_transcript_is_bounded_before_it_is_retained(tmp_path):
    """A source alternating prose and blanks cannot expand into unbounded steps."""
    import pytest

    from ge_api.services.trial_artifacts import project_single_step_transcript
    from ge_core.storage_stream import TooLarge

    log = tmp_path / "trial" / "agent" / "cline.txt"
    log.parent.mkdir(parents=True)
    (log.parent / "trajectory.json").write_text(
        '{"schema_version":"ATIF-v1.7","agent":{"name":"cline-cli"},"steps":[{"step_id":1,"source":"agent","message":"x"}]}'
    )
    log.write_text("x\n\n" * 300)
    assert (
        project_single_step_transcript(tmp_path / "trial", "cline-cli", max_bytes=1024)
        is None
    )
    with pytest.raises(TooLarge, match="display_limit"):
        project_single_step_transcript(
            tmp_path / "trial",
            "cline-cli",
            max_bytes=1024,
            raise_on_limit=True,
        )
    assert (
        project_single_step_transcript(
            tmp_path / "trial", "cline-cli", max_bytes=100_000
        )
        is not None
    )
    # Several 256-line feeds, each under 30 KB but together over it: cumulative.
    log.write_text("x\n\n" * 600)
    assert (
        project_single_step_transcript(
            tmp_path / "trial", "cline-cli", max_bytes=30_000
        )
        is None
    )
