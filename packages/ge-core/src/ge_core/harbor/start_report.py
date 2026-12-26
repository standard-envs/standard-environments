"""What a task's start did, part by part: the Docker environment writes it beside the
trial, and ingest reads it back with the declared files that never arrived."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from harbor.constants import MAIN_SERVICE_NAME
from harbor.models.task.config import TaskConfig

from ge_cli_core.harbor.safe_read import MAX_INGEST_JSON_BYTES, read_confined_bytes
from ge_core.harbor.regrade_policy import (
    CONVENTION_ROWS,
    artifact_manifests,
    copy_key,
)
from ge_core.task_tree import TaskPath

#: A one-shot deadline for the commands that only read what happened.
RECORD_TIMEOUT_SEC = 30
#: The trial payload key ingest keeps the report under.
START_REPORT_KEY = "_ge_start"

#: A part's fields a reader who did not submit the run gets; any other is emptied.
# Review finding (a task can spell out a key in its exit codes) shown invalid: they open
# no new channel. The same gate answer (`ValidityGateRead`) gives its author that run's
# `nop_reward` and `oracle_reward`, numbers the task's own verifier writes.
_FACTS = frozenset(
    {"service", "command", "state", "health", "exit_code", "up", "grader", "passed"}
)
#: Hidden, so no listing or download of trial files serves its log lines.
_PREFIX = ".ge-start-"


def report_path(trial_dir: Path, session_id: str) -> Path:
    """One environment instance's report file, named by its Harbor session: a grader
    can share the task's folders, so no folder tells them apart."""
    return trial_dir / f"{_PREFIX}{session_id.replace('/', '-')}.json"


def output_lines(chunks: Iterable[str]) -> list[str]:
    """Command output as lines, all of it."""
    # Review findings (cap the lines; cap the record at what ingest reads) shown
    # invalid: the owner ruled that a start's log is kept whole, and no recorded
    # incident asks for a cap (CLAUDE.md Code rule 12). A record past ingest's limit
    # reads as none.
    return "".join(chunks).splitlines()


def compose_containers(output: str) -> list[dict[str, Any]]:
    """The services in `compose ps --format json`: an object a line, or one array.
    Compose's warnings share the stream and are skipped."""
    found: list[dict[str, Any]] = []
    # Review finding shown invalid: `ps` JSON never spans lines. Compose prints one
    # compact array up to 2.20.3, one object a line from 2.21.0 (source read to 5.5.0).
    for line in output.splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        for row in parsed if isinstance(parsed, list) else [parsed]:
            if not isinstance(row, dict) or not row.get("Service"):
                continue
            state, health = str(row.get("State") or ""), str(row.get("Health") or "")
            code = row.get("ExitCode")
            # A one-shot service that exited 0 did its job.
            up = (state == "running" and health in ("", "healthy")) or (
                state == "exited" and code == 0
            )
            found.append(
                {
                    "service": str(row["Service"]),
                    "state": state,
                    "health": health,
                    "exit_code": code,
                    "up": up,
                    "log": [],
                }
            )
    return found


def not_started(error: BaseException) -> dict[str, Any]:
    """The one row of a start that failed with no container listed, such as a build."""
    return {
        "service": "environment",
        "state": "did not start",
        "health": "",
        "exit_code": None,
        "up": False,
        "log": output_lines([str(error) or type(error).__name__]),
    }


def _facts(row: dict[str, Any]) -> dict[str, Any]:
    """*row* with every field that is not a listed fact emptied."""
    return {
        key: value if key in _FACTS else [] if isinstance(value, list) else None
        for key, value in row.items()
    }


def facts_only(report: dict[str, Any]) -> dict[str, Any]:
    """*report* without output, errors or file names: a task's containers write them."""
    parts = {
        name: [_facts(row) for row in report[name]]
        for name in ("containers", "collectors")
    }
    startup = report["startup"] and _facts(report["startup"])
    return {**parts, "startup": startup, "missing_files": []}


def collect_hooks(task_toml: Path) -> frozenset[tuple[str, str]]:
    """The `(service, command)` of each collect hook the task declares; a file that
    cannot be read declares none."""
    try:
        config = TaskConfig.model_validate_toml(task_toml.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    verifiers = [config.verifier, *(step.verifier for step in config.steps or [])]
    return frozenset(
        (hook.service, hook.command)
        for verifier in verifiers
        for hook in verifier.collect
    )


def _json(path: TaskPath, root: TaskPath) -> Any:
    """One trial file as JSON, or None when it is absent or unreadable."""
    try:
        return json.loads(
            read_confined_bytes(path, root=root, max_bytes=MAX_INGEST_JSON_BYTES)
        )
    except (OSError, ValueError, RecursionError):
        return None


def _objects(value: Any) -> list[dict[str, Any]]:
    """The object rows of a list; an uploaded run's files can hold anything."""
    rows = value if isinstance(value, list) else []
    return [row for row in rows if isinstance(row, dict)]


def _flat(row: Any) -> bool:
    """A recorded part: plain values and lists of them. A deeper one, which only an
    upload can hold, would overflow ingest's walk."""
    return isinstance(row, dict) and not any(
        isinstance(item, (dict, list))
        for value in row.values()
        for item in (value if isinstance(value, list) else [value])
    )


def _never_made(row: dict[str, Any]) -> bool:
    """Harbor's own artifacts folder, absent: every manifest has its row."""
    service = str(row.get("service") or MAIN_SERVICE_NAME)
    folder = (service, str(row.get("source")).rstrip("/"))
    return folder in CONVENTION_ROWS and row.get("status") == "absent"


def _missing_files(trial_dir: TaskPath) -> list[str]:
    """The artifacts Harbor recorded as not collected."""
    missing: list[str] = []
    for manifest in artifact_manifests(trial_dir).values():
        latest = {
            copy_key(
                str(row.get("service") or ""),
                str(row.get("source")),
                str(row.get("destination")),
            ): row
            for row in _objects(_json(manifest, trial_dir))
        }
        missing.extend(
            str(row.get("source"))
            for row in latest.values()
            if row.get("status") in ("absent", "failed", "skipped")
            and not _never_made(row)
        )
    return list(dict.fromkeys(missing))


def read_start_report(
    agent_trial: TaskPath, grader_trial: TaskPath
) -> dict[str, Any] | None:
    """The start a trial recorded, or None without the task's own record: that of
    `<trial>__env` in the agent machine's folder. Every other record is a grader's."""
    own = f"{_PREFIX}{agent_trial.name}__env.json"
    containers: list[Any] = []
    collectors: list[Any] = []
    startup = None
    recorded = False
    for trial_dir in dict.fromkeys((agent_trial, grader_trial)):
        for path in sorted(trial_dir.glob(f"{_PREFIX}*.json")):
            part = _json(path, trial_dir)
            if not isinstance(part, dict):
                continue
            # A Batch grading machine restarts the task under its own `__env` too.
            grader = trial_dir != agent_trial or path.name != own
            recorded = recorded or not grader
            containers.extend(
                {**row, "grader": grader}
                for row in filter(_flat, _objects(part.get("containers")))
            )
            collectors.extend(filter(_flat, _objects(part.get("collectors"))))
            # Only the task's own step runs before the agents.
            if not grader and _flat(part.get("startup")):
                startup = part["startup"]
    if not recorded:
        return None
    return {
        "containers": containers,
        "startup": startup,
        "collectors": collectors,
        "missing_files": _missing_files(agent_trial),
    }
