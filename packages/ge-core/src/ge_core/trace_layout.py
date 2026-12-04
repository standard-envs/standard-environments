"""Group layout validation for uploaded native traces against the plugin fixture."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

#: Incident 2026-12-04 (PR 3446 Codex security probe: 1/8/32 MiB newline-free
#: Codex rollout peaked at 2/16/64 MiB in API RAM): cap each scanned metadata line.
MAX_CODEX_META_LINE_BYTES = 1024 * 1024
#: Incident 2026-12-04 (PR 3446 Codex security probe: 512 rollouts with 500 kB IDs
#: peaked at 514 MiB RSS in validate_trace_group_links): bound per-ID and total IDs.
MAX_CODEX_THREAD_ID_BYTES = 1024
MAX_CODEX_META_TOTAL_BYTES = 4 * 1024 * 1024


class TraceLayoutError(ValueError):
    """A trace group's file paths or thread links break the layout contract."""


@dataclass(frozen=True, slots=True)
class TraceGroupLayout:
    """Validated relative-path layout of one uploaded trace group."""

    source: str
    lead_path: str
    lane_paths: tuple[str, ...]
    lane_count: int
    default_label: str


def _parts(path: str) -> tuple[str, ...]:
    """Return normalized POSIX path segments."""
    return PurePosixPath(path).parts


def _is_jsonl(filename: str) -> bool:
    """Return True when *filename* has at least one character before `.jsonl`."""
    return filename.endswith(".jsonl") and len(filename) > len(".jsonl")


def _is_clean_relative(path: str) -> bool:
    """Return True when *path* is a clean relative POSIX path without traversals."""
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    raw_segments = path.split("/")
    return all(seg not in ("", ".", "..") for seg in raw_segments)


def _match_harbor(sorted_paths: list[str]) -> TraceGroupLayout | None:
    """Match Harbor single-lead layout: `<trial>/trajectory.json`."""
    if not any(_parts(p)[-1] == "trajectory.json" for p in sorted_paths):
        return None
    if len(sorted_paths) != 1:
        raise TraceLayoutError(
            "Harbor trace group must contain exactly one <trial>/trajectory.json file"
        )
    parts = _parts(sorted_paths[0])
    if len(parts) != 2 or parts[1] != "trajectory.json":
        raise TraceLayoutError(
            f"Harbor trace path must match <trial>/trajectory.json: {sorted_paths[0]}"
        )
    return TraceGroupLayout(
        source="harbor",
        lead_path=sorted_paths[0],
        lane_paths=(),
        lane_count=1,
        default_label=parts[0],
    )


def _match_cursor(sorted_paths: list[str]) -> TraceGroupLayout | None:
    """Match Cursor layout: `projects/<project>/agent-transcripts/<id>/<id>.jsonl`."""
    if not any(
        len(_parts(p)) >= 3
        and _parts(p)[0] == "projects"
        and _parts(p)[2] == "agent-transcripts"
        for p in sorted_paths
    ):
        return None
    if len(sorted_paths) != 1:
        raise TraceLayoutError(
            "Cursor trace group must contain exactly one lead transcript under "
            "projects/<project>/agent-transcripts/<id>/<id>.jsonl"
        )
    parts = _parts(sorted_paths[0])
    if (
        len(parts) != 5
        or parts[0] != "projects"
        or parts[2] != "agent-transcripts"
        or not _is_jsonl(parts[4])
        or PurePosixPath(parts[4]).stem != parts[3]
    ):
        raise TraceLayoutError(
            "Cursor trace path must match "
            f"projects/<project>/agent-transcripts/<id>/<id>.jsonl: {sorted_paths[0]}"
        )
    return TraceGroupLayout(
        source="cursor",
        lead_path=sorted_paths[0],
        lane_paths=(),
        lane_count=1,
        default_label=parts[3],
    )


