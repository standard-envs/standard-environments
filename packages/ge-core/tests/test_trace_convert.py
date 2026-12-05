"""Unit tests for sandboxed per-lane trace conversion and D4 masking."""

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID

import pytest

from ge_core import plugin_atif, plugin_exec
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.plugin_atif import AtifLimitExceeded
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.trace_convert import (
    TRACE_CONVERT_ORDER_ENV,
    ConvertedLane,
    TraceConvertOrder,
    TraceConvertResult,
    checkpoint_name,
    convert_sandbox_dir,
    result_name,
    run_conversion,
)

GROUP_ID = UUID(int=101)
RAW_SECRET = "ghp_1234567890abcdef1234567890abcdef1234"


class _MemoryCas:
    """Minimal in-memory `ObjectStorage` double for trace conversion unit tests."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        """Seed CAS map with pre-stored blobs."""
        self.objects: dict[str, bytes] = dict(objects or {})
        self.put_file_digests: list[str] = []

    def put_raw(self, data: bytes) -> str:
        """Store *data* synchronously and return its sha256 digest."""
        digest = digest_bytes(data)
        self.objects[digest] = data
        return digest

    def open_reader(
        self, digest: str, *, expected_size: int | None = None
    ) -> io.BytesIO:
        """Open a byte stream for *digest* or raise `FileNotFoundError`."""
        del expected_size
        if digest not in self.objects:
            raise FileNotFoundError(digest)
        return io.BytesIO(self.objects[digest])

    async def stat(self, digest: str) -> int:
        """Return byte length of *digest* or raise `FileNotFoundError`."""
        if digest not in self.objects:
            raise FileNotFoundError(digest)
        return len(self.objects[digest])

    async def put_bytes(self, data: bytes, *, content_type: str = "") -> StoredObject:
        """Store *data* and return a `StoredObject`."""
        del content_type
        digest = self.put_raw(data)
        return StoredObject(digest=digest, size_bytes=len(data))

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        """Stream *source* into CAS and verify *expected_digest* matches."""
        del content_type
        data = source.read_bytes()
        digest = self.put_raw(data)
        assert digest == expected_digest
        self.put_file_digests.append(digest)
        return StoredObject(digest=digest, size_bytes=len(data))


class _MemoryNamedStore:
    """Minimal in-memory `NamedObjectStore` double for conversion result handoff."""

    def __init__(self) -> None:
        """Initialize named-object map."""
        self.files: dict[str, bytes] = {}
        self.writes: list[bytes] = []

    async def write(self, name: str, data: bytes) -> None:
        """Write *data* under *name*, rejecting overwrites like GCS objectCreator."""
        if name in self.files:
            raise PermissionError(f"create-only store refused overwrite of {name}")
        self.files[name] = data
        self.writes.append(data)

    async def read(self, name: str) -> bytes:
        """Read *name* or raise `FileNotFoundError`."""
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    async def delete(self, name: str) -> None:
        """Delete *name* if present."""
        self.files.pop(name, None)


def _upload_manifest(cas: _MemoryCas, files: dict[str, bytes]) -> str:
    """Store *files* and their layer manifest in *cas*, returning manifest digest."""
    entries = [
        LayerEntry(path=path, digest=cas.put_raw(data), size=len(data))
        for path, data in sorted(files.items())
    ]
    return cas.put_raw(encode_layer_manifest(entries))


def _fake_harbor_trajectory(
    step_text: str, ts: str = "2026-12-04T12:00:00Z"
) -> dict[str, Any]:
    """Build a minimal valid ATIF trajectory dictionary."""
    return {
        "schema_version": "ATIF-v1.5",
        "session_id": "sess-1",
        "steps": [
            {"step_id": 1, "source": "user", "message": step_text, "timestamp": ts},
            {
                "step_id": 2,
                "source": "agent",
                "message": "done",
                "timestamp": "2026-12-04T12:05:00Z",
            },
        ],
    }


def _run_sandbox_inline(
    argv: list[str],
    *,
    home: Path,
    env: dict[str, str],
    launcher: Any,
    egress: bool = True,
) -> list[str]:
    """Capture sandboxed invocation arguments without executing Cloud Run launcher."""
    del home, env, launcher, egress
    return argv


async def test_claude_code_converts_lead_and_subagent_separately_and_masks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude lead and subagent convert in separate calls, keeping masked copies."""
    lead_path = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.jsonl"
    lane_path = (
        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/subagents/"
        "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb.jsonl"
    )
    lead_bytes = (
        json.dumps({"type": "user", "message": f"lead token={RAW_SECRET}"}) + "\n"
    ).encode()
    lane_bytes = (
        json.dumps({"type": "user", "message": f"sub token={RAW_SECRET}"}) + "\n"
    ).encode()
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(
        cas, {lead_path: lead_bytes, lane_path: lane_bytes}
    )
    named = _MemoryNamedStore()
    seen_calls: list[tuple[str, str, list[str]]] = []

    def fake_harbor_conversion(
        path: Path,
        identity: tuple[int, int],
        *,
        run: Any,
        model: str,
        scratch: Path,
        **kwargs: Any,
    ) -> Any:
        """Record isolated per-lane call and emit an ATIF containing the raw secret."""
        del identity, model, kwargs
        siblings = sorted(p.name for p in path.parent.iterdir())
        seen_calls.append((run.harbor_agent or "", path.name, siblings))
        out_dir = scratch / f"out-{path.stem}"
        out_dir.mkdir(parents=True, exist_ok=True)
        traj = out_dir / "trajectory.json"
        traj.write_text(json.dumps(_fake_harbor_trajectory(f"seen {RAW_SECRET}")))
        return plugin_exec.Converted(traj)

    egress_flags: list[bool] = []
    timeouts: list[float | None] = []

    async def run_local_sandbox(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox-convert locally in-process while verifying `egress=False`."""
        del home, env, launcher
        egress_flags.append(egress)
        timeouts.append(timeout)
        idx = argv.index("--sandbox-convert")
        convert_sandbox_dir(Path(argv[idx + 1]))
        return 0

    monkeypatch.setattr(
        "ge_core.trace_convert.harbor_conversion", fake_harbor_conversion
    )
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local_sandbox)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="claude-code",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path,
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    assert egress_flags == [False]
    assert timeouts == [float(plugin_exec.STAGE_RESERVE_SEC)]
    assert result_name(GROUP_ID).startswith("plugin-runs/")
    # Create-only per-lane checkpoints plus one final result.json (no overwrites).
    assert len(named.writes) == 3
    assert checkpoint_name(GROUP_ID, 0) in named.files
    assert checkpoint_name(GROUP_ID, 1) in named.files
    assert len(json.loads(named.files[checkpoint_name(GROUP_ID, 0)])) == 2
    assert len(result.lanes) == 2
    assert len(seen_calls) == 2
    assert all(agent == "claude-code" for agent, _, _ in seen_calls)
    # Each lane was isolated in its own directory so Harbor could not fold subagents.
    assert all(len(siblings) == 1 for _, _, siblings in seen_calls)

    lead, child = result.lanes
    assert lead.parent_lane_id is None
    assert lead.depth == 0
    assert child.parent_lane_id == lead.lane_id
    assert child.depth == 1
    assert lead.event_count == 2
    assert child.event_count == 2
    assert lead.started_at is not None and lead.ended_at is not None
    assert lead.ended_at > lead.started_at
    assert lead.atif_digest is not None
    assert child.atif_digest is not None
    # D4: neither masked native nor masked ATIF may retain raw secret bytes.
    for lane in result.lanes:
        assert RAW_SECRET.encode() not in cas.objects[lane.native_digest]
        assert lane.atif_digest is not None
        assert RAW_SECRET.encode() not in cas.objects[lane.atif_digest]
    stored_result = TraceConvertResult.model_validate_json(
        named.files[result_name(GROUP_ID)]
    )
    assert stored_result.ok is True


async def test_codex_builds_three_level_tree_from_parent_thread_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex multi-rollout builds depth 0 -> 1 -> 2 from `parent_thread_id`."""
    p_lead = "sessions/2026/12/04/rollout-lead.jsonl"
    p_child = "sessions/2026/12/04/rollout-child.jsonl"
    p_grand = "sessions/2026/12/04/rollout-grand.jsonl"
    files = {
        p_lead: (
            json.dumps({"type": "session_meta", "payload": {"id": "t-lead"}}) + "\n"
        ).encode(),
        p_child: (
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": "t-child", "parent_thread_id": "t-lead"},
                }
            )
            + "\n"
        ).encode(),
        p_grand: (
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": "t-grand", "parent_thread_id": "t-child"},
                }
            )
            + "\n"
        ).encode(),
    }
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(cas, files)
    named = _MemoryNamedStore()

    def fake_harbor(path: Path, identity: tuple[int, int], **kwargs: Any) -> Any:
        """Emit valid ATIF for each Codex rollout."""
        del identity
        out_dir = kwargs["scratch"] / f"out-{path.stem}"
        out_dir.mkdir(parents=True, exist_ok=True)
        traj = out_dir / "trajectory.json"
        traj.write_text(json.dumps(_fake_harbor_trajectory(path.stem)))
        return plugin_exec.Converted(traj)

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert.harbor_conversion", fake_harbor)
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="codex",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path,
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    by_agent = {lane.agent_id: lane for lane in result.lanes}
    assert by_agent["t-lead"].depth == 0
    assert by_agent["t-lead"].parent_lane_id is None
    assert by_agent["t-child"].depth == 1
    assert by_agent["t-child"].parent_lane_id == by_agent["t-lead"].lane_id
    assert by_agent["t-grand"].depth == 2
    assert by_agent["t-grand"].parent_lane_id == by_agent["t-child"].lane_id


