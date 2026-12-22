"""Per-CLI registry rows for live workflow tracing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import site
import sys
import time
from bisect import bisect_right
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from ge_cli_core.antigravity_session import (
    project_antigravity_session,
    reset_antigravity_saved,
)
from ge_cli_core.claude_code_projection import (
    SessionPiece,
    TracingPeriods,
    project_claude_session,
)
from ge_cli_core.codex_session import project_codex_session
from ge_cli_core.grok_session import (
    GrokToolResult,
    GrokTurnEntry,
    extract_grok_call_ids,
    format_grok_tool_result,
    project_grok_session,
)
from ge_cli_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    open_confined_bytes,
    read_confined_text,
    resolve_chosen_root,
)
from ge_cli_core.pi_session import project_pi_session
from ge_cli_core.trace_layout import _raw_codex_parent

if TYPE_CHECKING:
    from ge_cli._workflow_batches import Destination, Session
    from ge_cli_core.scrubber import Scrubber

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
        carried: dict[str, Any] | None = None,
    ) -> SessionPiece:
        """Return steps and the consumed byte boundary for one incremental read."""


@dataclass(frozen=True, slots=True)
class AcceptedHook:
    """Validated session identity, confined transcript path, and normalized wake.
    `file` is the root itself when the event does not name the lead's own log."""

    root: Path
    file: Path
    session_id: str
    wake: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WorkflowCli:
    """One CLI row describing the live-capture points where CLIs differ."""

    name: str
    accept_hook: Callable[[dict[str, Any]], AcceptedHook | None]
    read_group: Callable[
        [Session, Destination, SessionLoader], list[tuple[Session, bytes]]
    ]
    project_session: SessionProjector
    #: Returns the user's hook file and its new content, for `connect --cli`.
    add_hooks: Callable[[], tuple[Path, str]] | None = None
    approval: str = ""
    note_wake: Callable[[Session, dict[str, Any]], None] | None = None
    prepare_read: Callable[[Session, Session, Destination, bytes], bytes] | None = None
    record_hook: Callable[[Session, dict[str, Any], Scrubber], None] | None = None
    record_off_hook: Callable[[Session, AcceptedHook], None] | None = None
    project_stateful: (
        Callable[[Session, bytes, dict[str, Any]], SessionPiece] | None
    ) = None
    reset_saved: Callable[[dict[str, Any], bool], dict[str, Any]] | None = None
    on_confirmed: Callable[[Session, list[dict[str, Any]], bytes], None] | None = None
    on_ended: Callable[[Session], None] | None = None


#: Our own package, without Python settings (`-E`) or the folder a hook runs in (`-P`):
#: a project can have either load its files outside the CLI's sandbox.
_RUN = ["-PE", "-m", "ge_cli", "workflow", "hook"]


def hook_command(cli: str) -> str:
    """The command a CLI runs at each event: this Python, package and user folder."""
    # Review #4352 (5017042063, 5018185236, 5019687672): an installation the project can
    # change, or LD_PRELOAD, can still run its code. The README names the first, and the
    # loader acts before the shell reads this command. Refusing either is a new check,
    # which Code rule 14 reserves for the principal.
    base = shlex.quote(str(Path(site.getuserbase()).absolute()))
    # Python still reads PYTHONUSERBASE under `-E`, so this setting does count
    # (review #4352, 5020178328 and 5020703555).
    return f"PYTHONUSERBASE={base} {shlex.join([sys.executable, *_RUN, cli])}"


def is_hook_command(command: Any, cli: str) -> bool:
    """Whether *command* is one `hook_command` wrote, from any installation."""
    try:
        base, _, *arguments = shlex.split(command)
    except (AttributeError, TypeError, ValueError):
        return False
    return base.startswith("PYTHONUSERBASE=") and arguments == [*_RUN, cli]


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
    calls = event.get("tool_calls")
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
            # PostToolBatch lists a finished reply's calls; their text stays out.
            "calls": [
                call["tool_use_id"]
                for call in (calls if isinstance(calls, list) else ())
                if isinstance(call, dict) and isinstance(call.get("tool_use_id"), str)
            ],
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