def _match_antigravity(ordered_paths: list[str]) -> TraceGroupLayout | None:
    """Match Antigravity `brain/<id>/.system_generated/logs/transcript*.jsonl`."""
    if not any(
        _parts(p)[0] == "brain"
        and not (len(_parts(p)) >= 2 and _parts(p)[1] == "subagents")
        for p in ordered_paths
    ):
        return None
    seen_convs: set[str] = set()
    for path in ordered_paths:
        parts = _parts(path)
        if (
            len(parts) != 5
            or parts[0] != "brain"
            or parts[2] != ".system_generated"
            or parts[3] != "logs"
            or parts[4] not in ("transcript_full.jsonl", "transcript.jsonl")
        ):
            raise TraceLayoutError(
                "Antigravity trace path must match "
                f"brain/<id>/.system_generated/logs/transcript_full.jsonl: {path}"
            )
        if parts[1] in seen_convs:
            raise TraceLayoutError(
                f"Antigravity trace group lists conversation {parts[1]!r} twice"
            )
        seen_convs.add(parts[1])
    # Preserve uploader/fixture order: Antigravity transcripts carry no inline
    # parent link, so the first listed conversation is the group's lead.
    lead = ordered_paths[0]
    return TraceGroupLayout(
        source="antigravity",
        lead_path=lead,
        lane_paths=tuple(ordered_paths[1:]),
        lane_count=len(ordered_paths),
        default_label=_parts(lead)[1],
    )


def _match_codex(sorted_paths: list[str]) -> TraceGroupLayout | None:
    """Match Codex layout: `sessions/<YYYY>/<MM>/<DD>/<rollout>.jsonl`."""
    if not any(
        _parts(p)[0] == "sessions"
        and not (len(_parts(p)) >= 2 and _parts(p)[1] == "subagents")
        for p in sorted_paths
    ):
        return None
    for path in sorted_paths:
        parts = _parts(path)
        if (
            len(parts) != 5
            or parts[0] != "sessions"
            or not (len(parts[1]) == 4 and parts[1].isascii() and parts[1].isdigit())
            or not (len(parts[2]) == 2 and parts[2].isascii() and parts[2].isdigit())
            or not (len(parts[3]) == 2 and parts[3].isascii() and parts[3].isdigit())
            or not _is_jsonl(parts[4])
        ):
            raise TraceLayoutError(
                "Codex trace path must match "
                f"sessions/<YYYY>/<MM>/<DD>/<file>.jsonl: {path}"
            )
    lead = sorted_paths[0]
    return TraceGroupLayout(
        source="codex",
        lead_path=lead,
        lane_paths=tuple(sorted_paths[1:]),
        lane_count=len(sorted_paths),
        default_label=PurePosixPath(lead).stem,
    )


def _match_claude(sorted_paths: list[str]) -> TraceGroupLayout | None:
    """Match Claude Code `<session>.jsonl` plus `<session>/subagents/<lane>.jsonl`."""
    root_jsonl = [p for p in sorted_paths if len(_parts(p)) == 1 and _is_jsonl(p)]
    extra_root = [p for p in sorted_paths if len(_parts(p)) == 1 and not _is_jsonl(p)]
    nested = [p for p in sorted_paths if len(_parts(p)) > 1]
    if not root_jsonl and not any(
        len(_parts(p)) >= 2 and _parts(p)[1] == "subagents" for p in nested
    ):
        return None
    if extra_root:
        raise TraceLayoutError(
            f"Claude Code trace group contains unexpected root file: {extra_root[0]}"
        )
    if len(root_jsonl) != 1:
        raise TraceLayoutError(
            "Claude Code trace group requires exactly one lead <session>.jsonl at root"
        )
    lead = root_jsonl[0]
    session = PurePosixPath(lead).stem
    lanes: list[str] = []
    for path in nested:
        parts = _parts(path)
        if len(parts) != 3 or parts[1] != "subagents" or not _is_jsonl(parts[2]):
            raise TraceLayoutError(
                f"Claude Code lane must match {session}/subagents/<lane>.jsonl: {path}"
            )
        if parts[0] != session:
            raise TraceLayoutError(
                f"Claude Code lane {path} has no matching lead {parts[0]}.jsonl"
            )
        lanes.append(path)
    return TraceGroupLayout(
        source="claude-code",
        lead_path=lead,
        lane_paths=tuple(lanes),
        lane_count=1 + len(lanes),
        default_label=session,
    )