async def test_cursor_ide_transcript_normalizes_and_converts_through_harbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cursor IDE `role`-keyed transcripts normalize to cursor-cli events for Harbor."""
    cursor_path = (
        "projects/work-demo/agent-transcripts/"
        "0f0e0d0c-0000-4000-8000-000000000001/"
        "0f0e0d0c-0000-4000-8000-000000000001.jsonl"
    )
    cursor_bytes = (
        json.dumps(
            {
                "role": "user",
                "message": {"content": [{"type": "text", "text": f"hi {RAW_SECRET}"}]},
            }
        )
        + "\n"
        + json.dumps(
            {
                "role": "assistant",
                "message": {"content": [{"type": "text", "text": "hello back"}]},
            }
        )
        + "\n"
    ).encode()
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(cas, {cursor_path: cursor_bytes})
    named = _MemoryNamedStore()

    seen_normalized: list[list[dict[str, Any]]] = []

    def fake_cursor_harbor(
        path: Path,
        identity: tuple[int, int],
        *,
        run: Any,
        model: str,
        scratch: Path,
        **kwargs: Any,
    ) -> Any:
        """Verify Cursor IDE records were normalized to cursor-cli events for Harbor."""
        del identity, model, kwargs
        assert run.harbor_agent == "cursor-cli"
        assert run.harbor_filename == "cursor-cli.txt"
        records = [json.loads(line) for line in path.read_text().splitlines() if line]
        seen_normalized.append(records)
        out_dir = scratch / "out-cursor"
        out_dir.mkdir(parents=True, exist_ok=True)
        traj = out_dir / "trajectory.json"
        traj.write_text(json.dumps(_fake_harbor_trajectory(f"hi {RAW_SECRET}")))
        return plugin_exec.Converted(traj)

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert.harbor_conversion", fake_cursor_harbor)
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="cursor",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path,
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    assert len(result.lanes) == 1
    assert len(seen_normalized) == 1
    assert seen_normalized[0][0]["type"] == "user"
    assert seen_normalized[0][0]["message"]["role"] == "user"
    assert seen_normalized[0][0]["session_id"] == "0f0e0d0c-0000-4000-8000-000000000001"
    assert seen_normalized[0][1]["type"] == "assistant"
    assert seen_normalized[0][1]["message"]["role"] == "assistant"
    lane = result.lanes[0]
    assert lane.atif_digest is not None
    assert lane.event_count == 2
    assert RAW_SECRET.encode() not in cas.objects[lane.native_digest]
    assert RAW_SECRET.encode() not in cas.objects[lane.atif_digest]


async def test_harbor_passthrough_and_atif_limit_keeps_masked_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor ATIF masks cleanly; over-limit lanes keep masked native without ATIF."""
    traj_bytes = json.dumps(_fake_harbor_trajectory(f"secret {RAW_SECRET}")).encode()
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(cas, {"trial/trajectory.json": traj_bytes})
    named = _MemoryNamedStore()

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)

    # 1. Normal Harbor ATIF succeeds with masked native and masked ATIF.
    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="harbor",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    ok_result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "ok",
        launcher=Path("/bin/true"),
    )
    assert ok_result.ok is True
    assert ok_result.lanes[0].atif_digest is not None
    assert ok_result.lanes[0].event_count == 2
    assert RAW_SECRET.encode() not in cas.objects[ok_result.lanes[0].atif_digest]

    # 2. Exceeding `MAX_ATIF_BYTES` keeps masked native with `atif_digest=None`.
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 16)
    limited_result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=_MemoryNamedStore(),
        work=tmp_path / "limited",
        launcher=Path("/bin/true"),
    )
    assert limited_result.ok is True
    lane = limited_result.lanes[0]
    assert lane.atif_digest is None
    assert lane.event_count == 0
    assert RAW_SECRET.encode() not in cas.objects[lane.native_digest]


