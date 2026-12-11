"""Sandboxed per-lane native trace conversion to D4-masked native and ATIF copies."""

from __future__ import annotations

import argparse
import asyncio
import codecs
import contextlib
import hashlib
import io
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from ge_cli_core.file_scrub import READ_BYTES, scrubbed_text_chunks
from ge_cli_core.scrubber import scrub
from ge_cli_core.trace_layout import (
    MAX_CODEX_META_LINE_BYTES,
    TraceGroupLayout,
    TraceLayoutError,
    codex_thread_links,
    validate_trace_group_paths,
)
from ge_core import plugin_atif
from ge_core.bundle import MAX_BUNDLE_DECOMPRESSED_BYTES
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
)
from ge_core.pinned_clis import PluginRun, pinned_cli
from ge_core.plugin_exec import (
    ERROR_TAIL_BYTES,
    MAX_REPORT_MANIFEST_BYTES,
    SANDBOX_PATH,
    STAGE_RESERVE_SEC,
    Launcher,
    harbor_conversion,
    sandbox_launcher,
    sandboxed,
)
from ge_core.plugin_exec import (
    _stop as _stop_sandbox,
)
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: Environment variable carrying a JSON `TraceConvertOrder` into `ge-plugin-run`.
TRACE_CONVERT_ORDER_ENV = "GE_TRACE_CONVERT_ORDER"
#: Sandbox-writable root under `/work` (matches `plugin_exec.WORK_DIR`).
WORK_DIR = Path("/work/trace-convert")
#: Bounded stderr tail retained when the offline sandbox exits non-zero.
MAX_STDERR_TAIL_BYTES = ERROR_TAIL_BYTES


def tree_depths[NodeT](parents: Mapping[NodeT, NodeT | None]) -> dict[NodeT, int]:
    """Compute iterative node depths from *parents*, rejecting cycles/orphans."""
    depths: dict[NodeT, int] = {}
    for start in parents:
        if start in depths:
            continue
        chain: list[NodeT] = []
        visiting: set[NodeT] = set()
        cursor: NodeT | None = start
        while cursor is not None and cursor not in depths:
            if cursor in visiting:
                raise ValueError("lane tree contains a cyclic parent link")
            if cursor not in parents:
                raise ValueError(f"lane {start} references unknown parent")
            visiting.add(cursor)
            chain.append(cursor)
            cursor = parents[cursor]
        base = -1 if cursor is None else depths[cursor]
        for offset, node in enumerate(reversed(chain), start=1):
            depths[node] = base + offset
    return depths


def trace_conversion_workflow_id(group_id: UUID | str) -> str:
    """Deterministic Temporal workflow ID for one trace group's conversion."""
    return f"trace-conversion/{group_id}"


def result_prefix(group_id: UUID | str) -> str:
    """Named-store prefix under the worker's `plugin-runs/` cleanup grant."""
    return f"plugin-runs/trace-conversions/{group_id}/"


def result_name(group_id: UUID | str) -> str:
    """Create-only result object holding one conversion's `TraceConvertResult` JSON."""
    return f"{result_prefix(group_id)}result.json"


def checkpoint_name(group_id: UUID | str, lane_index: int) -> str:
    """Create-only per-lane checkpoint object recording published CAS digests."""
    return f"{result_prefix(group_id)}published-{lane_index}.json"


class TraceConvertOrder(BaseModel):
    """Input payload passed to `ge-plugin-run` to convert one uploaded trace group."""

    model_config = ConfigDict(extra="ignore")

    group_id: UUID
    source: str
    upload_manifest_digest: str
    lead_path: str | None = None
    cas_bucket: str
    cas_project: str


class ConvertedLane(BaseModel):
    """One converted lane's masked CAS addresses, tree link, and ATIF summary."""

    model_config = ConfigDict(extra="ignore")

    lane_id: UUID
    parent_lane_id: UUID | None = None
    agent_id: str | None = None
    harness: str
    native_digest: str
    atif_digest: str | None = None
    event_count: int = 0
    started_at: datetime | None = None
    ended_at: datetime | None = None
    depth: int = 0


class TraceConvertResult(BaseModel):
    """Outcome written by the trusted parent and filed by `trace_conversion_finish`."""

    model_config = ConfigDict(extra="ignore")

    ok: bool
    lanes: list[ConvertedLane] = Field(default_factory=list)
    error: str | None = None
    published_digests: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _PlannedLane:
    """One validated lane scheduled for isolated sandbox conversion."""

    index: int
    lane_id: UUID
    parent_lane_id: UUID | None
    agent_id: str | None
    harness: str
    depth: int
    path: str
    digest: str
    size: int