def _path_harness_hint(path: str) -> str | None:
    """Identify the likely harness for a single relative path, or None if unknown."""
    parts = _parts(path)
    if parts[-1] == "trajectory.json":
        return "harbor"
    if len(parts) >= 3 and parts[0] == "projects" and parts[2] == "agent-transcripts":
        return "cursor"
    if (len(parts) == 1 and _is_jsonl(path)) or (
        len(parts) >= 2 and parts[1] == "subagents"
    ):
        return "claude-code"
    if parts[0] == "brain":
        return "antigravity"
    if parts[0] == "sessions":
        return "codex"
    return None


def validate_trace_group_paths(paths: Sequence[str]) -> TraceGroupLayout:
    """Validate relative paths against the canonical trace group layout rules."""
    if not paths:
        raise TraceLayoutError("trace group must contain at least one file")
    for path in paths:
        if not _is_clean_relative(path):
            raise TraceLayoutError(
                f"trace group path is not a clean relative path: {path!r}"
            )
    if len(set(paths)) != len(paths):
        raise TraceLayoutError("trace group lists a path more than once")
    hints = {_path_harness_hint(path) for path in paths}
    if len(hints - {None}) > 1:
        raise TraceLayoutError(
            "trace group mixes files from multiple harness layouts; upload one "
            "harness group at a time"
        )
    ordered_paths = list(paths)
    sorted_paths = sorted(ordered_paths)
    for matcher, candidate in (
        (_match_harbor, sorted_paths),
        (_match_cursor, sorted_paths),
        (_match_antigravity, ordered_paths),
        (_match_codex, sorted_paths),
        (_match_claude, sorted_paths),
    ):
        found = matcher(candidate)
        if found is not None:
            return found
    raise TraceLayoutError(
        "unsupported trace group layout; expected Claude Code, Codex, Antigravity, "
        "Cursor, or Harbor trace paths"
    )


def _raw_codex_parent(payload: dict[str, object]) -> object:
    """Return raw `parent_thread_id` from top-level payload or nested thread_spawn."""
    if payload.get("parent_thread_id") is not None:
        return payload["parent_thread_id"]
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    return spawn.get("parent_thread_id") if isinstance(spawn, dict) else None