def _claude_own_call(session: Session) -> str | None:
    """The call that started a sidechain, from the file beside its log."""
    try:
        meta = json.loads(
            read_confined_text(
                session.file.with_suffix(".meta.json"), root=session.root
            )
        )
        call = meta["toolUseId"]
    except (OSError, KeyError, ValueError, TypeError):
        return None
    return call if isinstance(call, str) else None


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
    own: dict[str, str | None] = {}
    for name, session in files.items():
        try:
            data = session.read()
        except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
            if session is lead:
                raise
            continue
        group.append((session, data))
        spawned = set(session.row.get("spawned", [])) | _claude_calls(data)
        if session is not lead:
            # A fork's log opens with a copy of the call that started it.
            own[name] = _claude_own_call(session)
            spawned.discard(own[name] or "")
        if spawned:
            session.row["spawned"] = sorted(spawned)
            calls.update(dict.fromkeys(spawned, name))

    resolved = group[:1]
    for child, data in group[1:]:
        if not child.started:
            parent = calls.get(own[child.row["session"]] or "")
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


#: Seconds Codex waits for each hook. The two with a number get one unless told, and
#: at most three.
_CODEX_HOOKS: dict[str, int | None] = {
    "SessionStart": None,
    "UserPromptSubmit": None,
    "PostToolUse": None,
    "PostModelRequest": None,
    "Stop": None,
    "Interrupt": 3,
    "SubagentStart": None,
    "SubagentStop": None,
    "SessionEnd": 3,
}
#: A rewind keeps the session's id and adds the new file's own after an underscore.
_CODEX_LOG = re.compile(r"rollout-.{19}-([^_]+)(?:_[^_]+)?\.jsonl")


def _codex_home() -> Path:
    """The Codex folder as the user spells it."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").absolute()


def _codex_log(raw: str, name: str, homes: tuple[Path, Path]) -> str | None:
    """The path of *name*'s own log inside either spelling of the Codex home."""
    path = Path(raw)
    for home in homes:
        if path.is_relative_to(home / "sessions"):
            named = _CODEX_LOG.fullmatch(path.name)
            if named and named[1] == name:
                return path.relative_to(home).as_posix()
    return None


def _codex_accept_hook(event: dict[str, Any]) -> AcceptedHook | None:
    """Validate a Codex payload. A child's event names the lead as its session, and
    its own log, except at its stop, where that log has a field of its own."""
    kind, name = event.get("hook_event_name"), event.get("session_id")
    agent = event.get("agent_id")
    if not (isinstance(kind, str) and isinstance(name, str) and name):
        return None
    subject = agent if isinstance(agent, str) and agent else name
    stop = kind == "SubagentStop"
    raw = event.get("agent_transcript_path" if stop else "transcript_path")
    chosen = _codex_home()
    root = resolve_chosen_root(chosen)
    files: dict[str, str] = {}
    if raw is not None:
        log = isinstance(raw, str) and _codex_log(raw, subject, (chosen, root))
        if not log:
            return None
        files[subject] = log
    return AcceptedHook(
        root=root,
        file=root / files.get(name, ""),
        session_id=name,
        wake={
            # Only a child's stop may act on the lead's lifecycle.
            "kind": kind if subject == name or stop else "SubagentActivity",
            "resume": event.get("source") == "resume",
            "agent": agent,
            "files": files,
        },
    )