def _open_regular_file(root: Path, *parts: str, max_bytes: int) -> io.BufferedReader:
    """Walk *parts* under *root* with `O_NOFOLLOW`, verify regular file and size."""
    dir_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    file_flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    if not parts:
        raise ValueError("sandbox output path is empty")
    parent_fd = os.open(root, dir_flags)
    try:
        for segment in parts[:-1]:
            next_fd = os.open(segment, dir_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        leaf_fd = os.open(parts[-1], file_flags, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    incoming = os.fdopen(leaf_fd, "rb")
    try:
        st = os.fstat(incoming.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"sandbox output is not a regular file: {parts[-1]}")
        if st.st_size > max_bytes:
            raise ValueError(f"sandbox output exceeds size limit: {parts[-1]}")
    except BaseException:
        incoming.close()
        raise
    return incoming


def _read_regular_file(root: Path, *parts: str, max_bytes: int) -> bytes:
    """Read a verified regular file under *root* up to *max_bytes*."""
    with _open_regular_file(root, *parts, max_bytes=max_bytes) as incoming:
        data = incoming.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"sandbox output exceeds size limit: {parts[-1]}")
        return data


def _hash_regular_file(root: Path, *parts: str, max_bytes: int) -> tuple[Path, str]:
    """Stream-hash a verified regular file under *root* without buffering in RAM."""
    hasher = hashlib.sha256()
    total = 0
    with _open_regular_file(root, *parts, max_bytes=max_bytes) as incoming:
        while chunk := incoming.read(READ_BYTES):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"sandbox output exceeds size limit: {parts[-1]}")
            hasher.update(chunk)
    return root.joinpath(*parts), f"sha256:{hasher.hexdigest()}"