def _utf8_len(value: str, path: str, *, label: str) -> int:
    """Return UTF-8 byte length of *value*, rejecting lone surrogates cleanly."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise TraceLayoutError(
            f"Codex rollout {path} has invalid UTF-8 {label}"
        ) from exc


def _codex_thread_meta(lines: Iterable[str]) -> tuple[str | None, str | None]:
    """Extract `(thread_id, parent_thread_id)` from a Codex rollout's `session_meta`."""
    it = iter(lines)
    try:
        for line in it:
            try:
                line_bytes = len(line.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise TraceLayoutError(
                    "Codex rollout line contains invalid UTF-8 surrogate"
                ) from exc
            if line_bytes > MAX_CODEX_META_LINE_BYTES:
                raise TraceLayoutError(
                    "Codex rollout line exceeds metadata record size limit"
                )
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except RecursionError as exc:
                raise TraceLayoutError(
                    "Codex rollout JSON exceeds nesting limit"
                ) from exc
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("type") != "session_meta":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            thread_id = payload.get("id")
            raw_parent = _raw_codex_parent(payload)
            if raw_parent is not None and (
                not isinstance(raw_parent, str) or not raw_parent
            ):
                raise TraceLayoutError("Codex rollout has invalid parent_thread_id")
            return (
                str(thread_id) if isinstance(thread_id, str) and thread_id else None,
                raw_parent if isinstance(raw_parent, str) else None,
            )
    finally:
        close = getattr(it, "close", None)
        if callable(close):
            close()
    return None, None


def codex_thread_links(
    layout: TraceGroupLayout, open_lines: Callable[[str], Iterable[str]]
) -> dict[str, tuple[str, str | None]]:
    """Return validated `{path: (thread_id, parent_thread_id)}` links for Codex."""
    all_paths = [layout.lead_path, *layout.lane_paths]
    if len(all_paths) == 1:
        try:
            tid, _parent = _codex_thread_meta(open_lines(all_paths[0]))
        except TraceLayoutError:
            tid = None
        if tid is not None:
            try:
                if len(tid.encode("utf-8")) > MAX_CODEX_THREAD_ID_BYTES:
                    tid = None
            except UnicodeEncodeError:
                tid = None
        return {all_paths[0]: (tid or PurePosixPath(all_paths[0]).stem, None)}
    meta: dict[str, tuple[str, str | None]] = {}
    by_thread: dict[str, str] = {}
    retained_id_bytes = 0
    for path in all_paths:
        thread_id, parent_id = _codex_thread_meta(open_lines(path))
        if thread_id is None:
            raise TraceLayoutError(
                f"Codex rollout {path} is missing session_meta payload.id"
            )
        id_bytes = _utf8_len(thread_id, path, label="thread identifier")
        parent_bytes = (
            _utf8_len(parent_id, path, label="parent_thread_id")
            if parent_id is not None
            else 0
        )
        if (
            id_bytes > MAX_CODEX_THREAD_ID_BYTES
            or parent_bytes > MAX_CODEX_THREAD_ID_BYTES
        ):
            raise TraceLayoutError(
                f"Codex rollout {path} thread identifier exceeds size limit"
            )
        retained_id_bytes += id_bytes + parent_bytes
        if retained_id_bytes > MAX_CODEX_META_TOTAL_BYTES:
            raise TraceLayoutError(
                "Codex trace group metadata exceeds aggregate identifier size limit"
            )
        if thread_id in by_thread:
            raise TraceLayoutError(
                f"Codex rollouts share duplicate thread id {thread_id!r}"
            )
        meta[path] = (thread_id, parent_id)
        by_thread[thread_id] = path

    roots = [path for path, (_tid, parent) in meta.items() if parent is None]
    if len(roots) != 1:
        raise TraceLayoutError(
            "Codex trace group must have one lead rollout without parent_thread_id"
        )
    lead_path = roots[0]
    lead_thread = meta[lead_path][0]
    verified: set[str] = {lead_thread}
    for path, (thread_id, parent_id) in meta.items():
        if thread_id in verified:
            continue
        seen = {thread_id}
        cursor = parent_id
        while cursor is not None and cursor not in verified:
            if cursor in seen:
                raise TraceLayoutError(
                    f"Codex rollout {path} has a cyclic parent_thread_id chain"
                )
            if cursor not in by_thread:
                raise TraceLayoutError(
                    f"Codex rollout {path} names unknown parent_thread_id {cursor!r}"
                )
            seen.add(cursor)
            cursor = meta[by_thread[cursor]][1]
        if cursor not in verified:
            raise TraceLayoutError(
                f"Codex rollout {path} does not chain to lead thread {lead_thread!r}"
            )
        verified.update(seen)
    return meta


def validate_trace_group_links(
    layout: TraceGroupLayout, open_lines: Callable[[str], Iterable[str]]
) -> TraceGroupLayout:
    """Verify Codex multi-rollout groups chain every `parent_thread_id` to one lead."""
    if layout.source != "codex" or layout.lane_count <= 1:
        return layout
    meta = codex_thread_links(layout, open_lines)
    lead_path = next(path for path, (_tid, parent) in meta.items() if parent is None)
    all_paths = [layout.lead_path, *layout.lane_paths]
    lane_paths = tuple(sorted(p for p in all_paths if p != lead_path))
    return TraceGroupLayout(
        source=layout.source,
        lead_path=lead_path,
        lane_paths=lane_paths,
        lane_count=layout.lane_count,
        default_label=PurePosixPath(lead_path).stem,
    )