def _codex_parent(data: bytes) -> str | None:
    """The parent a child's log names, "" for none, or None before its first line."""
    line, newline, _ = data.partition(b"\n")
    if not newline:
        return None
    try:
        parent = _raw_codex_parent(json.loads(line)["payload"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""
    return parent if isinstance(parent, str) else ""


def _codex_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Collect unread bytes from each log a hook has named for this lead. A rewind
    starts another file of later records, read as the rest of the same log."""
    del target
    group: list[tuple[Session, bytes]] = []
    for name, logs in lead.row.get("files", {}).items():
        child = name != lead.row["session"]
        *earlier, file = (lead.root / log for log in logs)
        session = load_session(lead.root, file, name) if child else lead
        session.file, session.earlier = file, tuple(earlier)
        try:
            data = session.read()
        except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
            continue
        if child and "parent_session" not in session.row:
            # Only the log's first line names it, and later reads start further on.
            parent = _codex_parent(data)
            if parent is None:
                continue
            session.row["parent_session"] = parent or lead.row["session"]
        group.append((session, data))
    return group


def _merge_command_hooks(
    path: Path,
    command: str,
    events: dict[str, int | None],
    label: str,
    *,
    commands: dict[str, str] | None = None,
) -> tuple[Path, str]:
    """Append our command handler after existing entries without touching other keys."""
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        settings = {}
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON") from exc
    hooks = settings.setdefault("hooks", {}) if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} does not hold {label} hooks")
    for event, timeout in events.items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"{path} does not hold a list for {event}")
        event_command = (commands or {}).get(event, command)
        handler: dict[str, Any] = {"type": "command", "command": event_command}
        if timeout is not None:
            handler["timeout"] = timeout
        if not any(
            isinstance(group, dict)
            and isinstance(group.get("hooks"), list)
            and any(
                isinstance(hook, dict) and hook.get("command") == event_command
                for hook in group["hooks"]
            )
            for group in groups
        ):
            groups.append({"hooks": [handler]})
    return path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def _codex_add_hooks() -> tuple[Path, str]:
    """Add our handler after the user's own, or update ours in its place: Codex ties
    approval to list position."""
    path, command = _codex_home() / "hooks.json", hook_command("codex")
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        settings = {}
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON") from exc
    hooks = settings.setdefault("hooks", {}) if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} does not hold Codex hooks")
    for event, timeout in _CODEX_HOOKS.items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"{path} does not hold a list for {event}")
        ours = [
            (group["hooks"], hook)
            for group in groups
            if isinstance(group, dict) and isinstance(group.get("hooks"), list)
            for hook in group["hooks"]
            if isinstance(hook, dict) and is_hook_command(hook.get("command"), "codex")
        ]
        if ours:
            ours[0][1]["command"] = command
            for hooks_of_group, extra in ours[1:]:
                hooks_of_group.remove(extra)
            continue
        handler: dict[str, Any] = {"type": "command", "command": command}
        if timeout is not None:
            handler["timeout"] = timeout
        groups.append({"hooks": [handler]})
    return path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


CODEX = WorkflowCli(
    name="codex",
    accept_hook=_codex_accept_hook,
    read_group=_codex_read_group,
    project_session=project_codex_session,
    add_hooks=_codex_add_hooks,
    approval=(
        "Codex sends nothing until you approve the hooks: open Codex in this project "
        "and, when it asks or under /hooks, trust each one that ends "
        "in `workflow hook codex`."
    ),
)


def _antigravity_accept_hook(event: dict[str, Any]) -> AcceptedHook | None:
    """Use the hook's own transcript and the top-level conversation it names."""
    kind, name, root_name = (
        event.get(key)
        for key in ("hookEventName", "conversationId", "rootConversationId")
    )
    raw = event.get("transcriptPath")
    if not (
        isinstance(kind, str)
        and kind
        and isinstance(name, str)
        and name
        and isinstance(root_name, str)
        and root_name
        and isinstance(raw, str)
        and raw
    ):
        return None
    if any(
        Path(value).name != value or value in (".", "..") for value in (name, root_name)
    ):
        return None
    chosen = (Path.home() / ".gemini" / "antigravity-cli").absolute()
    root = resolve_chosen_root(chosen)
    path = Path(raw)
    relative = Path("brain") / name / ".system_generated/logs/transcript_full.jsonl"
    if ".." in relative.parts or path not in (chosen / relative, root / relative):
        return None
    idle = kind == "Stop" and event.get("fullyIdle") is True
    boundary = None
    if idle:
        try:
            with open_confined_bytes(root / relative, root=root) as stream:
                boundary = stream.seek(0, os.SEEK_END)
        except (OSError, ConfinedReadRefusedError):
            pass
    return AcceptedHook(
        root=root,
        file=root / relative if name == root_name else root,
        session_id=root_name,
        wake={
            "kind": "AntigravityActivity",
            "resume": False,
            "agent": name,
            "files": {name: relative.as_posix()},
            "idle": idle,
            "idle_boundary": boundary,
        },
    )


def _antigravity_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Read only conversation logs that an Antigravity hook explicitly named."""
    del target
    group: list[tuple[Session, bytes]] = []
    for name, logs in lead.row.get("files", {}).items():
        path = lead.root / logs[-1]
        session = (
            lead if name == lead.row["session"] else load_session(lead.root, path, name)
        )
        session.file = path
        if session is not lead and not session.started:
            session.row["parent_session"] = lead.row["session"]
        try:
            group.append((session, session.read()))
        except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
            continue
    return group


def _antigravity_add_hooks() -> tuple[Path, str]:
    """Append our named hook without replacing any existing user hooks."""
    path = Path.home() / ".gemini/config/hooks.json"
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        settings = {}
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON") from exc
    if not isinstance(settings, dict):
        raise ValueError(f"{path} does not hold Antigravity hooks")
    hook = settings.setdefault("standardenvs-workflow", {"enabled": True})
    if not isinstance(hook, dict):
        raise ValueError(f"{path} does not hold our Antigravity hook")
    for event in ("PostInvocation", "PostToolUse", "Stop"):
        entries = hook.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"{path} does not hold a list for {event}")
        command = hook_command("antigravity")
        if event == "PostToolUse":
            ours = [
                (entry["hooks"], item)
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
                for item in entry["hooks"]
                if isinstance(item, dict)
                and is_hook_command(item.get("command"), "antigravity")
            ]
            handler: dict[str, Any] = {
                "matcher": ".*",
                "hooks": [{"type": "command", "command": command}],
            }
        else:
            ours = [
                (entries, item)
                for item in entries
                if isinstance(item, dict)
                and is_hook_command(item.get("command"), "antigravity")
            ]
            handler = {"command": command}
        if ours:
            ours[0][1]["command"] = command
            for container, extra in ours[1:]:
                container.remove(extra)
        else:
            entries.append(handler)
    return path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def _antigravity_note_wake(lead: Session, event: dict[str, Any]) -> None:
    """Save the subject, generation and byte boundary of an idle Stop."""
    subject, generation, boundary = (
        event.get(key) for key in ("agent", "generation", "idle_boundary")
    )
    if (
        event.get("idle")
        and isinstance(subject, str)
        and type(generation) is int
        and type(boundary) is int
    ):
        stops = lead.row.setdefault("antigravity_idle", {}).setdefault(subject, [])
        marker = {"generation": generation, "boundary": boundary}
        if marker not in stops:
            stops.append(marker)


def _antigravity_record_off(lead: Session, accepted: AcceptedHook) -> None:
    """Save only an idle wake while off, without reading or sending its text."""
    from ge_cli import _workflow_state as state

    if not accepted.wake.get("idle"):
        return
    folder = lead.path.with_suffix("")
    path = folder / f"{time.time_ns()}-{uuid4()}.wake"
    state.write_state(path, accepted.wake)


def _antigravity_prepare_read(
    lead: Session, session: Session, target: Destination, data: bytes
) -> bytes:
    """Move idle boundaries to the subject before its receipt can advance."""
    del target
    pending = lead.row.get("antigravity_idle", {})
    markers = pending.get(session.row["session"], [])
    if markers:
        saved = session.row.get("saved", {}).copy()
        stops = saved.get("idle_stops", [])
        known = {
            (item["boundary"], item["generation"])
            for item in (*stops, *saved.get("idle_history", []))
        }
        added = [
            stop
            for stop in markers
            if (stop["boundary"], stop["generation"]) not in known
        ]
        if added:
            saved["idle_stops"] = stops + added
            session.save(saved=saved)
        pending.pop(session.row["session"])
        lead.save(antigravity_idle=pending)
    return data


def _antigravity_project(
    session: Session, data: bytes, options: dict[str, Any]
) -> SessionPiece:
    """Project using the last acknowledged privacy state and idle boundaries."""
    saved = session.row.get("saved", {})
    return project_antigravity_session(
        data,
        privacy=saved.get("privacy"),
        idle_stops=saved.get("idle_stops"),
        idle_history=saved.get("idle_history"),
        start_offset=session.row["offset"],
        **options,
    )


ANTIGRAVITY = WorkflowCli(
    name="antigravity",
    accept_hook=_antigravity_accept_hook,
    read_group=_antigravity_read_group,
    project_session=project_antigravity_session,
    add_hooks=_antigravity_add_hooks,
    approval="Trust the workspace in Antigravity to allow the workflow hooks to run.",
    note_wake=_antigravity_note_wake,
    prepare_read=_antigravity_prepare_read,
    record_off_hook=_antigravity_record_off,
    project_stateful=_antigravity_project,
    reset_saved=reset_antigravity_saved,
)

_PI_EXTENSION_MARKER = "// Managed by se workflow connect --cli pi."
_PI_EXTENSION = """import { spawn } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

type SessionContext = {
  cwd: string;
  sessionManager: {
    getSessionFile(): string | undefined;
    getSessionId(): string;
  };
};

function send(event: string, reason: string | undefined, ctx: SessionContext): void {
  const file = ctx.sessionManager.getSessionFile();
  if (!file) return;
  if (typeof ctx.cwd !== "string" || !ctx.cwd) return;
  const payload: {
    event: string;
    session_id: string;
    session_file: string;
    reason?: string;
  } = {
    event,
    session_id: ctx.sessionManager.getSessionId(),
    session_file: file,
  };
  if (typeof reason === "string") payload.reason = reason;
  try {
    const child = spawn(__PI_COMMAND__, {
      cwd: ctx.cwd,
      shell: true,
      detached: true,
      stdio: ["pipe", "ignore", "ignore"],
    });
    child.on("error", () => {});
    if (child.stdin) {
      child.stdin.on("error", () => {});
      child.stdin.end(JSON.stringify(payload));
    }
    child.unref();
  } catch {
    // A missing se command must never break the session.
  }
}

export default function seWorkflow(pi: ExtensionAPI): void {
  pi.on("session_start", (event, ctx) => send("session_start", event.reason, ctx));
  pi.on("turn_end", (_event, ctx) => send("turn_end", undefined, ctx));
  pi.on("session_shutdown", (event, ctx) =>
    send("session_shutdown", event.reason, ctx),
  );
}
"""


def _pi_expand_tilde(raw: str) -> Path:
    """Expand only '~' and '~/' as Pi's normalizePath does, before resolving."""
    if raw == "~":
        return Path.home()
    if raw.startswith("~/"):
        return Path.home() / raw[2:]
    return Path(raw)


def _pi_agent_home() -> Path:
    """The Pi agent folder as the user spells it."""
    configured = os.environ.get("PI_CODING_AGENT_DIR")
    return (
        _pi_expand_tilde(configured).absolute()
        if configured
        else (Path.home() / ".pi" / "agent").absolute()
    )


def _pi_session_root() -> Path:
    """The Pi session folder as the user spells it, before resolving it."""
    configured = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    return (
        _pi_expand_tilde(configured).absolute()
        if configured
        else _pi_agent_home() / "sessions"
    )


def _pi_accept_hook(event: dict[str, Any]) -> AcceptedHook | None:
    """Validate a Pi extension envelope and confine its named session file."""
    kind, name, raw_path = (
        event.get("event"),
        event.get("session_id"),
        event.get("session_file"),
    )
    reason = event.get("reason")
    if not (
        isinstance(kind, str)
        and kind in ("session_start", "turn_end", "session_shutdown")
        and isinstance(name, str)
        and name
        and isinstance(raw_path, str)
    ):
        return None
    if reason is not None and not isinstance(reason, str):
        return None
    if any(char in name for char in ("/", "\\", "\x00")):
        return None
    chosen = _pi_session_root()
    root = resolve_chosen_root(chosen)
    path = Path(raw_path)
    try:
        relative = path.relative_to(chosen)
    except ValueError:
        try:
            relative = path.relative_to(root)
        except ValueError:
            return None
    if ".." in relative.parts or len(relative.parts) not in (1, 2):
        return None
    if len(relative.parts) == 2:
        folder, filename = relative.parts
        if not (folder.startswith("--") and folder.endswith("--") and len(folder) > 4):
            return None
        if (root / folder).is_symlink():
            return None
    else:
        [filename] = relative.parts
    prefix = f"_{name}.jsonl"
    if not filename.endswith(prefix) or not filename.removesuffix(prefix):
        return None
    resolved = root / relative
    if resolved.is_symlink():
        return None
    if kind == "session_start":
        wake_kind = "SessionStart"
        resume = reason in ("resume", "reload") or (
            reason == "startup" and resolved.is_file()
        )
    elif kind == "turn_end":
        wake_kind, resume = "Stop", False
    else:
        wake_kind, resume = "SessionEnd", False
    return AcceptedHook(
        root=root,
        file=resolved,
        session_id=name,
        wake={"kind": wake_kind, "resume": resume, "agent": None},
    )


def _pi_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Read only the lead's own named Pi session file, never a sibling."""
    del target, load_session
    try:
        data = lead.read()
    except (
        FileNotFoundError,
        ConfinedReadRefusedError,
        NotADirectoryError,
        IsADirectoryError,
    ):
        return []
    return [(lead, data)]


def _pi_add_hooks() -> tuple[Path, str]:
    """Install our one Pi extension file and leave every other file alone."""
    path = _pi_agent_home() / "extensions" / "se-workflow.ts"
    if path.exists():
        existing = path.read_text()
        if _PI_EXTENSION_MARKER not in existing:
            raise ValueError(
                f"{path} already exists and is not an se workflow extension"
            )
    content = (
        _PI_EXTENSION_MARKER
        + "\n"
        + _PI_EXTENSION.replace("__PI_COMMAND__", json.dumps(hook_command("pi")))
    )
    return path, content


PI = WorkflowCli(
    name="pi",
    accept_hook=_pi_accept_hook,
    read_group=_pi_read_group,
    project_session=project_pi_session,
    add_hooks=_pi_add_hooks,
    approval=(
        "Start Pi again, or run /reload in an open session, to load the extension. "
        "There is no separate approval prompt."
    ),
)

GROK_COMMAND = "se workflow hook grok"
GROK_END_COMMAND = "se workflow hook grok --wait"
_GROK_HOOKS: dict[str, int | None] = {
    **dict.fromkeys(
        (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Stop",
            "StopCancelled",
            "StopFailure",
        )
    ),
    "SessionEnd": 5,
}
_GROK_EVENTS = {name.lower(): name for name in _GROK_HOOKS}


def _grok_event_name(event: dict[str, Any]) -> str:
    """Normalize snake_case or PascalCase Grok hook event names."""
    raw = event.get("hookEventName") or event.get("hook_event_name")
    if not isinstance(raw, str):
        return ""
    return _GROK_EVENTS.get(raw.replace("_", "").lower(), "Activity")


def _grok_home() -> Path:
    """The Grok folder as the user spells it."""
    return Path(os.environ.get("GROK_HOME") or Path.home() / ".grok").absolute()


def _grok_log(raw: str, name: str, homes: tuple[Path, Path]) -> str | None:
    """The relative path of *name*'s transcript inside either Grok home spelling."""
    path = Path(raw)
    for home in homes:
        if path.is_relative_to(home / "agent-host" / "projects"):
            rel = path.relative_to(home / "agent-host" / "projects")
            if (
                len(rel.parts) == 4
                and ".." not in rel.parts
                and rel.parts[1:] == ("agent-transcripts", name, f"{name}.jsonl")
            ):
                return (Path("agent-host") / "projects" / rel).as_posix()
    return None


def _grok_file_size(root: Path, rel: str | None) -> int | None:
    """Return the confined transcript's byte size, or None when absent or refused."""
    if not rel:
        return None
    try:
        with open_confined_bytes(root / rel, root=root) as stream:
            return stream.seek(0, os.SEEK_END)
    except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError, OSError):
        return None


def _grok_event_ts(event: dict[str, Any]) -> float:
    """Parse Grok's ISO hook timestamp to UTC epoch seconds, falling back to now."""
    raw = event.get("timestamp")
    if isinstance(raw, str):
        with suppress(ValueError):
            instant = datetime.fromisoformat(raw)
            if instant.tzinfo is not None:
                return instant.timestamp()
    return time.time()


def _grok_accept_hook(event: dict[str, Any]) -> AcceptedHook | None:
    """Validate a Grok 2.0.25 hook payload and confine its transcript path."""
    canonical = _grok_event_name(event)
    name = event.get("sessionId") or event.get("session_id")
    if not (canonical and isinstance(name, str) and name):
        return None
    raw = event.get("transcriptPath", event.get("transcript_path"))
    chosen = _grok_home()
    root = resolve_chosen_root(chosen)
    files: dict[str, str] = {}
    if raw is not None:
        log = isinstance(raw, str) and _grok_log(raw, name, (chosen, root))
        if not log:
            return None
        files[name] = log
    end_turn = canonical == "Stop" and event.get("reason") == "end_turn"
    if end_turn or canonical in ("StopCancelled", "StopFailure"):
        wake_kind = "Stop"
    elif canonical in ("SessionStart", "UserPromptSubmit", "SessionEnd"):
        wake_kind = canonical
    else:
        wake_kind = "Activity"
    pos = (
        _grok_file_size(root, files.get(name))
        if wake_kind == "UserPromptSubmit"
        else None
    )
    return AcceptedHook(
        root=root,
        file=root / files.get(name, ""),
        session_id=name,
        wake={
            "kind": wake_kind,
            "resume": canonical == "SessionStart" and event.get("source") == "load",
            "agent": None,
            "files": files,
            "ts": _grok_event_ts(event),
            "pos": pos,
        },
    )


def _grok_result_path(session: Session, call_id: str) -> Path:
    """Private disk path for one masked Grok tool result keyed by toolUseId."""
    digest = hashlib.sha256(call_id.encode("utf-8")).hexdigest()
    return session.path.with_suffix("") / "results" / f"{digest}.json"


def _grok_record_hook(lead: Session, event: dict[str, Any], scrubber: Scrubber) -> None:
    """Mask and privately save a Grok tool result before the wake is queued."""
    from ge_cli import _workflow_state as state

    canonical = _grok_event_name(event)
    if canonical not in ("PostToolUse", "PostToolUseFailure"):
        return
    call_id = event.get("toolUseId") or event.get("tool_use_id")
    if not isinstance(call_id, str) or not call_id:
        return
    if canonical == "PostToolUseFailure":
        text, is_error = format_grok_tool_result(None, error=event.get("error"))
    else:
        text, is_error = format_grok_tool_result(
            event.get("toolResult", event.get("tool_response"))
        )
    state.write_state(
        _grok_result_path(lead, call_id),
        {"id": call_id, "content": scrubber(text), "is_error": is_error},
    )


def record_turn_event(
    row: dict[str, Any], root: Path, wake: dict[str, Any], periods: TracingPeriods
) -> bool:
    """Record one `[pos, prompt_ts, private]` entry per prompt and close it at Stop."""
    ts = wake.get("ts")
    if not isinstance(ts, (int, float)):
        return False
    kind = wake.get("kind")
    if kind == "UserPromptSubmit":
        logs = row.get("files", {}).get(row["session"], [])
        pos = wake.get("pos")
        if pos is None and logs:
            pos = _grok_file_size(root, logs[-1])
        p_iv = bisect_right(periods.boundaries, float(ts))
        private: bool | None = True if p_iv % 2 == 1 else None
        row.setdefault("turns", []).append(
            [0 if pos is None else int(pos), float(ts), private]
        )
        return True
    if kind == "Stop":
        turns = row.get("turns")
        if isinstance(turns, list) and turns and turns[-1][2] is None:
            p_iv = bisect_right(periods.boundaries, float(turns[-1][1]))
            s_iv = bisect_right(periods.boundaries, float(ts))
            turns[-1][2] = not (p_iv == s_iv and p_iv % 2 == 0)
            return True
    return False


def _grok_record_off_hook(lead: Session, accepted: AcceptedHook) -> None:
    """Record only prompt/Stop turn boundaries while tracing is off (no text/HTTP)."""
    import fcntl

    from ge_cli import _workflow_state as state

    folder = lead.path.with_suffix("")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "send").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with suppress(FileNotFoundError, ValueError):
            lead.row = json.loads(lead.path.read_text())
        changed = False
        for name, rel in accepted.wake.get("files", {}).items():
            files = lead.row.setdefault("files", {}).setdefault(name, [])
            if rel not in files:
                files.append(rel)
                changed = True
        periods = state.off_periods(Path(lead.row["project"]))
        if (
            record_turn_event(lead.row, accepted.root, accepted.wake, periods)
            or changed
        ):
            lead.save()


