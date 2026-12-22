"""Persist workflow session state and project-specific settings."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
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


def connection(cwd: Path, *, override: bool = True) -> tuple[Path, str]:
    """Resolve a project and workflow; *override* prefers the environment's ID."""
    require_supported()
    path = project_config(cwd)
    value = (override and os.environ.get("SE_WORKFLOW_ID")) or json.loads(
        read_confined_text(path, root=path.parent.parent)
    )["workflow_id"]
    if not isinstance(value, str):
        raise ValueError("workflow ID must be a string")
    return project_for(path), str(UUID(value))


def marker(project: Path) -> Path:
    """Return the per-user off marker for a project."""
    digest = hashlib.sha256(os.fsencode(str(project.resolve()))).hexdigest()
    return home() / "off" / digest


def run_name() -> str:
    """Treat an empty run override like an unset one on both routes."""
    return os.environ.get("SE_WORKFLOW_RUN", "").strip()


def lane_name() -> str:
    """Strip lane overrides before selecting the default lane."""
    return os.environ.get("SE_WORKFLOW_LANE", "").strip()


# A finite JSON boundary earlier than any representable transcript timestamp.
_ALL_PAST = -sys.float_info.max
HISTORY_REPAIR = (
    "Invalid tracing history. Run se workflow off, then se workflow connect."
)


def off_periods(project: Path) -> TracingPeriods:
    """Read ordered switch times or disable tracing until the history is repaired."""
    path = marker(project)
    try:
        with path.open() as stream:
            raw = stream.read().strip()
            if raw == "off":
                return TracingPeriods((os.fstat(stream.fileno()).st_mtime,))
        values = json.loads(raw)["boundaries"]
        if (
            isinstance(values, list)
            and values
            and all(type(v) in (int, float) and math.isfinite(v) for v in values)
            and all(a <= b for a, b in pairwise(values))
        ):
            return TracingPeriods(tuple(values))
    except FileNotFoundError:
        return TracingPeriods()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        pass
    return TracingPeriods((_ALL_PAST,), damaged=True)


@contextmanager
def tracing_switch(project: Path, *, off: bool) -> Iterator[None]:
    """Validate before changing the connection, then switch after a successful write."""
    import fcntl

    path = marker(project)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        periods = off_periods(project)
        if periods.damaged and not off:
            raise _push.PushRefused(HISTORY_REPAIR)
        yield
        times = periods.boundaries
        now = time.time()
        if periods.damaged or (times and now < times[-1]):
            # Keep the latest known time through a second switch on the slower clock.
            until = max(now, times[-1])
            times = (_ALL_PAST, until, until) if off else (_ALL_PAST, until)
        elif periods.off != off:
            times = (*times, now)
        else:
            return
        write_state(path, {"boundaries": times})


def reset_time(periods: TracingPeriods) -> float | None:
    """Return the end of a discarded history, if there was one."""
    times = periods.boundaries
    return times[1] if len(times) > 1 and times[0] == _ALL_PAST else None


def key_path(workflow_id: str) -> Path:
    """Return the private key file for a normalized workflow UUID."""
    return home() / "keys" / workflow_id


_INVALID_ADDRESS = "invalid API address"


def _workflow_base_url(value: object) -> str:
    """Require text without query or fragment delimiters and trim trailing slashes."""
    if not isinstance(value, str) or "?" in value or "#" in value:
        raise _push.PushRefused(_INVALID_ADDRESS)
    return value.rstrip("/")


def display_address(base_url: object) -> str:
    """Show the API host, port and path without userinfo."""
    try:
        parts = urlsplit(_workflow_base_url(base_url))
    except (_push.PushRefused, ValueError):
        return _INVALID_ADDRESS
    if not parts.hostname:
        return _INVALID_ADDRESS
    return parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()


def workflow_url(base_url: object, workflow_id: str) -> str:
    """Validate *base_url* and return the workflow endpoint URL."""
    address = _workflow_base_url(base_url)
    try:
        _push.check_url(address)
    except _push.PushRefused as exc:
        message = str(exc).replace(address, display_address(address), 1)
        raise _push.PushRefused(message) from exc
    except ValueError as exc:
        raise _push.PushRefused(_INVALID_ADDRESS) from exc
    return f"{address}/workflows/{workflow_id}"


def workflow_headers(key: str) -> dict[str, str]:
    """Return the bearer authorization header for a workflow API key."""
    return {"Authorization": f"Bearer {key}"}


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
    replace_file(path, json.dumps(state))


def replace_file(path: Path, content: str, *, mode: int = 0o600) -> None:
    """Replace a file whole, through a temporary name nothing else can have."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