def _parse_iso_utc(raw: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC datetime, or None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _atif_summary(data: dict[str, Any]) -> tuple[int, str | None, str | None]:
    """Return `(event_count, started_at_iso, ended_at_iso)` from an ATIF object."""
    steps = data.get("steps")
    if not isinstance(steps, list):
        raise ValueError("ATIF trajectory is missing steps list")
    timestamps = [
        ts
        for step in steps
        if isinstance(step, dict)
        and (ts := _parse_iso_utc(step.get("timestamp"))) is not None
    ]
    if not timestamps:
        return len(steps), None, None
    started = min(timestamps)
    ended = max(max(timestamps), started)
    return len(steps), started.isoformat(), ended.isoformat()


def _mask_native_file(source: Path, dest: Path) -> None:
    """Stream *source* through D4 credential scrubbing into *dest*."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def _chunks() -> Iterator[str]:
        """Yield decoded UTF-8 chunks from *source*."""
        with source.open("rb") as handle:
            while raw := handle.read(READ_BYTES):
                yield decoder.decode(raw, final=False)
        tail = decoder.decode(b"", final=True)
        if tail:
            yield tail

    with dest.open("wb") as outgoing:
        for clean in scrubbed_text_chunks(_chunks()):
            outgoing.write(clean.encode("utf-8"))


def _normalize_cursor_transcript(source: Path, dest: Path, session_id: str) -> None:
    """Normalize Cursor IDE `role`-keyed lines within `MAX_ATIF_BYTES`."""
    limit = plugin_atif.MAX_ATIF_BYTES
    if source.stat().st_size > limit:
        raise plugin_atif.AtifLimitExceeded("Cursor transcript exceeds MAX_ATIF_BYTES")
    total_in = 0
    total_out = 0
    with (
        source.open("rb") as incoming,
        dest.open("w", encoding="utf-8") as outgoing,
    ):
        while raw_bytes := incoming.readline(limit + 1):
            total_in += len(raw_bytes)
            if len(raw_bytes) > limit or total_in > limit:
                raise plugin_atif.AtifLimitExceeded(
                    "Cursor transcript exceeds MAX_ATIF_BYTES"
                )
            raw_line = raw_bytes.decode("utf-8", errors="replace")
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except ValueError:
                out_line = raw_line
            else:
                if (
                    isinstance(record, dict)
                    and "type" not in record
                    and record.get("role") in ("user", "assistant")
                ):
                    role = record["role"]
                    message = record.get("message")
                    if isinstance(message, dict) and "role" not in message:
                        message = {"role": role, **message}
                    normalized: dict[str, Any] = {
                        **record,
                        "type": role,
                        "message": message,
                        "session_id": record.get("session_id") or session_id,
                    }
                    out_line = json.dumps(normalized) + "\n"
                else:
                    out_line = raw_line
            total_out += len(out_line.encode("utf-8"))
            if total_out > limit:
                raise plugin_atif.AtifLimitExceeded(
                    "Normalized Cursor transcript exceeds MAX_ATIF_BYTES"
                )
            outgoing.write(out_line)


#: Maps trace-group harness names to `pinned_clis.toml` entries.
_HARNESS_PINNED_CLI: dict[str, str] = {
    "claude-code": "claude-code",
    "codex": "codex",
    "antigravity": "agy",
    "cursor": "cursor",
}


def _harbor_run_for(harness: str) -> PluginRun | None:
    """Return the `PluginRun` mapping telling Harbor how to convert *harness*."""
    cli_name = _HARNESS_PINNED_CLI.get(harness)
    if cli_name is None:
        return None
    cli = pinned_cli(cli_name)
    if cli is None:
        return None
    if cli.run is not None:
        # Uploaded traces are already path-validated; allow any filename.
        return replace(cli.run, harbor_source=None)
    if harness == "cursor" and cli.harbor_agent:
        return PluginRun(
            skills_dir="",
            argv=(),
            harbor_agent=cli.harbor_agent,
            harbor_logs="",
            harbor_filename=f"{cli.harbor_agent}.txt",
        )
    return None


def _convert_one_lane(
    in_path: Path, out_dir: Path, *, harness: str, agent_id: str, scratch: Path
) -> dict[str, Any]:
    """Mask native bytes and optionally convert one isolated lane to masked ATIF."""
    out_dir.mkdir(parents=True, exist_ok=True)
    _mask_native_file(in_path, out_dir / "native.bin")
    atif_out = out_dir / "atif.json"
    lane_scratch = Path(tempfile.mkdtemp(prefix="lane-", dir=scratch))
    converted_dir: Path | None = None
    try:
        if harness == "harbor":
            parsed = json.loads(plugin_atif.atif_bytes(in_path))
            if not isinstance(parsed, dict) or not isinstance(
                parsed.get("steps"), list
            ):
                raise ValueError("Harbor trajectory must be an ATIF object with steps")
            with atif_out.open("w", encoding="utf-8") as handle:
                plugin_atif.mask_trajectory(in_path, handle, ())
        else:
            run = _harbor_run_for(harness)
            if run is None:
                return {"has_atif": False, "event_count": 0}
            convert_source = in_path
            if harness == "cursor":
                convert_source = lane_scratch / "cursor-cli.txt"
                _normalize_cursor_transcript(in_path, convert_source, agent_id)
            info = convert_source.stat()
            converted = harbor_conversion(
                convert_source,
                (info.st_dev, info.st_ino),
                run=run,
                model="unknown",
                scratch=lane_scratch,
            )
            if converted is None or converted.trajectory is None:
                return {"has_atif": False, "event_count": 0}
            converted_dir = converted.trajectory.parent
            with atif_out.open("w", encoding="utf-8") as handle:
                plugin_atif.mask_trajectory(converted.trajectory, handle, ())
        if atif_out.stat().st_size > plugin_atif.MAX_ATIF_BYTES:
            raise plugin_atif.AtifLimitExceeded(
                "masked ATIF exceeds MAX_ATIF_BYTES after JSON serialization"
            )
        masked_data = json.loads(atif_out.read_text(encoding="utf-8"))
        event_count, started_at, ended_at = _atif_summary(masked_data)
        return {
            "has_atif": True,
            "event_count": event_count,
            "started_at": started_at,
            "ended_at": ended_at,
        }
    except Exception as exc:
        err_kind = type(exc).__name__
        logger.warning("lane %s ATIF conversion skipped: %s", scrub(agent_id), err_kind)
        atif_out.unlink(missing_ok=True)
        return {"has_atif": False, "event_count": 0, "atif_error": err_kind}
    finally:
        if converted_dir is not None:
            shutil.rmtree(converted_dir, ignore_errors=True)
        shutil.rmtree(lane_scratch, ignore_errors=True)


def convert_sandbox_dir(work_dir: Path) -> None:
    """Run inside the offline sandbox: mask and convert each planned lane alone."""
    plan = json.loads((work_dir / "plan.json").read_text(encoding="utf-8"))
    scratch = work_dir / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    summaries: list[dict[str, Any]] = []
    for item in plan["lanes"]:
        idx = int(item["index"])
        in_path = work_dir / "in" / str(idx) / str(item["filename"])
        out_dir = work_dir / "out" / str(idx)
        info = _convert_one_lane(
            in_path,
            out_dir,
            harness=str(item["harness"]),
            agent_id=str(item["agent_id"] or f"lane-{idx}"),
            scratch=scratch,
        )
        summaries.append({"index": idx, **info})
    (work_dir / "summary.json").write_text(
        json.dumps({"lanes": summaries}), encoding="utf-8"
    )


def _plan_lanes(
    layout: TraceGroupLayout,
    by_path: dict[str, LayerEntry],
    storage: ObjectStorage,
) -> list[_PlannedLane]:
    """Build topologically ordered parent-linked lanes from *layout*."""
    if layout.source == "codex":

        def _open_lines(path: str) -> Iterator[str]:
            """Stream byte-bounded UTF-8 lines of a Codex rollout from CAS."""
            entry = by_path[path]
            assert entry.digest is not None and entry.size is not None
            raw = storage.open_reader(entry.digest, expected_size=entry.size)
            reader = io.BufferedReader(raw) if isinstance(raw, io.RawIOBase) else raw
            limit = MAX_CODEX_META_LINE_BYTES + 1
            total = 0
            try:
                while True:
                    remaining = entry.size - total
                    if remaining < 0:
                        raise TraceLayoutError(
                            "Codex rollout exceeds declared file size"
                        )
                    chunk = reader.readline(min(limit, remaining + 1))
                    if not chunk:
                        break
                    if len(chunk) > MAX_CODEX_META_LINE_BYTES:
                        raise TraceLayoutError(
                            "Codex rollout line exceeds metadata record size limit"
                        )
                    total += len(chunk)
                    if total > entry.size:
                        raise TraceLayoutError(
                            "Codex rollout exceeds declared file size"
                        )
                    yield chunk.decode("utf-8", errors="replace")
            finally:
                reader.close()

        meta = codex_thread_links(layout, _open_lines)
        by_thread = {tid: path for path, (tid, _parent) in meta.items()}
        parents = {
            path: None if parent_tid is None else by_thread[parent_tid]
            for path, (_tid, parent_tid) in meta.items()
        }
        depths = tree_depths(parents)

        ordered = sorted(meta, key=lambda p: (depths[p], p))
        lane_ids = {path: uuid4() for path in ordered}
        planned: list[_PlannedLane] = []
        for idx, path in enumerate(ordered):
            entry = by_path[path]
            assert entry.digest is not None and entry.size is not None
            tid, parent_tid = meta[path]
            parent_id = None if parent_tid is None else lane_ids[by_thread[parent_tid]]
            planned.append(
                _PlannedLane(
                    index=idx,
                    lane_id=lane_ids[path],
                    parent_lane_id=parent_id,
                    agent_id=tid,
                    harness=layout.source,
                    depth=depths[path],
                    path=path,
                    digest=entry.digest,
                    size=entry.size,
                )
            )
        return planned

    lead_id = uuid4()
    all_paths = [layout.lead_path, *layout.lane_paths]
    planned = []
    for idx, path in enumerate(all_paths):
        entry = by_path[path]
        assert entry.digest is not None and entry.size is not None
        parts = PurePosixPath(path).parts
        if layout.source == "claude-code":
            agent_id = PurePosixPath(path).stem
        elif layout.source == "antigravity":
            agent_id = parts[1]
        elif layout.source == "cursor":
            agent_id = parts[3]
        else:
            agent_id = parts[0]
        planned.append(
            _PlannedLane(
                index=idx,
                lane_id=lead_id if idx == 0 else uuid4(),
                parent_lane_id=None if idx == 0 else lead_id,
                agent_id=agent_id,
                harness=layout.source,
                depth=0 if idx == 0 else 1,
                path=path,
                digest=entry.digest,
                size=entry.size,
            )
        )
    return planned


async def _read_stderr_tail(
    stream: asyncio.StreamReader | None, limit: int = MAX_STDERR_TAIL_BYTES
) -> bytes:
    """Drain *stream* while retaining only the trailing *limit* bytes in RAM."""
    if stream is None:
        return b""
    tail = bytearray()
    while chunk := await stream.read(READ_BYTES):
        if len(chunk) >= limit:
            tail = bytearray(chunk[-limit:])
        else:
            tail.extend(chunk)
            if len(tail) > limit:
                del tail[: len(tail) - limit]
    return bytes(tail)


async def _run_sandboxed(
    argv: list[str],
    *,
    home: Path,
    env: dict[str, str],
    launcher: Launcher,
    egress: bool,
    timeout: float | None = None,
) -> int:
    """Execute *argv* inside the offline sandbox with bounded stderr and cleanup."""
    launch = sandboxed(argv, home=home, env=env, launcher=launcher, egress=egress)
    proc = await asyncio.create_subprocess_exec(
        *launch,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.create_task(_read_stderr_tail(proc.stderr))
    try:
        async with asyncio.timeout(timeout):
            await proc.wait()
            stderr = await stderr_task
    except BaseException:
        await _stop_sandbox(proc, launch)
        stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stderr_task
        raise
    if proc.returncode != 0:
        logger.warning(
            "trace conversion sandbox exited %s: %s",
            proc.returncode,
            scrub(stderr.decode("utf-8", errors="replace")),
        )
    return int(proc.returncode or 0)


def _stage_cas_object(
    storage: ObjectStorage, digest: str, expected_size: int, dest: Path
) -> None:
    """Stream a verified CAS object directly into *dest* without buffering in RAM."""
    with (
        storage.open_reader(digest, expected_size=expected_size) as reader,
        dest.open("wb") as outgoing,
    ):
        shutil.copyfileobj(reader, outgoing, length=READ_BYTES)


def _read_cas_manifest(
    storage: ObjectStorage, digest: str, expected_size: int
) -> bytes:
    """Read and verify a CAS layer manifest within `MAX_LAYER_MANIFEST_BYTES`."""
    if expected_size > MAX_LAYER_MANIFEST_BYTES:
        raise ValueError(
            f"upload manifest exceeds {MAX_LAYER_MANIFEST_BYTES} byte limit"
        )
    with storage.open_reader(digest, expected_size=expected_size) as reader:
        data = reader.read(MAX_LAYER_MANIFEST_BYTES + 1)
    if len(data) > MAX_LAYER_MANIFEST_BYTES:
        raise ValueError(
            f"upload manifest exceeds {MAX_LAYER_MANIFEST_BYTES} byte limit"
        )
    return data


async def run_conversion(
    order: TraceConvertOrder,
    *,
    storage: ObjectStorage,
    named: NamedObjectStore,
    work: Path = WORK_DIR,
    launcher: Launcher | None = None,
) -> TraceConvertResult:
    """Trusted parent: stage CAS inputs, run offline sandbox, publish masked outputs."""
    work.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix=f"trace-{order.group_id}-", dir=work))
    published: list[str] = []
    try:
        manifest_size = await storage.stat(order.upload_manifest_digest)
        manifest_bytes = await asyncio.to_thread(
            _read_cas_manifest, storage, order.upload_manifest_digest, manifest_size
        )
        entries = decode_layer_manifest(manifest_bytes)
        file_entries = [
            entry
            for entry in entries
            if not entry.directory and entry.digest is not None
        ]
        by_path = {entry.path: entry for entry in file_entries}
        ordered_paths = list(by_path)
        if order.lead_path is not None and order.lead_path in by_path:
            ordered_paths = [
                order.lead_path,
                *(path for path in ordered_paths if path != order.lead_path),
            ]
        layout = await asyncio.to_thread(validate_trace_group_paths, ordered_paths)
        planned = await asyncio.to_thread(_plan_lanes, layout, by_path, storage)
        if not planned:
            raise ValueError("trace group upload manifest contains no lanes")

        for lane in planned:
            lane_dir = run_dir / "in" / str(lane.index)
            lane_dir.mkdir(parents=True, exist_ok=True)
            target = lane_dir / PurePosixPath(lane.path).name
            await asyncio.to_thread(
                _stage_cas_object, storage, lane.digest, lane.size, target
            )

        plan_payload = {
            "lanes": [
                {
                    "index": lane.index,
                    "harness": lane.harness,
                    "filename": PurePosixPath(lane.path).name,
                    "agent_id": lane.agent_id,
                }
                for lane in planned
            ]
        }
        await asyncio.to_thread(
            (run_dir / "plan.json").write_text,
            json.dumps(plan_payload),
            encoding="utf-8",
        )

        exit_code = await _run_sandboxed(
            [
                sys.executable,
                "-m",
                "ge_core.trace_convert",
                "--sandbox-convert",
                str(run_dir),
            ],
            home=run_dir,
            env={
                "HOME": str(run_dir),
                "PATH": SANDBOX_PATH,
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            launcher=launcher or sandbox_launcher(),
            egress=False,
            timeout=float(STAGE_RESERVE_SEC),
        )
        if exit_code != 0:
            raise RuntimeError(f"trace conversion sandbox failed (exit {exit_code})")

        summary = await asyncio.to_thread(
            lambda: json.loads(
                _read_regular_file(
                    run_dir, "summary.json", max_bytes=MAX_REPORT_MANIFEST_BYTES
                )
            )
        )
        by_index = {int(item["index"]): item for item in summary["lanes"]}
        converted_lanes: list[ConvertedLane] = []
        for lane in planned:
            info = by_index[lane.index]
            lane_segment = str(lane.index)
            native_path, native_digest = await asyncio.to_thread(
                _hash_regular_file,
                run_dir,
                "out",
                lane_segment,
                "native.bin",
                max_bytes=MAX_BUNDLE_DECOMPRESSED_BYTES,
            )
            atif_bytes: bytes | None = None
            lane_digests = [native_digest]
            if info.get("has_atif"):
                atif_bytes = await asyncio.to_thread(
                    _read_regular_file,
                    run_dir,
                    "out",
                    lane_segment,
                    "atif.json",
                    max_bytes=plugin_atif.MAX_ATIF_BYTES,
                )
                lane_digests.append(digest_bytes(atif_bytes))
            # Checkpoint digests before CAS puts so mid-lane cancel stays reclaimable.
            await named.write(
                checkpoint_name(order.group_id, lane.index),
                json.dumps(lane_digests).encode("utf-8"),
            )
            native_obj = await storage.put_file(
                native_path,
                expected_digest=native_digest,
                content_type="application/octet-stream",
            )
            published.append(native_obj.digest)
            atif_digest: str | None = None
            if atif_bytes is not None:
                atif_obj = await storage.put_bytes(
                    atif_bytes, content_type="application/json"
                )
                published.append(atif_obj.digest)
                atif_digest = atif_obj.digest
            if info.get("atif_error"):
                logger.warning(
                    "trace conversion %s lane %s skipped ATIF: %s",
                    order.group_id,
                    lane.index,
                    scrub(str(info["atif_error"])),
                )
            converted_lanes.append(
                ConvertedLane(
                    lane_id=lane.lane_id,
                    parent_lane_id=lane.parent_lane_id,
                    agent_id=scrub(lane.agent_id)
                    if lane.agent_id is not None
                    else None,
                    harness=lane.harness,
                    native_digest=native_obj.digest,
                    atif_digest=atif_digest,
                    event_count=int(info.get("event_count") or 0),
                    started_at=_parse_iso_utc(info.get("started_at")),
                    ended_at=_parse_iso_utc(info.get("ended_at")),
                    depth=lane.depth,
                )
            )
        result = TraceConvertResult(ok=True, lanes=converted_lanes)
    except Exception as exc:
        err = scrub(str(exc) or type(exc).__name__)
        logger.warning("trace conversion %s failed: %s", order.group_id, err)
        result = TraceConvertResult(
            ok=False,
            error=err,
            published_digests=published,
        )
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    await named.write(
        result_name(order.group_id),
        result.model_dump_json(exclude_none=True).encode(),
    )
    return result


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for both trusted Cloud Run parent and `--sandbox-convert` child."""
    parser = argparse.ArgumentParser(prog="ge-trace-convert")
    parser.add_argument("--work", type=Path, default=WORK_DIR)
    parser.add_argument("--sandbox-convert", type=Path, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    if args.sandbox_convert is not None:
        convert_sandbox_dir(args.sandbox_convert)
        return 0

    from ge_core.adapters.gcs_storage import GcsStorage
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    order = TraceConvertOrder.model_validate_json(
        os.environ.pop(TRACE_CONVERT_ORDER_ENV)
    )
    storage = GcsStorage(order.cas_bucket, project=order.cas_project)
    named = GcsNamedObjectStore(order.cas_bucket, project=order.cas_project)
    result = asyncio.run(
        run_conversion(
            order,
            storage=storage,
            named=named,
            work=args.work,
            launcher=sandbox_launcher(),
        )
    )
    logger.info("trace conversion %s ok=%s", order.group_id, result.ok)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
