"""Per-CLI registry rows for live workflow tracing."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ge_cli_core.claude_code_projection import (
    SessionPiece,
    TracingPeriods,
    project_claude_session,
)
from ge_cli_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    read_confined_text,
    resolve_chosen_root,
)

if TYPE_CHECKING:
    from ge_cli._workflow_batches import Destination, Session

DEFAULT_CLI = "claude-code"


class SessionLoader(Protocol):
    """Load or initialize a persisted session checkpoint for one transcript file."""

    def __call__(self, root: Path, file: Path, name: str) -> Session:
        """Return the checkpoint for *name* under confined *root* at *file*."""


class SessionProjector(Protocol):
    """Project unread bytes from one CLI's native session log into ATIF steps."""

    def __call__(
        self,
        data: bytes,
        *,
        next_step_id: int = 1,
        subagent: bool = False,
        final: bool = False,
        final_before: int | None = None,
        force: bool = False,
        periods: TracingPeriods | None = None,
        previous: int | None = None,
    ) -> SessionPiece:
        """Return steps and the consumed byte boundary for one incremental read."""


@dataclass(frozen=True, slots=True)
class AcceptedHook:
    """Validated session identity, confined transcript path, and normalized wake."""

    root: Path
    file: Path
    session_id: str
    wake: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WorkflowCli:
    """One CLI row describing the four live-capture points where CLIs differ."""

    name: str
    accept_hook: Callable[[dict[str, Any]], AcceptedHook | None]
    read_group: Callable[
        [Session, Destination, SessionLoader], list[tuple[Session, bytes]]
    ]
    project_session: SessionProjector


def _claude_accept_hook(event: dict[str, Any]) -> AcceptedHook | None:
    """Validate a Claude Code hook payload and confine its lead transcript path."""
    kind = event.get("hook_event_name")
    name = event.get("session_id")
    raw_path = event.get("transcript_path")
    if not (
        isinstance(kind, str)
        and isinstance(name, str)
        and name
        and isinstance(raw_path, str)
    ):
        return None
    chosen = Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    ).absolute()
    root = resolve_chosen_root(chosen)
    path = Path(raw_path)
    try:
        relative = path.relative_to(chosen / "projects")
    except ValueError:
        try:
            relative = path.relative_to(root / "projects")
        except ValueError:
            return None
    resolved = root / "projects" / relative
    if (
        len(relative.parts) != 2
        or ".." in relative.parts
        or resolved.name != f"{name}.jsonl"
    ):
        return None
    return AcceptedHook(
        root=root,
        file=resolved,
        session_id=name,
        wake={
            "kind": kind,
            "resume": event.get("source") == "resume",
            "agent": event.get("agent_id"),
        },
    )


def _claude_calls(data: bytes) -> set[str]:
    """Index spawners even when their tool call still awaits a result."""
    calls: set[str] = set()
    for line in data.splitlines():
        if b'"tool_use"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "assistant":
            continue
        message = event.get("message")
        if not isinstance(message, dict) or not isinstance(
            message.get("content"), list
        ):
            continue
        for block in message["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") in ("Agent", "Task")
                and isinstance(block.get("id"), str)
            ):
                calls.add(block["id"])
    return calls


def _claude_parent(session: Session, calls: dict[str, str]) -> str | None:
    """Link a sidechain to its spawner even when their files are siblings."""
    try:
        meta = json.loads(
            read_confined_text(
                session.file.with_suffix(".meta.json"), root=session.root
            )
        )
        return calls[meta["toolUseId"]]
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _claude_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Collect unread bytes from the lead and both Claude subagent layouts."""
    del target
    folder = lead.file.with_suffix("") / "subagents"
    files = {lead.row["session"]: lead}
    for pattern in ("agent-*.jsonl", "workflows/wf_*/agent-*.jsonl"):
        for path in folder.glob(pattern):
            name = path.stem.removeprefix("agent-")
            if name and name not in files:
                files[name] = load_session(lead.root, path, name)

    group: list[tuple[Session, bytes]] = []
    calls: dict[str, str] = {}
    for name, session in files.items():
        try:
            data = session.read()
        except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
            if session is lead:
                raise
            continue
        group.append((session, data))
        spawned = set(session.row.get("spawned", [])) | _claude_calls(data)
        if spawned:
            session.row["spawned"] = sorted(spawned)
            calls.update(dict.fromkeys(spawned, name))

    resolved = group[:1]
    for child, data in group[1:]:
        if not child.started:
            parent = _claude_parent(child, calls)
            if parent is None:
                if (
                    not lead.row.get("ending")
                    and child.row["session"] not in lead.row["stopped"]
                ):
                    continue
                parent = lead.row["session"]
            child.row["parent_session"] = parent
        resolved.append((child, data))
    return resolved


CLAUDE_CODE = WorkflowCli(
    name=DEFAULT_CLI,
    accept_hook=_claude_accept_hook,
    read_group=_claude_read_group,
    project_session=project_claude_session,
)

WORKFLOW_CLIS: dict[str, WorkflowCli] = {CLAUDE_CODE.name: CLAUDE_CODE}