async def test_antigravity_and_harbor_conversion_error_keep_masked_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Harbor fails on a lane, it keeps masked native with `atif_digest=None`."""
    lead = "brain/lead-0001/.system_generated/logs/transcript_full.jsonl"
    lane = "brain/lane-0002/.system_generated/logs/transcript_full.jsonl"
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(
        cas,
        {
            lead: f'{{"step_index":0,"content":"{RAW_SECRET}"}}\n'.encode(),
            lane: b'{"step_index":0,"content":"child"}\n',
        },
    )
    named = _MemoryNamedStore()

    def failing_harbor(*args: Any, **kwargs: Any) -> Any:
        """Simulate a Harbor converter limit failure."""
        del args, kwargs
        raise AtifLimitExceeded("too large")

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert.harbor_conversion", failing_harbor)
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="antigravity",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path,
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    assert len(result.lanes) == 2
    assert all(item.atif_digest is None for item in result.lanes)
    assert RAW_SECRET.encode() not in cas.objects[result.lanes[0].native_digest]


async def test_trusted_parent_refuses_symlink_outputs_from_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trusted parent reads sandbox outputs with O_NOFOLLOW and fails on symlinks."""
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(
        cas,
        {"trial/trajectory.json": json.dumps(_fake_harbor_trajectory("ok")).encode()},
    )
    named = _MemoryNamedStore()
    secret_target = tmp_path / "host-secret.txt"
    secret_target.write_text("do-not-read")

    sandbox_called: list[bool] = []

    async def malicious_sandbox(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Replace sandbox output file with a symlink pointing outside the sandbox."""
        del home, env, launcher, egress, timeout
        sandbox_called.append(True)
        work_dir = Path(argv[argv.index("--sandbox-convert") + 1])
        out_dir = work_dir / "out" / "0"
        out_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(secret_target, out_dir / "native.bin")
        (work_dir / "summary.json").write_text(
            json.dumps({"lanes": [{"index": 0, "has_atif": False, "event_count": 0}]})
        )
        return 0

    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", malicious_sandbox)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="harbor",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "run",
        launcher=Path("/bin/true"),
    )
    assert sandbox_called == [True]
    assert result.ok is False
    assert result.error is not None
    assert (
        "symbolic links" in result.error.lower()
        or "symlink" in result.error.lower()
        or "loop" in result.error.lower()
        or "native.bin" in result.error.lower()
    )


def test_plugin_exec_main_dispatches_trace_convert_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`plugin_exec.main()` hands `GE_TRACE_CONVERT_ORDER` to `trace_convert.main()`."""
    monkeypatch.setenv(TRACE_CONVERT_ORDER_ENV, "{}")
    with patch("ge_core.trace_convert.main", return_value=7) as mock_main:
        assert plugin_exec.main(["--work", "/tmp/conversion"]) == 7
    mock_main.assert_called_once_with(["--work", "/tmp/conversion"])
    assert isinstance(
        ConvertedLane(
            lane_id=UUID(int=1),
            parent_lane_id=None,
            agent_id="a",
            harness="harbor",
            native_digest="sha256:" + "a" * 64,
            atif_digest=None,
            event_count=0,
            started_at=None,
            ended_at=None,
            depth=0,
        ),
        ConvertedLane,
    )


async def test_antigravity_preserves_order_lead_path_across_sorted_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-file Antigravity conversion keeps `order.lead_path` as depth-0 lead."""
    lead_path = "brain/lead-0001/.system_generated/logs/transcript_full.jsonl"
    lane_path = "brain/lane-0002/.system_generated/logs/transcript_full.jsonl"
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(
        cas,
        {
            lane_path: b'{"role":"user","text":"lane"}\n',
            lead_path: b'{"role":"user","text":"lead"}\n',
        },
    )
    named = _MemoryNamedStore()

    def fake_harbor_conversion(agent_name: str, source_dir: Path, **kwargs: Any) -> Any:
        """Emit minimal valid ATIF for each isolated Antigravity lane."""
        del agent_name, source_dir, kwargs
        out_dir = Path(tempfile.mkdtemp(dir=tmp_path))
        traj = out_dir / "trajectory.json"
        traj.write_text(json.dumps(_fake_harbor_trajectory("ok")), encoding="utf-8")
        return SimpleNamespace(trajectory=traj)

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr(
        "ge_core.trace_convert.harbor_conversion", fake_harbor_conversion
    )
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="antigravity",
        upload_manifest_digest=manifest_digest,
        lead_path=lead_path,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "work",
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    assert [(lane.agent_id, lane.depth) for lane in result.lanes] == [
        ("lead-0001", 0),
        ("lane-0002", 1),
    ]
    assert result.lanes[0].parent_lane_id is None
    assert result.lanes[1].parent_lane_id == result.lanes[0].lane_id


async def test_unexpected_harbor_error_keeps_masked_native_without_failing_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected Harbor parser `KeyError` skips ATIF and keeps masked native."""
    lead_bytes = f'{{"type":"user","text":"{RAW_SECRET}"}}\n'.encode()
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(cas, {"lead.jsonl": lead_bytes})
    named = _MemoryNamedStore()

    def broken_harbor(agent_name: str, source_dir: Path, **kwargs: Any) -> Any:
        """Raise an unexpected `KeyError` during Harbor conversion."""
        del agent_name, source_dir, kwargs
        raise KeyError("unexpected_field")

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert.harbor_conversion", broken_harbor)
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)

    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="claude-code",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "work",
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    assert len(result.lanes) == 1
    assert result.lanes[0].atif_digest is None
    assert RAW_SECRET.encode() not in cas.objects[result.lanes[0].native_digest]
    assert cas.put_file_digests == [result.lanes[0].native_digest]


