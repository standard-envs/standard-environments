"""Persist workflow session state and project-specific settings."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_cli import _push
from ge_cli_core.claude_code_projection import TracingPeriods
from ge_cli_core.harbor.safe_read import read_confined_text
from ge_cli_core.team import linked_path


class WorkflowConfigLink(ValueError):
    """A project workflow configuration path contains a symlink."""


class WorkflowUnsupportedPlatform(ValueError):
    """The platform cannot open workflow configuration safely."""


def require_supported() -> None:
    """Refuse workflow operations when directory-relative opens are unavailable."""
    if os.open not in os.supports_dir_fd:
        raise WorkflowUnsupportedPlatform(
            "workflow tracing is not supported on Windows yet"
        )


def home() -> Path:
    """Return the user's workflow data folder."""
    return _push.config_path().parent / "workflows"


def project_root(cwd: Path) -> Path:
    """Find the Git root, or use the current directory outside Git."""
    cwd = cwd.resolve()
    return next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)


def project_config(cwd: Path) -> Path:
    """Find the closest workflow file without crossing the project's Git root."""
    cwd = cwd.resolve()
    root = project_root(cwd)
    for directory in (cwd, *cwd.parents):
        candidate = directory / ".se" / "workflow.json"
        for relative in (".se", ".se/workflow.json"):
            if linked_path(directory, relative):
                raise WorkflowConfigLink(f"{directory / relative} is a symlink")
        if candidate.is_file():
            return candidate
        if directory == root:
            break
    return root / ".se" / "workflow.json"


def project_for(config: Path) -> Path:
    """Return the absolute project directory containing a workflow file."""
    return config.parent.parent.resolve()


def connection(cwd: Path) -> tuple[Path, str]:
    """Resolve a project and workflow, preferring the environment override."""
    require_supported()
    path = project_config(cwd)
    value = (
        os.environ.get("SE_WORKFLOW_ID")
        or json.loads(read_confined_text(path, root=path.parent.parent))["workflow_id"]
    )
    if not isinstance(value, str):
        raise ValueError("workflow ID must be a string")
    return project_for(path), str(UUID(value))


def marker(project: Path) -> Path:
    """Return the per-user off marker for a project."""
    digest = hashlib.sha256(os.fsencode(str(project.resolve()))).hexdigest()
    return home() / "off" / digest


def off_periods(project: Path) -> TracingPeriods:
    """Read the private switch history, including the original plain off marker."""
    path = marker(project)
    try:
        with path.open() as stream:
            raw = stream.read().strip()
            if raw in ("", "off"):
                return TracingPeriods((os.fstat(stream.fileno()).st_mtime,))
    except FileNotFoundError:
        return TracingPeriods()
    return TracingPeriods(tuple(json.loads(raw)["boundaries"]))


def set_off(project: Path, *, off: bool) -> None:
    """Serialize changes so a repeated command cannot replace an earlier boundary."""
    import fcntl

    path = marker(project)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        periods = off_periods(project)
        if periods.off != off:
            write_state(path, {"boundaries": [*periods.boundaries, time.time()]})


def key_path(workflow_id: str) -> Path:
    """Return the private key file for a normalized workflow UUID."""
    return home() / "keys" / workflow_id


def sessions(project: Path, workflow_id: str) -> list[tuple[Path, dict[str, Any]]]:
    """Read this project's persisted sessions for the connected workflow."""
    result = []
    for path in (home() / "sessions").glob("*.json"):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (
            isinstance(state, dict)
            and state.get("project") == str(project.resolve())
            and state.get("workflow_id") == workflow_id
        ):
            result.append((path, state))
    return result


def write_state(path: Path, state: dict[str, Any]) -> None:
    """Atomically replace private state while the caller holds its lock."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
