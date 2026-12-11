"""Discover explicit native trace groups using the server's layout contract."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

from ge_cli_core.trace_layout import (
    MAX_CODEX_META_LINE_BYTES,
    MAX_CODEX_THREAD_ID_BYTES,
    TraceLayoutError,
    codex_thread_meta,
    validate_trace_group_links,
    validate_trace_group_paths,
)


def _checked(path: Path) -> Path:
    """Make a path absolute without accepting traversal or any symlink component."""
    path = path.expanduser()
    if ".." in path.parts:
        raise TraceLayoutError("Trace paths cannot contain traversal")
    path = path.absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise TraceLayoutError("Trace paths cannot contain symlinks")
    if not path.exists():
        raise TraceLayoutError("Trace path does not exist")
    return path


def _lines(path: Path) -> Iterator[str]:
    """Stream bounded UTF-8 records without retaining transcript content."""
    with path.open("rb") as stream:
        while line := stream.readline(MAX_CODEX_META_LINE_BYTES + 1):
            if len(line) > MAX_CODEX_META_LINE_BYTES:
                raise TraceLayoutError("Codex metadata line exceeds size limit")
            yield line.decode("utf-8")


def _files(path: Path) -> list[Path]:
    """List all regular files in an explicit directory, failing on unsafe entries."""
    found: list[Path] = []
    for parent, directories, files in os.walk(path, onerror=_walk_error):
        for name in sorted(directories + files):
            child = _checked(Path(parent) / name)
            if child.is_file():
                found.append(child)
            elif not child.is_dir():
                raise TraceLayoutError("Trace directory contains a nonregular file")
    if not found:
        raise TraceLayoutError("Trace directory contains no files")
    return sorted(found)


def _walk_error(error: OSError) -> None:
    """Propagate directory traversal errors instead of silently omitting files."""
    raise error


def _canonical(path: Path) -> tuple[str, str]:
    """Find the longest server-recognized relative suffix of a native file path."""
    for index, part in enumerate(path.parts):
        if part in {"sessions", "brain", "projects"}:
            candidate = Path(*path.parts[index:]).as_posix()
            try:
                layout = validate_trace_group_paths([candidate])
            except TraceLayoutError:
                continue
            return candidate, layout.source
    candidate = path.name
    if path.parent.name == "subagents":
        candidate = "/".join(path.parts[-3:])
        lead = f"{path.parent.parent.name}.jsonl"
        validate_trace_group_paths([lead, candidate])
        return candidate, "claude-code"
    if path.name == "trajectory.json":
        # Harbor writes <job>/<trial>/agent/trajectory.json, or a step's
        # <trial>/steps/<step>/agent/trajectory.json; the trial is above both.
        trial = path.parts[-2]
        above = path.parent.parent
        if path.parent.name == "agent" and above.name:
            trial = above.name
            if above.parent.name == "steps":
                trial = above.parent.parent.name
        candidate = f"{trial}/{path.name}"
    layout = validate_trace_group_paths([candidate])
    # Review finding shown invalid: projects alone is a valid Claude native path.
    # Cursor fallback is rejected only when the agent-transcripts component occurs.
    if layout.source == "claude-code" and {
        "sessions",
        "brain",
        "agent-transcripts",
    }.intersection(path.parts):
        raise TraceLayoutError("Malformed native trace path")
    return candidate, layout.source


def _validate(group: dict[str, Path]) -> dict[str, Path]:
    """Check readability and shared path/link validation, then put the lead first."""
    layout = validate_trace_group_paths(list(group))
    for path in group.values():
        if not path.is_file():
            raise TraceLayoutError("Trace input must be a regular file")
        with path.open("rb"):
            pass
    try:
        layout = validate_trace_group_links(layout, lambda name: _lines(group[name]))
    except TraceLayoutError:
        raise TraceLayoutError("Invalid Codex trace group links") from None
    return {name: group[name] for name in (layout.lead_path, *layout.lane_paths)}


def _codex_rollouts(root: Path) -> Iterator[Path]:
    """Discover regular native rollout files without following unrelated links."""
    for parent, _directories, names in os.walk(root, onerror=_walk_error):
        for name in sorted(names):
            file = Path(parent) / name
            if file.suffix == ".jsonl" and not file.is_symlink() and file.is_file():
                yield _checked(file)


def _codex(path: Path, canonical: str) -> dict[str, Path]:
    """Resolve one rollout's ancestors and descendants within its sessions tree."""
    root = path.parents[len(Path(canonical).parts) - 2]
    metadata: dict[str, list[tuple[Path, str | None]]] = {}
    invalid_parents: set[str] = set()
    selected: str | None = None
    standalone = False
    # Finding (scan bounds): identifying all linked threads needs the sessions index.
    # The shared parser stops at session_meta and bounds records; no measured I/O cap.
    for candidate in _codex_rollouts(root):
        name = candidate.relative_to(root.parent).as_posix()
        try:
            validate_trace_group_paths([name])
            thread, parent = codex_thread_meta(_lines(candidate))
        except (TraceLayoutError, UnicodeError, OSError):
            if candidate == path:
                raise TraceLayoutError(
                    "Invalid selected Codex session metadata"
                ) from None
            continue
        try:
            oversized = any(
                len(value.encode()) > MAX_CODEX_THREAD_ID_BYTES
                for value in (thread or "", parent or "")
            )
        except UnicodeError:
            oversized = True
        if not thread or oversized:
            if candidate == path:
                if thread is not None or parent is not None:
                    raise TraceLayoutError("Invalid selected Codex session metadata")
                standalone = True
            if parent:
                invalid_parents.add(parent)
            continue
        metadata.setdefault(thread, []).append((candidate, parent))
        if candidate == path:
            selected = thread

    def one(thread: str) -> tuple[Path, str | None]:
        """Resolve a thread only when it names one unambiguous rollout."""
        rows = metadata.get(thread, [])
        if len(rows) != 1:
            raise TraceLayoutError("Missing or duplicate Codex session identifier")
        return rows[0]

    if selected is None:
        if (
            standalone
            and path.stem not in invalid_parents
            and not any(
                parent == path.stem for rows in metadata.values() for _, parent in rows
            )
        ):
            return _validate({canonical: path})
        raise TraceLayoutError("Invalid selected Codex session metadata")
    seen: set[str] = set()
    while (parent := one(selected)[1]) is not None:
        if selected in seen:
            raise TraceLayoutError("Invalid Codex session ancestry")
        seen.add(selected)
        selected = parent
    connected = {selected}
    pending = [selected]
    children: dict[str, list[str]] = {}
    for thread, rows in metadata.items():
        for _, parent in rows:
            if parent is not None:
                children.setdefault(parent, []).append(thread)
    while pending:
        thread = pending.pop()
        if thread in invalid_parents:
            raise TraceLayoutError("Invalid metadata in connected Codex session")
        for child in children.get(thread, []):
            one(child)
            if child in connected:
                raise TraceLayoutError("Invalid Codex session ancestry")
            connected.add(child)
            pending.append(child)
    return _validate(
        {
            file.relative_to(root.parent).as_posix(): file
            for file, _ in sorted(one(thread) for thread in connected)
        }
    )