async def test_harbor_run_registry_and_sandbox_stderr_tail_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_harbor_run_for` reuses `pinned_clis.toml` and sandbox bounds stderr/time."""
    import asyncio

    from ge_core.pinned_clis import pinned_cli
    from ge_core.trace_convert import (
        MAX_STDERR_TAIL_BYTES,
        _harbor_run_for,
        _read_stderr_tail,
        _run_sandboxed,
    )

    for harness, cli_name in (
        ("claude-code", "claude-code"),
        ("codex", "codex"),
        ("antigravity", "agy"),
    ):
        cli = pinned_cli(cli_name)
        assert cli is not None and cli.run is not None
        run = _harbor_run_for(harness)
        assert run is not None
        assert run.harbor_agent == cli.run.harbor_agent
        assert run.harbor_logs == cli.run.harbor_logs
        assert run.harbor_filename == cli.run.harbor_filename
        assert run.harbor_source is None
    cursor_run = _harbor_run_for("cursor")
    assert cursor_run is not None and cursor_run.harbor_agent == "cursor-cli"

    reader = asyncio.StreamReader()
    reader.feed_data(b"a" * (MAX_STDERR_TAIL_BYTES * 3) + b"TAIL-END")
    reader.feed_eof()
    tail = await _read_stderr_tail(reader, limit=MAX_STDERR_TAIL_BYTES)
    assert len(tail) == MAX_STDERR_TAIL_BYTES
    assert tail.endswith(b"TAIL-END")

    monkeypatch.setattr(
        "ge_core.trace_convert.sandboxed",
        lambda argv, **_kwargs: argv,
    )
    with pytest.raises(TimeoutError):
        await _run_sandboxed(
            ["python3", "-c", "import time; time.sleep(10)"],
            home=tmp_path,
            env={},
            launcher=Path("/bin/true"),
            egress=False,
            timeout=0.05,
        )


async def test_post_masking_atif_expansion_drops_atif_without_failing_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If JSON escaping expands masked ATIF over `MAX_ATIF_BYTES`, drop ATIF only."""
    # Non-ASCII UTF-8 (3 bytes/char) expands to 6-byte `\uXXXX` escapes in json.dump.
    raw_atif = json.dumps(
        _fake_harbor_trajectory("漢" * 40), ensure_ascii=False
    ).encode("utf-8")
    escaped_len = len(
        json.dumps(_fake_harbor_trajectory("漢" * 40), ensure_ascii=True).encode(
            "utf-8"
        )
    )
    assert len(raw_atif) < escaped_len
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", len(raw_atif) + 10)
    assert escaped_len > plugin_atif.MAX_ATIF_BYTES

    cas = _MemoryCas()
    manifest_digest = _upload_manifest(cas, {"trial-1/trajectory.json": raw_atif})
    named = _MemoryNamedStore()

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)
    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="harbor",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "work",
        launcher=Path("/bin/true"),
    )
    assert result.ok is True
    assert len(result.lanes) == 1
    assert result.lanes[0].atif_digest is None
    assert result.lanes[0].native_digest in cas.objects


async def test_checkpoint_is_written_before_cas_puts_so_mid_lane_cancel_reclaims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write-ahead checkpoint records native+ATIF digests before CAS puts."""
    import asyncio

    traj_bytes = json.dumps(_fake_harbor_trajectory(f"secret {RAW_SECRET}")).encode()
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(cas, {"trial/trajectory.json": traj_bytes})
    named = _MemoryNamedStore()

    ckpt = checkpoint_name(GROUP_ID, 0)
    orig_put_file = cas.put_file

    async def checked_put_file(
        source: Path, *, expected_digest: str, content_type: str | None = None
    ) -> StoredObject:
        """Verify checkpoint already holds both digests before native upload."""
        assert ckpt in named.files
        recorded = json.loads(named.files[ckpt])
        assert len(recorded) == 2
        assert expected_digest in recorded
        return await orig_put_file(
            source, expected_digest=expected_digest, content_type=content_type
        )

    async def cancel_on_atif(data: bytes, *, content_type: str = "") -> StoredObject:
        """Verify ATIF digest is already checkpointed before cancelling upload."""
        del content_type
        assert ckpt in named.files
        assert digest_bytes(data) in json.loads(named.files[ckpt])
        raise asyncio.CancelledError("cancelled during ATIF put")

    monkeypatch.setattr(cas, "put_file", checked_put_file)
    monkeypatch.setattr(cas, "put_bytes", cancel_on_atif)

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)
    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="harbor",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    with pytest.raises(asyncio.CancelledError):
        await run_conversion(
            order,
            storage=cast(ObjectStorage, cas),
            named=named,
            work=tmp_path / "work",
            launcher=Path("/bin/true"),
        )
    # Native blob was uploaded before ATIF cancel, and checkpoint already recorded it.
    assert len(cas.put_file_digests) == 1
    ckpt = checkpoint_name(GROUP_ID, 0)
    assert ckpt in named.files
    recorded = json.loads(named.files[ckpt])
    assert cas.put_file_digests[0] in recorded
    assert result_name(GROUP_ID) not in named.files


async def test_oversized_cursor_transcript_and_oversized_manifest_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized Cursor lines skip ATIF safely; oversized manifests fail before read."""
    from ge_core import trace_convert

    cursor_line = json.dumps({"role": "user", "message": {"text": "x" * 128}}) + "\n"
    src = tmp_path / "cursor.jsonl"
    src.write_text(cursor_line, encoding="utf-8")
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 64)
    with pytest.raises(AtifLimitExceeded):
        trace_convert._normalize_cursor_transcript(src, tmp_path / "out.txt", "sess-1")

    cas = _MemoryCas()
    manifest_digest = cas.put_raw(b"x" * 128)
    monkeypatch.setattr(trace_convert, "MAX_LAYER_MANIFEST_BYTES", 64)
    named = _MemoryNamedStore()
    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="claude-code",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "work",
        launcher=Path("/bin/true"),
    )
    assert result.ok is False
    assert result.error is not None
    assert "64 byte limit" in result.error


async def test_agent_id_is_scrubbed_and_atif_skip_reason_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Credential-shaped Codex `agent_id` is scrubbed and ATIF skip reason is logged."""
    rollout = (
        json.dumps({"type": "session_meta", "payload": {"id": f"sess-{RAW_SECRET}"}})
        + "\n"
    ).encode()
    cas = _MemoryCas()
    manifest_digest = _upload_manifest(
        cas, {"sessions/2026/12/04/rollout-1.jsonl": rollout}
    )
    named = _MemoryNamedStore()

    def broken_harbor(*_args: Any, **_kwargs: Any) -> Any:
        """Force ATIF conversion failure so parent logs the child skip reason."""
        raise KeyError("bad_schema")

    async def run_local(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Run sandbox conversion inline."""
        del home, env, launcher, egress, timeout
        convert_sandbox_dir(Path(argv[argv.index("--sandbox-convert") + 1]))
        return 0

    monkeypatch.setattr("ge_core.trace_convert.harbor_conversion", broken_harbor)
    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", run_local)
    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="codex",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    with caplog.at_level("WARNING", logger="ge_core.trace_convert"):
        result = await run_conversion(
            order,
            storage=cast(ObjectStorage, cas),
            named=named,
            work=tmp_path / "work",
            launcher=Path("/bin/true"),
        )
    assert result.ok is True
    assert len(result.lanes) == 1
    assert result.lanes[0].agent_id is not None
    assert RAW_SECRET not in result.lanes[0].agent_id
    assert any("skipped ATIF: KeyError" in rec.message for rec in caplog.records)


async def test_open_regular_file_rejects_fifo_and_directory_sandbox_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trusted parent rejects non-regular sandbox outputs such as FIFOs and dirs."""
    from ge_core import trace_convert

    fifo = tmp_path / "out.fifo"
    os.mkfifo(fifo)
    directory = tmp_path / "out.dir"
    directory.mkdir()
    regular = tmp_path / "out.bin"
    regular.write_bytes(b"ok")

    with (
        pytest.raises(ValueError, match="not a regular file"),
        trace_convert._open_regular_file(tmp_path, "out.fifo", max_bytes=1024),
    ):
        pass
    with (
        pytest.raises((IsADirectoryError, ValueError)),
        trace_convert._open_regular_file(tmp_path, "out.dir", max_bytes=1024),
    ):
        pass
    with trace_convert._open_regular_file(tmp_path, "out.bin", max_bytes=1024) as f:
        assert f.read() == b"ok"

    cas = _MemoryCas()
    manifest_digest = _upload_manifest(
        cas,
        {"trial/trajectory.json": json.dumps(_fake_harbor_trajectory("ok")).encode()},
    )
    named = _MemoryNamedStore()

    async def fifo_sandbox(
        argv: list[str],
        *,
        home: Path,
        env: dict[str, str],
        launcher: Any,
        egress: bool,
        timeout: float | None = None,
    ) -> int:
        """Plant a FIFO at the sandbox lane output leaf instead of a regular file."""
        del home, env, launcher, egress, timeout
        work_dir = Path(argv[argv.index("--sandbox-convert") + 1])
        out_dir = work_dir / "out" / "0"
        out_dir.mkdir(parents=True, exist_ok=True)
        os.mkfifo(out_dir / "native.bin")
        (work_dir / "summary.json").write_text(
            json.dumps({"lanes": [{"index": 0, "has_atif": False, "event_count": 0}]})
        )
        return 0

    monkeypatch.setattr("ge_core.trace_convert._run_sandboxed", fifo_sandbox)
    order = TraceConvertOrder(
        group_id=GROUP_ID,
        source="harbor",
        upload_manifest_digest=manifest_digest,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    result = await run_conversion(
        order,
        storage=cast(ObjectStorage, cas),
        named=named,
        work=tmp_path / "run",
        launcher=Path("/bin/true"),
    )
    assert result.ok is False
    assert result.error is not None
    assert "not a regular file" in result.error


def test_atif_summary_returns_distinct_started_and_ended_timestamps() -> None:
    """`_atif_summary` reports min and max timestamps on a multi-step lane."""
    from ge_core import trace_convert

    trajectory = {
        "schema_version": "ATIF-v1.5",
        "session_id": "sess-span",
        "steps": [
            {
                "step_id": 1,
                "source": "user",
                "message": "start",
                "timestamp": "2026-12-04T12:00:00Z",
            },
            {
                "step_id": 2,
                "source": "agent",
                "message": "work",
                "timestamp": "2026-12-04T12:05:00Z",
            },
            {
                "step_id": 3,
                "source": "agent",
                "message": "finish",
                "timestamp": "2026-12-04T12:12:30Z",
            },
        ],
    }
    count, started, ended = trace_convert._atif_summary(trajectory)
    assert count == 3
    assert started == "2026-12-04T12:00:00+00:00"
    assert ended == "2026-12-04T12:12:30+00:00"
    assert ended != started