def _grok_load_results(session: Session) -> dict[str, GrokToolResult]:
    """Read every masked pending tool result kept on disk for *session*."""
    folder = session.path.with_suffix("") / "results"
    if not folder.is_dir():
        return {}
    loaded: dict[str, GrokToolResult] = {}
    for item in folder.glob("*.json"):
        with suppress(OSError, ValueError):
            data = json.loads(item.read_text())
            if (
                isinstance(data, dict)
                and isinstance(data.get("id"), str)
                and isinstance(data.get("content"), str)
            ):
                loaded[data["id"]] = GrokToolResult(
                    data["content"], bool(data.get("is_error"))
                )
    return loaded


def _grok_turns(raw: Any) -> list[GrokTurnEntry]:
    """Decode stored `[pos, prompt_ts, private]` entries from session state."""
    if not isinstance(raw, list):
        return []
    return [
        GrokTurnEntry(int(item[0]), float(item[1]), item[2])
        for item in raw
        if isinstance(item, list) and len(item) == 3 and item[2] in (None, False, True)
    ]


def _grok_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Read the file first, recheck switches, and attach pending masked results."""
    del load_session
    logs = lead.row.get("files", {}).get(lead.row["session"], [])
    if not logs:
        return []
    lead.file, lead.earlier = lead.root / logs[-1], ()
    try:
        data = lead.read()
    except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
        return []
    target.check_periods()

    def kwargs() -> dict[str, Any]:
        """Build fresh projection inputs for each retry or post-pending pass."""
        return {
            "results": _grok_load_results(lead),
            "turns": _grok_turns(lead.row.get("turns")),
            "base_offset": lead.row["offset"],
        }

    lead.project_kwargs = kwargs
    return [(lead, data)]


def _grok_confirm_steps(
    session: Session, confirmed_steps: list[dict[str, Any]], consumed_bytes: bytes
) -> None:
    """Delete confirmed or dropped tool-result files and prune older turn entries."""
    call_ids = {
        entry["source_call_id"]
        for step in confirmed_steps
        for entry in (
            step["observation"]["results"]
            if isinstance(step.get("observation"), dict)
            and isinstance(step["observation"].get("results"), list)
            else ()
        )
        if isinstance(entry, dict) and isinstance(entry.get("source_call_id"), str)
    }
    if consumed_bytes:
        call_ids.update(extract_grok_call_ids(consumed_bytes))
    for call_id in call_ids:
        _grok_result_path(session, call_id).unlink(missing_ok=True)
    if consumed_bytes and isinstance(turns := session.row.get("turns"), list):
        offset = session.row["offset"]
        anchor = max(
            (
                e[0]
                for e in turns
                if isinstance(e, list) and len(e) == 3 and e[0] <= offset
            ),
            default=offset,
        )
        kept = [
            e for e in turns if isinstance(e, list) and len(e) == 3 and e[0] >= anchor
        ]
        if kept != turns:
            session.save(turns=kept)


def _grok_cleanup_results(session: Session) -> None:
    """Delete any leftover unjoined tool results once the session end is confirmed."""
    folder = session.path.with_suffix("") / "results"
    if not folder.is_dir():
        return
    for item in folder.glob("*.json"):
        item.unlink(missing_ok=True)
    with suppress(OSError):
        folder.rmdir()


def _grok_add_hooks() -> tuple[Path, str]:
    """Add our handlers to `$GROK_HOME/hooks/standardenvs.json` cleanly."""
    # Grok's daemon reaps subreaper descendants as soon as SessionEnd exits, so
    # SessionEnd waits (bounded by timeout: 5) while in-turn hooks detach at once.
    return _merge_command_hooks(
        _grok_home() / "hooks" / "standardenvs.json",
        GROK_COMMAND,
        _GROK_HOOKS,
        "Grok",
        commands={"SessionEnd": GROK_END_COMMAND},
    )


GROK = WorkflowCli(
    name="grok",
    accept_hook=_grok_accept_hook,
    read_group=_grok_read_group,
    project_session=project_grok_session,
    add_hooks=_grok_add_hooks,
    approval=(
        "Grok sends nothing until you trust the project folder: open Grok in this "
        "project and accept the folder trust prompt, run /hooks-trust, or start "
        "Grok with --trust."
    ),
    record_hook=_grok_record_hook,
    record_off_hook=_grok_record_off_hook,
    on_confirmed=_grok_confirm_steps,
    on_ended=_grok_cleanup_results,
)

WORKFLOW_CLIS: dict[str, WorkflowCli] = {
    row.name: row for row in (CLAUDE_CODE, CODEX, ANTIGRAVITY, PI, GROK)
}
