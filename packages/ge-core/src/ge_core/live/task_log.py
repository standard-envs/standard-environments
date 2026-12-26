"""The one log a task names for its live view: `[metadata.ge] live_log` (ADR-0097)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = ["LOG_FILE_NAME", "TASK_LIVE_LOG_KEY", "read_task_live_log", "task_live_log"]

#: The `[metadata.ge]` key; absent, a run shows its agent's own output live.
TASK_LIVE_LOG_KEY = "live_log"
#: A plain file name: no folder, no leading dot, nothing a path could climb with.
LOG_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*")
#: A folder in the trial's own folder and a file in it; the grader's has its own rules.
_LIVE_LOG = re.compile(rf"(?!verifier/){LOG_FILE_NAME.pattern}/{LOG_FILE_NAME.pattern}")


def task_live_log(raw: Mapping[str, Any]) -> str | None:
    """The file a parsed task.toml names, as `folder/file` in the trial's own folder
    (`agent/` is `/logs/agent`), or None; any other value names nothing."""
    table: Any = raw
    for key in ("metadata", "ge"):
        table = table.get(key) if isinstance(table, Mapping) else None
    path = table.get(TASK_LIVE_LOG_KEY) if isinstance(table, Mapping) else None
    return path if isinstance(path, str) and _LIVE_LOG.fullmatch(path) else None


def read_task_live_log(task_dir: Path | None) -> str | None:
    """`task_live_log` of the task folder a trial runs; an absent or unreadable
    task.toml names nothing."""
    if task_dir is None:
        return None
    try:
        raw = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return task_live_log(raw)