def _group(path: Path) -> dict[str, Path]:
    """Expand a native file only to the group linked by its path or metadata."""
    canonical, source = _canonical(path)
    if source == "codex":
        return _codex(path, canonical)
    if source != "claude-code":
        return _validate({canonical: path})
    if path.parent.name == "subagents":
        path = _checked(path.parent.parent.parent / f"{path.parent.parent.name}.jsonl")
    group = {path.name: path}
    lanes = path.parent / path.stem / "subagents"
    if lanes.exists():
        for lane in sorted(_checked(lanes).iterdir()):
            if lane.suffix == ".jsonl":
                group[lane.relative_to(path.parent).as_posix()] = _checked(lane)
    return _validate(group)


def _claude_sidecar(file: Path) -> bool:
    """Recognize auxiliary files only beneath an existing Claude session lead."""
    for parent in file.parents:
        if parent.name == "tool-results" or (
            parent == file.parent
            and parent.name == "subagents"
            and file.name.endswith(".meta.json")
        ):
            session = parent.parent
            lead = session.parent / f"{session.name}.jsonl"
            if lead.is_file() and not lead.is_symlink():
                return True
    return False


def discover_groups(paths: list[Path]) -> list[dict[str, Path]]:
    """Discover explicit groups, rejecting ambiguous directories and unsafe paths."""
    groups: list[dict[str, Path]] = []
    antigravity: dict[str, Path] | None = None
    discovered: dict[Path, dict[str, Path]] = {}

    def group_for(file: Path) -> dict[str, Path]:
        """Reuse expanded groups when another supplied path names the same lane tree."""
        if file not in discovered:
            group = _group(file)
            discovered.update((local, group) for local in group.values())
        return discovered[file]

    try:
        for raw in paths:
            path = _checked(raw)
            if path.is_dir():
                files = [file for file in _files(path) if not _claude_sidecar(file)]
                if not files:
                    raise TraceLayoutError("Trace directory contains no transcripts")
                group = group_for(files[0])
                for file in files[1:]:
                    if group_for(file) != group:
                        raise TraceLayoutError(
                            "Trace directory must contain exactly one group"
                        )
            elif path.is_file():
                group = group_for(path)
            else:
                raise TraceLayoutError("Trace path must be a regular file or directory")
            source = validate_trace_group_paths(list(group)).source
            if source == "antigravity":
                if antigravity is None:
                    antigravity = {}
                    groups.append(antigravity)
                for name, local in group.items():
                    if name in antigravity and antigravity[name] != local:
                        raise TraceLayoutError("Antigravity conversation paths collide")
                    antigravity[name] = local
                _validate(antigravity)
            elif group not in groups:
                groups.append(group)
    except (OSError, UnicodeError):
        raise TraceLayoutError("Cannot read trace input") from None
    return groups
