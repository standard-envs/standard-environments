"""Per-CLI registry rows for live workflow tracing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import UUID, uuid4

from ge_cli import COMMAND
from ge_cli._entry import (
    DEFAULT_CLI,
    POS_CAPTURE,
    cli_home,
    cli_settings_home,
    cli_transcript_rel,
    confined_file_size,
    hook_cwd,
)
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
    grok_prompts,
    grok_turn_tokens,
    last_grok_user_run,
    project_grok_session,
    record_turn_event,
    shown_grok_prompts,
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


def _file_hooks_state(row: WorkflowCli) -> tuple[bool, str]:
    """Whether *row*'s hook file holds what `connect --cli` would write."""
    connect = f"{COMMAND} workflow connect <workflow-id> --cli {row.name}"
    assert row.add_hooks is not None
    try:
        path, content = row.add_hooks()
        before = path.read_text() if path.exists() else ""
    except (OSError, ValueError) as exc:
        return False, str(exc)
    current = before == content
    with suppress(ValueError):
        current = current or json.loads(before) == json.loads(content)
    if current:
        return True, f"installed. {row.approval}"
    if shlex.join([*_RUN[1:], row.name]) in before:
        return False, f"differ from what this {COMMAND} installs: run {connect} again"
    return False, f"not installed: run {connect}"


@dataclass(frozen=True, slots=True)
class WorkflowCli:
    """One CLI row describing the live-capture points where CLIs differ."""

    name: str
    home: Callable[[], Path]
    accept_hook: Callable[[dict[str, Any]], AcceptedHook | None]
    read_group: Callable[
        [Session, Destination, SessionLoader], list[tuple[Session, bytes]]
    ]
    project_session: SessionProjector
    #: Returns the user's hook file and its new content, for `connect --cli`.
    add_hooks: Callable[[], tuple[Path, str]] | None = None
    approval: str = ""
    note_wake: Callable[[Session, dict[str, Any]], None] | None = None
    #: Idempotent wake observer also called on wakes arriving during the 1s wait.
    peek_wake: Callable[[Session, dict[str, Any]], None] | None = None
    prepare_read: Callable[[Session, Session, Destination, bytes], bytes] | None = None
    #: Optional per-hook capture while tracing is on, with a lazy scrubber factory.
    record_hook: (
        Callable[[Session, dict[str, Any], Callable[[], Scrubber]], None] | None
    ) = None
    record_off_hook: Callable[[Session, AcceptedHook], None] | None = None
    project_stateful: (
        Callable[[Session, bytes, dict[str, Any]], SessionPiece] | None
    ) = None
    reset_saved: Callable[[dict[str, Any], bool], dict[str, Any]] | None = None
    #: Optional cleanup after the byte cursor advances past confirmed or dropped bytes.
    on_confirmed: Callable[[Session, bytes], None] | None = None
    #: Optional cleanup after a session's end is confirmed.
    on_ended: Callable[[Session], None] | None = None
    #: Hook payload key carrying the workspace dir when the hook runs elsewhere.
    cwd_key: str | None = None
    #: Env vars a CLI sets in tool shells to identify its current lead session.
    session_env_vars: tuple[str, ...] = ()
    child_env: str | None = None
    #: Wake kinds announcing a new prompt after `done`; empty cuts on prompt records.
    new_work_events: frozenset[str] = frozenset({"UserPromptSubmit"})
    #: Prompt time in UTC, "pending" while awaiting its hook, or None otherwise.
    prompt_time: (
        Callable[
            [dict[str, Any], dict[str, Any], int, int],
            float | Literal["pending"] | None,
        ]
        | None
    ) = None
    #: Format the run-end instruction as this CLI's hook JSON, or None if unsupported.
    format_session_start: Callable[[str], str] | None = None
    #: False when the CLI's session_start event already wakes the detached uploader.
    session_start_uploads: bool = True
    #: Whether the hooks are in place, and what `status --check` says of them.
    #: Review, not built: "the default asserts `add_hooks`". Each row has one of two.
    check_hooks: Callable[[WorkflowCli], tuple[bool, str]] = _file_hooks_state


def run_end_instruction(cli: str) -> str:
    """Return the single shared instruction telling an agent when to end a run."""
    return (
        "A workflow run is one piece of work. When it is finished, or the user says "
        f"to stop, run `se workflow done --cli {cli}`. Do not run it before the work "
        "is done, and do not run it after every answer. If SE_WORKFLOW_RUN is set in "
        "your shell, others share the run: do not end it unless you are asked to."
    )


def _additional_context_json(text: str) -> str:
    """Format SessionStart context for Claude Code and Codex."""
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": text,
            }
        }
    )


def _inject_steps_json(text: str) -> str:
    """Format SessionStart context for Antigravity."""
    return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})


def _pi_message_json(text: str) -> str:
    """Format a hidden injected message for Pi's before_agent_start handler."""
    return json.dumps(
        {"message": {"customType": "se-workflow", "content": text, "display": False}}
    )


def session_start_output(cli: str | None, raw: bytes) -> str | None:
    """Return the run-end instruction as this CLI's hook JSON, or None for silence."""
    from ge_cli import _workflow_state as state

    adapter = WORKFLOW_CLIS.get(DEFAULT_CLI if cli is None else cli)
    if adapter is None or adapter.format_session_start is None or state.run_name():
        return None
    event = json.loads(raw)
    accepted = adapter.accept_hook(event)
    project_cwd = hook_cwd(event, adapter.cwd_key)
    if accepted is None or project_cwd is None:
        return None
    if accepted.wake.get("agent") not in (None, "", accepted.session_id):
        return None
    settings = state.Settings.read(adapter)
    connection = state.connection(project_cwd, settings)
    if not settings.has_key(connection.workflow):
        return None
    if settings.periods(connection.project).off:
        return None
    return adapter.format_session_start(run_end_instruction(adapter.name))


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


def _claude_home() -> Path:
    """The Claude Code folder as the user spells it."""
    return Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    ).absolute()


_CLAUDE_NON_PROMPT = (
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<task-notification>",
    "[Request interrupted by user",
)
# Review of 83a291f38, invalid: "AGENTS.md text put back by a compaction cuts early".
# Codex 0.179.0 compacting mid-turn keeps it inside the `compacted` record; as its own
# message it only precedes a new turn's prompt, which belongs to the next run too.
_CODEX_NON_PROMPT = (
    "<subagent_notification>",
    "<turn_aborted>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
)


def _record_timestamp(value: object) -> float | None:
    """Parse an aware ISO-8601 timestamp into UTC epoch seconds, or None."""
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant.timestamp() if instant.tzinfo is not None else None


def _content_text(content: object, block_types: tuple[str, ...]) -> str:
    """Join text from a string or typed content-block list."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n\n".join(
        b["text"]
        for b in content
        if isinstance(b, dict)
        and b.get("type") in block_types
        and isinstance(b.get("text"), str)
    ).strip()


def _has_prompt(
    content: object,
    *,
    image_type: str,
    text_types: tuple[str, ...] = ("text",),
    excluded: tuple[str, ...] = (),
) -> bool:
    """Recognize user text or a top-level image, keeping injected text excluded."""
    if text := _content_text(content, text_types):
        return not text.startswith(excluded)
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == image_type for block in content
    )


def child_start(data: bytes) -> float | None:
    """Use the first timestamp on a complete record in a child's own log."""
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        with suppress(ValueError):
            event = json.loads(raw)
            if isinstance(event, dict):
                stamp = _record_timestamp(
                    event.get("timestamp", event.get("created_at"))
                )
                if stamp is not None:
                    return stamp
    return None


def find_next_prompt(
    cli: WorkflowCli,
    lead: Session,
    data: bytes,
    done_at: float,
    done_pos: int | None,
    prompt_at: float | None,
) -> tuple[int, float | None]:
    """Return the checked prefix length and the next prompt's time."""
    if cli.prompt_time is None:
        return len(data), None
    base, pos = lead.row["offset"], 0
    pending: int | None = None
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        try:
            event = json.loads(raw)
        except ValueError:
            event = None
        if isinstance(event, dict) and (done_pos is None or base + pos >= done_pos):
            ts = cli.prompt_time(event, lead.row, base + pos, base + pos + len(raw))
            if ts == "pending":
                if pending is None:
                    pending = pos
            elif ts is not None:
                if done_pos is not None or ts >= done_at:
                    return (pending if pending is not None else pos), ts
                pending = None
        pos += len(raw)
    if pending is not None and prompt_at is not None and prompt_at >= done_at:
        return pending, prompt_at
    return (pending if pending is not None else pos), None


def _claude_prompt_time(event: dict[str, Any], *_rest: Any) -> float | None:
    """Return the timestamp of a genuine Claude prompt, including slash commands."""
    if (
        event.get("type") != "user"
        or event.get("isMeta")
        or event.get("isCompactSummary")
        or event.get("isVisibleInTranscriptOnly")
    ):
        return None
    message = event.get("message")
    if not isinstance(message, dict) or not _has_prompt(
        message.get("content"), image_type="image", excluded=_CLAUDE_NON_PROMPT
    ):
        return None
    return _record_timestamp(event.get("timestamp"))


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
    chosen = _claude_home()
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
            # Review of a007fa73cb, invalid: "Claude Code sends no `fork` source".
            # 2.1.354 sends it for both `--fork-session` and `/branch`.
            "fork": event.get("source") == "fork",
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


def _claude_note_wake(lead: Session, event: dict[str, Any]) -> None:
    """Save when a fork started, which only its first hook says."""
    if "fork_at" in event and lead.unread:
        lead.row["fork_at"] = event["fork_at"]


def _claude_copy_end(forked_at: float, data: bytes) -> int | None:
    """Where the first line dated since the fork began starts, or None before it is
    written. Copied lines keep their dates; `promptId` is rewritten to the fork's."""
    # The log cuts its times to the millisecond, so the start is cut to it as well.
    # Review, invalid: "a copied line can share that millisecond". Nothing tells the two
    # apart, so it goes this way: a copied turn may repeat, but no prompt is lost.
    periods, start = TracingPeriods((int(forked_at * 1000) / 1000,)), 0
    for line in data.splitlines(keepends=True):
        with suppress(ValueError, AttributeError):
            if periods.interval(json.loads(line).get("timestamp")):
                return start
        start += len(line)
    return None


def _claude_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Collect unread bytes from the lead and both Claude subagent layouts."""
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
        if session is lead and lead.unread and "fork_at" in lead.row:
            end = _claude_copy_end(lead.row["fork_at"], data)
            if end is None:
                return []
            # A later summary can repeat the copied turns, so keep when they were.
            copied = project_claude_session(
                data[:end], periods=target.periods, force=True
            )
            lead.skip_copy(end, copied.carried)
            data = data[end:]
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
                if lead.cutting or (
                    not lead.row.get("ending")
                    and child.row["session"] not in lead.row["stopped"]
                ):
                    continue
                parent = lead.row["session"]
            child.row["parent_session"] = parent
        resolved.append((child, data))
    return resolved


def _claude_check_hooks(row: WorkflowCli) -> tuple[bool, str]:
    """Ask Claude Code whether the `live-traces` plugin that holds its hooks is on."""
    claude = shutil.which("claude")
    if not claude:
        return False, "not checked: claude not found"
    try:
        done = subprocess.run(
            [claude, "plugin", "list", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )
        # Review, not built: "a non-string `id` crashes". Claude prints strings.
        ours = [
            p for p in json.loads(done.stdout) if p["id"].startswith("live-traces@")
        ]
    except subprocess.TimeoutExpired:
        return False, "not checked: claude did not answer"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False, "not checked: claude plugin list failed"
    if any(plugin.get("enabled") for plugin in ours):
        return True, "installed"
    if ours:
        return False, f"installed but not enabled here: /plugin enable {ours[0]['id']}"
    return False, (
        "not installed: /plugin marketplace add standard-envs/live-traces, "
        "then /plugin install live-traces"
    )


CLAUDE_CODE = WorkflowCli(
    name=DEFAULT_CLI,
    home=_claude_home,
    accept_hook=_claude_accept_hook,
    read_group=_claude_read_group,
    project_session=project_claude_session,
    note_wake=_claude_note_wake,
    peek_wake=_claude_note_wake,
    session_env_vars=("CLAUDE_CODE_SESSION_ID",),
    prompt_time=_claude_prompt_time,
    format_session_start=_additional_context_json,
    check_hooks=_claude_check_hooks,
)


#: Seconds Codex waits for each hook. Interrupt and SessionEnd get one unless told, and
#: at most three.
_CODEX_HOOKS: dict[str, int | None] = {
    "SessionStart": 5,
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


def _codex_prompt_time(event: dict[str, Any], *_rest: Any) -> float | None:
    """Return the timestamp of a genuine Codex user-message record."""
    payload = event.get("payload")
    if (
        event.get("type") != "response_item"
        or not isinstance(payload, dict)
        or payload.get("type") != "message"
        or payload.get("role") != "user"
    ):
        return None
    if not _has_prompt(
        payload.get("content"),
        image_type="input_image",
        text_types=("input_text", "text"),
        excluded=_CODEX_NON_PROMPT,
    ):
        return None
    return _record_timestamp(event.get("timestamp"))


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


def _is_our_hook(command: Any, cli: str, *, flag: str | None = None) -> bool:
    """Whether *command* is our hook entry, with or without trailing *flag*."""
    if is_hook_command(command, cli):
        return True
    return (
        flag is not None
        and isinstance(command, str)
        and command.endswith(f" {flag}")
        and is_hook_command(command.removesuffix(f" {flag}"), cli)
    )


def _merge_command_hooks(
    path: Path,
    cli: str,
    events: dict[str, int | None],
    label: str,
    *,
    event_flags: Mapping[str, str] | None = None,
) -> tuple[Path, str]:
    """Add our handler after existing entries, or update ours in place."""
    command = hook_command(cli)
    flags = event_flags or {}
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
        flag = flags.get(event)
        event_command = f"{command} {flag}" if flag else command
        ours = [
            (group["hooks"], hook)
            for group in groups
            if isinstance(group, dict) and isinstance(group.get("hooks"), list)
            for hook in group["hooks"]
            if isinstance(hook, dict)
            and _is_our_hook(hook.get("command"), cli, flag=flag)
        ]
        if ours:
            ours[0][1]["command"] = event_command
            if flag and timeout is not None:
                ours[0][1].setdefault("timeout", timeout)
            for hooks_of_group, extra in ours[1:]:
                hooks_of_group.remove(extra)
            continue
        handler: dict[str, Any] = {"type": "command", "command": event_command}
        if timeout is not None:
            handler["timeout"] = timeout
        groups.append({"hooks": [handler]})
    return path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def _codex_add_hooks() -> tuple[Path, str]:
    """Add our handler after the user's own, or update ours in its place: Codex ties
    approval to list position."""
    return _merge_command_hooks(
        _codex_home() / "hooks.json",
        "codex",
        _CODEX_HOOKS,
        "Codex",
        event_flags={"SessionStart": "--session-start"},
    )


CODEX = WorkflowCli(
    name="codex",
    home=_codex_home,
    accept_hook=_codex_accept_hook,
    read_group=_codex_read_group,
    project_session=project_codex_session,
    add_hooks=_codex_add_hooks,
    approval=(
        "Codex sends nothing until you approve the hooks: open Codex in this project "
        "and, when it asks or under /hooks, trust each one that ends "
        "in `workflow hook codex` or `workflow hook codex --session-start`."
    ),
    session_env_vars=("CODEX_THREAD_ID",),
    prompt_time=_codex_prompt_time,
    format_session_start=_additional_context_json,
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
    if Path(root_name).name != root_name or root_name in (".", ".."):
        return None
    chosen = cli_home("antigravity")
    root = resolve_chosen_root(chosen)
    rel = cli_transcript_rel("antigravity", raw, name, (chosen, root))
    if rel is None:
        return None
    idle = kind == "Stop" and event.get("fullyIdle") is True
    wake: dict[str, Any] = {
        "kind": "AntigravityActivity",
        "resume": False,
        "agent": name,
        "files": {name: rel},
        "idle": idle,
    }
    if idle:
        wake["idle_boundary"] = confined_file_size(root, rel)
    return AcceptedHook(
        root=root,
        file=root / rel if name == root_name else root,
        session_id=root_name,
        wake=wake,
    )


def _antigravity_prompt_time(event: dict[str, Any], *_rest: Any) -> float | None:
    """Return the timestamp of an Antigravity USER_INPUT prompt record."""
    if event.get("type") != "USER_INPUT":
        return None
    return _record_timestamp(event.get("created_at"))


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


def _antigravity_home() -> Path:
    """Return the Antigravity user settings folder."""
    return cli_settings_home("antigravity")


def _antigravity_add_hooks() -> tuple[Path, str]:
    """Append our named hook without replacing any existing user hooks."""
    path = _antigravity_home() / "hooks.json"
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
    command = hook_command("antigravity")
    flags = {"SessionStart": "--session-start", "Stop": "--capture-pos"}
    for event in ("SessionStart", "PostInvocation", "PostToolUse", "Stop"):
        entries = hook.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"{path} does not hold a list for {event}")
        flag = flags.get(event)
        event_command = f"{command} {flag}" if flag else command
        if event == "PostToolUse":
            ours = [
                (entry["hooks"], item)
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
                for item in entry["hooks"]
                if isinstance(item, dict)
                and _is_our_hook(item.get("command"), "antigravity", flag=flag)
            ]
            handler: dict[str, Any] = {
                "matcher": ".*",
                "hooks": [{"type": "command", "command": event_command}],
            }
        else:
            ours = [
                (entries, item)
                for item in entries
                if isinstance(item, dict)
                and _is_our_hook(item.get("command"), "antigravity", flag=flag)
            ]
            handler = {"command": event_command}
        if ours:
            ours[0][1]["command"] = event_command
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
    path = lead.state_dir / f"{time.time_ns()}-{uuid4()}.wake"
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
        tail=not session.cutting,
        **options,
    )


def _antigravity_check_hooks(row: WorkflowCli) -> tuple[bool, str]:
    """Our named hook can be current and still switched off by its `enabled`."""
    ok, words = _file_hooks_state(row)
    if ok:
        path, content = _antigravity_add_hooks()
        if json.loads(content)["standardenvs-workflow"].get("enabled") is False:
            return False, f"installed but switched off in {path}"
    return ok, words


ANTIGRAVITY = WorkflowCli(
    name="antigravity",
    home=_antigravity_home,
    accept_hook=_antigravity_accept_hook,
    read_group=_antigravity_read_group,
    project_session=project_antigravity_session,
    add_hooks=_antigravity_add_hooks,
    approval="Trust the workspace in Antigravity to allow the workflow hooks to run.",
    note_wake=_antigravity_note_wake,
    peek_wake=_antigravity_note_wake,
    prepare_read=_antigravity_prepare_read,
    record_off_hook=_antigravity_record_off,
    project_stateful=_antigravity_project,
    reset_saved=reset_antigravity_saved,
    cwd_key=POS_CAPTURE["antigravity"]["cwd_key"],
    session_env_vars=(
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ),
    new_work_events=frozenset(),
    child_env="ANTIGRAVITY_CONVERSATION_ID",
    prompt_time=_antigravity_prompt_time,
    format_session_start=_inject_steps_json,
    check_hooks=_antigravity_check_hooks,
)

_PI_EXTENSION_MARKER = "// Managed by se workflow connect --cli pi."
_PI_EXTENSION = """import { spawn, spawnSync } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

type SessionContext = {
  cwd: string;
  hasUI: boolean;
  ui: { notify(message: string, type: "warning"): void };
  sessionManager: {
    getSessionFile(): string | undefined;
    getSessionId(): string;
  };
};

function payloadFor(
  event: string,
  reason: string | undefined,
  ctx: SessionContext,
): string | undefined {
  const file = ctx.sessionManager.getSessionFile();
  if (!file) return undefined;
  if (typeof ctx.cwd !== "string" || !ctx.cwd) return undefined;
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
  return JSON.stringify(payload);
}

function send(event: string, reason: string | undefined, ctx: SessionContext): void {
  const body = payloadFor(event, reason, ctx);
  if (!body) return;
  try {
    // A turn's end may answer that sending is refused; print and JSON modes have no UI.
    const listen = event === "turn_end" && ctx.hasUI;
    const child = spawn(__PI_COMMAND__, {
      cwd: ctx.cwd,
      shell: true,
      detached: true,
      stdio: ["pipe", listen ? "pipe" : "ignore", "ignore"],
    });
    child.on("error", () => {});
    let answer = "";
    child.stdout?.on("error", () => {});
    child.stdout?.on("data", (part) => (answer += part));
    child.stdout?.on("end", () => {
      try {
        if (answer) ctx.ui.notify(JSON.parse(answer).systemMessage, "warning");
      } catch {
        // A hook's answer must never break the session.
      }
    });
    if (child.stdin) {
      child.stdin.on("error", () => {});
      child.stdin.end(body);
    }
    child.unref();
  } catch {
    // A missing se command must never break the session.
  }
}

// Undefined when the hook failed, null when it had nothing to say.
function startRule(ctx: SessionContext): Record<string, unknown> | null | undefined {
  const body = payloadFor("session_start", "startup", ctx);
  if (!body) return undefined;
  try {
    const out = spawnSync(`${__PI_COMMAND__} --session-start`, {
      cwd: ctx.cwd,
      shell: true,
      input: body,
      encoding: "utf8",
      timeout: 2000,
      stdio: ["pipe", "pipe", "ignore"],
    });
    if (out.error || out.status !== 0) return undefined;
    return out.stdout.trim() ? JSON.parse(out.stdout) : null;
  } catch {
    return undefined;
  }
}

export default function seWorkflow(pi: ExtensionAPI): void {
  let handled: string | undefined;
  let failed: string | undefined;
  pi.on("session_start", (event, ctx) => send("session_start", event.reason, ctx));
  pi.on("session_compact", () => {
    handled = failed = undefined;
  });
  pi.on("before_agent_start", (_event, ctx) => {
    const id = ctx.sessionManager.getSessionId();
    if (handled === id) return undefined;
    const rule = startRule(ctx);
    // Ask only once more after a failure: each one can delay a prompt by 2 seconds.
    if (rule !== undefined || failed === id) handled = id;
    failed = id;
    return rule ?? undefined;
  });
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


def _pi_prompt_time(
    event: dict[str, Any], row: dict[str, Any], start: int, _stop: int
) -> float | None:
    """Return a Pi user prompt's timestamp, skipping copied fork history."""
    if start == 0 and event.get("type") == "session" and event.get("parentSession"):
        row["fork_cutoff"] = _record_timestamp(event.get("timestamp"))
    msg = event.get("message")
    if (
        event.get("type") != "message"
        or not isinstance(msg, dict)
        or msg.get("role") != "user"
        or not _has_prompt(msg.get("content"), image_type="image")
    ):
        return None
    ts, cutoff = _record_timestamp(event.get("timestamp")), row.get("fork_cutoff")
    return None if ts is not None and isinstance(cutoff, float) and ts < cutoff else ts


PI = WorkflowCli(
    name="pi",
    home=_pi_agent_home,
    accept_hook=_pi_accept_hook,
    read_group=_pi_read_group,
    project_session=project_pi_session,
    add_hooks=_pi_add_hooks,
    approval=(
        "Start Pi again, or run /reload in an open session, to load the extension. "
        "There is no separate approval prompt."
    ),
    session_env_vars=("PI_SESSION_ID",),
    new_work_events=frozenset(),
    prompt_time=_pi_prompt_time,
    format_session_start=_pi_message_json,
    # Pi's session_start event already wakes the detached uploader.
    session_start_uploads=False,
)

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
    "SessionEnd": 10,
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
    return cli_home("grok")


def _grok_log(raw: str, name: str, homes: tuple[Path, Path]) -> str | None:
    """The relative path of *name*'s transcript inside either Grok home spelling."""
    return cli_transcript_rel("grok", raw, name, homes)


def _grok_file_size(root: Path, rel: str | None) -> int | None:
    """Return the confined transcript's byte size, or None when absent or refused."""
    return confined_file_size(root, rel)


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
    wake: dict[str, Any] = {
        "kind": wake_kind,
        "resume": canonical == "SessionStart" and event.get("source") == "load",
        "agent": None,
        "files": files,
        "ts": _grok_event_ts(event),
    }
    if wake_kind == "Stop":
        wake["pos"] = None
    if wake_kind == "UserPromptSubmit":
        wake["pos"] = _grok_file_size(root, files.get(name))
        wake["prompt"] = event.get("promptId")
        prompt = event.get("prompt")
        wake["fingerprint"] = (
            hashlib.sha256(prompt.encode()).hexdigest()
            if isinstance(prompt, str) and prompt
            else None
        )
    return AcceptedHook(
        root=root,
        file=root / files.get(name, ""),
        session_id=name,
        wake=wake,
    )


def _grok_result_path(session: Session, key: str, kind: str = "results") -> Path:
    """Private disk path for one masked tool result, or one cancel, by its Grok id."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return session.state_dir / kind / f"{digest}.json"


def _grok_record_hook(
    lead: Session, event: dict[str, Any], make_scrubber: Callable[[], Scrubber]
) -> None:
    """Save a masked tool result, or a user cancel, before the wake is queued."""
    from ge_cli import _workflow_state as state

    canonical = _grok_event_name(event)
    if canonical == "StopCancelled":
        # Only this hook says the user cancelled: keep the id and the time, no text.
        prompt = event.get("promptId")
        if event.get("cancelledBy") == "user" and isinstance(prompt, str) and prompt:
            state.write_state(
                _grok_result_path(lead, prompt, "cancels"),
                {"id": prompt, "ts": _grok_event_ts(event)},
            )
        return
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
    # Review #4409 (5023177283), invalid: masking uses the same credential_materials
    # and Scrubber boundary as all five CLIs (documented in cli.json/trace-data.md);
    # omitting arbitrary tool output would break CLI parity (Code rules 8, 14).
    scrubber = make_scrubber()
    state.write_state(
        _grok_result_path(lead, call_id),
        {"id": call_id, "content": scrubber(text), "is_error": is_error},
    )


def _grok_record_off_hook(lead: Session, accepted: AcceptedHook) -> None:
    """Record only prompt/Stop turn boundaries while tracing is off (no text/HTTP)."""
    import fcntl

    folder = lead.state_dir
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
        if record_turn_event(lead.row, accepted.wake) or changed:
            lead.save()


def _grok_load_results(session: Session) -> dict[str, GrokToolResult]:
    """Read every masked pending tool result kept on disk for *session*."""
    folder = session.state_dir / "results"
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


def _grok_load_cancels(session: Session) -> dict[str, float]:
    """Read the time of every cancel the user made, by prompt id."""
    loaded: dict[str, float] = {}
    for item in (session.state_dir / "cancels").glob("*.json"):
        with suppress(OSError, ValueError, KeyError, TypeError):
            data = json.loads(item.read_text())
            loaded[str(data["id"])] = float(data["ts"])
    return loaded


def _grok_turns(raw: Any) -> list[GrokTurnEntry]:
    """Decode stored `[pos, prompt_ts, stop_ts, prompt id?]` entries from state."""
    if not isinstance(raw, list):
        return []
    entries: list[GrokTurnEntry] = []
    for item in raw:
        if (
            isinstance(item, list)
            and len(item) in (3, 4)
            and item[0] is not None
            and (
                item[2] is None
                or (isinstance(item[2], (int, float)) and not isinstance(item[2], bool))
            )
        ):
            prompt = item[3] if len(item) == 4 else None
            entries.append(
                GrokTurnEntry(
                    int(item[0]),
                    float(item[1]),
                    None if item[2] is None else float(item[2]),
                    prompt if isinstance(prompt, str) and prompt else None,
                )
            )
    return entries


def _grok_note_wake(lead: Session, event: dict[str, Any]) -> None:
    """Record Grok prompt and Stop turn entries inside `_take_wakes`."""
    record_turn_event(lead.row, event)


def _grok_checkpoint(session: Session, end: int, step_ends: list[int]) -> None:
    """Fingerprint each consumed prompt through its replies, including pending steps."""
    if session.read_window is None:
        return
    row = session.row
    start, data = session.read_window
    prompts = grok_prompts(data[: end - start], start)
    prior = row.get("grok_spans", [])
    visible = {pos for pos, replied, _, _ in prior if replied}
    spans = [span for span in prior if span[0] < start]
    for i, (pos, user_end, _) in enumerate(prompts):
        stop = prompts[i + 1][0] if i + 1 < len(prompts) else end
        digest = hashlib.sha256(data[pos - start : stop - start]).hexdigest()
        # A server rewind may replay replies projected before a later switch.
        replied = pos in visible or any(user_end < s <= stop for s in step_ends)
        spans.append([pos, replied, stop, digest])
    for i, mark in enumerate(row.get("grok_marks", [])):
        if isinstance(mark, list) and mark[0] < end:
            row["grok_marks"][i] = mark[0]
    row.update(grok_spans=spans, grok_step_ends=step_ends)


def _grok_changed(row: dict[str, Any], start: int, data: bytes) -> int | None:
    """Find a replaced prompt, including a resubmit with identical text."""
    spans = row.get("grok_spans", [])
    offset = row["offset"]
    pending = row.get("pending") or {}
    end = offset + pending.get("consumed", 0)
    shortened = offset + pending.get("length", 0) > start + len(data)
    turns = row.get("turns", [])
    marks = row.get("grok_marks", [])
    pairs = list(zip(turns, marks, strict=False))
    new = {e[0]: (e[1], m) for e, m in pairs if isinstance(m, str) and e[0] < end}
    if new and min(new) < start:
        return min(new)  # Recheck with the earlier prompts in view.
    if not spans:
        if new:
            return min(new)
        if start + len(data) < end:
            return min((row.get("carried") or {}).get("last_user_pos", 0), len(data))
        return end if shortened else None
    resubmitted = {
        m for e, m in pairs if isinstance(m, int) and m in new and new[m][0] > e[1]
    }
    removed = row.get("grok_cut")
    resubmitted.update(pos for pos, (_, mark) in new.items() if [pos, mark] == removed)
    cut = None
    for pos, _, stop, digest in reversed(spans):
        if pos < start:
            break
        if (
            pos in resubmitted
            or hashlib.sha256(data[pos - start : stop - start]).hexdigest() != digest
        ):
            cut = pos
        elif cut is None and not resubmitted:
            break
    return end if shortened and cut is None else cut


def _grok_recover(session: Session, target: Destination, data: bytes, cut: int) -> None:
    """Restart at surviving bytes with the acknowledged step numbers."""
    from ge_cli import _workflow_state as state

    row = session.row
    offset = min(row["offset"], cut)
    if "copy_end" in row:
        row["copy_end"] = min(row["copy_end"], cut)
    batch, step = row["last_batch"], row["last_step_id"]
    if row.get("pending"):
        batch, step, _ = session.recover_receipt(target)
    reset = state.reset_time(target.periods)
    if step < row["base_step"]:
        offset = row.get("copy_end", 0)
    elif row.get("pending") and reset is not None and reset != row.get("reset"):
        offset = cut
    elif step > row["base_step"]:
        # Review #4499. Neither se 0.1.0 nor 0.2.0 shipped a Grok adapter.
        # Every Grok batch containing steps saves their byte ends.
        ends = row.get("grok_step_ends", [])
        if ends:
            offset = min(cut, ends[min(step - row["base_step"], len(ends)) - 1])
    run = last_grok_user_run(data[:offset], 0)
    prompts = grok_prompts(data[:offset], 0)
    carried = dict(last_user_pos=prompts[-1][0], user_run=list(run)) if run else {}
    if counted := (row.get("carried") or {}).get("counted"):
        carried["counted"] = counted
    row.update(
        offset=offset,
        carried=carried or None,
        base_step=step,
        last_step_id=step,
        pending=None,
        last_batch=batch,
    )
    if row.get("stopped", {}).get(row["session"]) is not None:
        row["stopped"].pop(row["session"])
    row.pop("grok_cut", None)
    _grok_checkpoint(session, offset, [])


def _grok_bind_marks(
    session: Session, periods: TracingPeriods, cut: int | None
) -> None:
    """Bind queued submit fingerprints to user records and retire removed bindings."""
    assert session.read_window is not None
    start, data = session.read_window
    row = session.row
    prompts = grok_prompts(data, start)
    switches = periods.boundaries
    turns = row.get("turns", [])
    marks = row.get("grok_marks", [None] * len(turns))
    kept, bound = [], []
    pairs = list(zip(turns, marks, strict=True))
    textless = [(e[0], e[1]) for e, m in pairs if m is None and e[0] is not None]
    for entry, mark in pairs:
        pos, _, stop = entry[:3]
        size = row.get("grok_stops", {}).get(str(stop), 0)
        if isinstance(mark, int):
            if cut is not None and mark >= cut:
                continue
            pos = mark
        elif mark:
            held = isinstance(mark, list)
            if held:
                pos, mark = mark
            matches = [p for p in prompts if p[0] <= pos <= p[1]]
            match = next((p for p in reversed(matches) if mark in p[2]), None)
            if held and match and match[0] != pos:
                continue
            if (
                match
                and switches
                and pos == match[1] == start + len(data)
                and stop is None
                and not row.get("ending")
            ):
                match = None
            if match:
                pos = match[0]
                mark = pos if match[1] <= row["offset"] else [pos, mark]
            elif size > pos >= start + len(data):
                row["grok_cut"] = [pos, mark]
                continue
            elif (
                held
                or (stop is not None and switches and switches[-1] > stop)
                or (matches and pos < start + len(data))
                or pos < row["offset"]
            ):
                continue
        elif not switches and entry is turns[-1] and stop is None:
            # A delayed Stop for the prior turn must not flush this queued reply.
            row.get("stopped", {}).pop(row["session"], None)
            entry = [None, entry[1], None]
        else:
            continue
        if stop is not None and switches:
            if size > start and not data.startswith(b"\n", size - start - 1):
                continue
            if any(ts > stop and (p <= pos or p < size) for p, ts in textless):
                continue
        kept.append(entry)
        bound.append(mark)
    row.update(turns=kept, grok_marks=bound)


def _grok_parent(session: Session) -> str | None:
    """The session this one was forked from, as Grok records it."""
    mark = session.root / "agent-host/sessions" / session.row["session"] / "grok-fork"
    with suppress(OSError, ValueError):
        return str(UUID(read_confined_text(mark, root=session.root).strip()))
    return None


def _grok_tokens(session: Session, name: str) -> dict[str, tuple[int, str | None]]:
    """The tokens and model of each turn Grok counted in session *name*."""
    file = session.root / "agent-host/sessions" / name / "usage.json"
    with suppress(OSError, ValueError):
        return grok_turn_tokens(json.loads(read_confined_text(file, root=session.root)))
    return {}


def _grok_count(
    session: Session, piece: SessionPiece, periods: TracingPeriods
) -> SessionPiece:
    """Add to *piece* the tokens and model of the turns not counted before it."""
    row = session.row
    tokens = _grok_tokens(session, row["session"])
    # A fork's file opens with its parent's turns. With no parent's file those count
    # too, as the copied text is sent when the parent's log is missing.
    parent = _grok_parent(session) if tokens else None
    copied = _grok_tokens(session, parent) if parent else {}
    counted = (row.get("carried") or {}).get("counted", [])
    shown = shown_grok_prompts(
        [prompt for prompt in tokens if prompt not in {*counted, *copied}],
        turns=_grok_turns(row.get("turns")),
        periods=periods,
        before=session.read_through,
    )
    if pending := row.get("pending"):
        # Sent again, a batch gives the total it first gave.
        first = (pending.get("carried") or {}).get("counted", [])
        shown = [prompt for prompt in shown if prompt in first]
    if not shown:
        return piece
    return replace(
        piece,
        total_tokens=sum(tokens[prompt][0] for prompt in shown),
        model_name=tokens[shown[-1]][1],
        carried={**(piece.carried or {}), "counted": [*counted, *shown]},
    )


def _grok_copy_end(session: Session, data: bytes) -> int | None:
    """Where the opening lines a fork shares with its parent's log end, or None before
    it adds any. Both can go on alike, so its first prompt's position is the limit."""
    row = session.row
    parent = _grok_parent(session)
    if parent is None:
        return 0
    turns = row.get("turns")
    if not turns and not row.get("ending"):
        return None
    same, calls = 0, set[str]()
    # `/fork` can move to a worktree, whose logs are in another project folder.
    logs = f"agent-host/projects/*/agent-transcripts/{parent}/{parent}.jsonl"
    for log in session.root.glob(logs):
        with suppress(OSError), open_confined_bytes(log, root=session.root) as stream:
            log_data = stream.read()
            same = max(same, len(os.path.commonprefix([data, log_data])))
            calls |= extract_grok_call_ids(log_data)
    # Review, invalid, raised three times: "a first prompt that names no log gives 0".
    # Grok 2.0.25 names none only before the log exists, and a fork starts with one. If
    # it ever did, the whole log would go out, with nothing lost. A None comes only from
    # a read that also sent the copied prompt, after which nothing gets here again.
    limit = turns[0][0] if turns else len(data)
    end = data.rfind(b"\n", 0, min(same, limit)) + 1
    # A reply the parent was still writing can differ in its log, but not in its calls.
    # Review, invalid: "its log can be read half written". Grok 2.0.25 swaps in a whole
    # new file each time, and 408,077 reads during four turns met no partial line.
    stop = data.find(b"\n", end, limit) + 1
    if calls & extract_grok_call_ids(data[end:stop]):
        end = stop
    return end if end < len(data) else None


def _grok_read_group(
    lead: Session, target: Destination, load_session: SessionLoader
) -> list[tuple[Session, bytes]]:
    """Read the file first, then recheck switches before projecting."""
    del load_session
    logs = lead.row.get("files", {}).get(lead.row["session"], [])
    if not logs:
        return []
    lead.file, lead.earlier = lead.root / logs[-1], ()
    try:
        with open_confined_bytes(lead.file, root=lead.root) as stream:
            row = lead.row
            spans = row.get("grok_spans")
            start = min(spans[-1][0], row["offset"]) if spans else 0
            stream.seek(start)
            data = stream.read()
            if lead.unread:
                end = _grok_copy_end(lead, data)
                if end is None:
                    return []
                if end:
                    lead.skip_copy(end)
            cut = _grok_changed(row, start, data)
            if start and cut is not None:
                start = stream.seek(0)
                data = stream.read()
                cut = _grok_changed(row, start, data)
    except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
        return []
    target.check_periods()
    lead.read_window = (start, data)
    previous = row["offset"]
    if cut is not None:
        with lead.record_refusal():
            _grok_recover(lead, target, data, cut)
        if row.get("pending"):
            return []
    elif not spans and row["offset"]:
        _grok_checkpoint(lead, row["offset"], [])
    _grok_bind_marks(lead, target.periods, cut)
    if cut is not None:
        lead.save()
        _grok_confirm_steps(lead, data[previous : row["offset"]])
    stop = lead.read_through - start if lead.read_through is not None else None
    return [(lead, data[row["offset"] - start : stop])]


def _grok_matched_turns(
    session: Session, periods: TracingPeriods
) -> list[GrokTurnEntry]:
    """Anchor a matched mark inside its user line, away from a shared endpoint."""
    row = session.row
    if "grok_marks" not in row:
        return []
    continued = {}
    if periods.boundaries and session.read_window:
        start, data = session.read_window
        users = {p: end for p, end, _ in grok_prompts(data, start)}
        visible = {p for p, replied, _, _ in row.get("grok_spans", []) if replied}
        continued = {
            p: end
            for p, end in users.items()
            if p not in visible and end < start + len(data) and end not in users
        }
    entries = []
    for entry, mark in zip(row["turns"], row["grok_marks"], strict=True):
        if isinstance(mark, list):
            mark = mark[0]
        if not isinstance(mark, int):
            continue
        stop = entry[2]
        if (
            mark in continued
            and stop is not None
            and periods.boundaries[-1] > stop
            and row.get("grok_stops", {}).get(str(stop), 0) <= continued[mark]
        ):
            # A reply after an empty Stop could belong to an identical private resubmit.
            entry = [*entry[:2], None, *entry[3:]]
        entries.append([mark + 1, *entry[1:]])
    return _grok_turns(entries)


def _grok_project_stateful(
    session: Session, data: bytes, options: dict[str, Any]
) -> SessionPiece:
    """Project unread Grok JSONL bytes with pending masked results and turn entries."""
    row = session.row
    # A batch still awaiting its receipt is rebuilt with the cancels it first had.
    if not row.get("pending"):
        row["cancels"] = _grok_load_cancels(session)
    # A server rewind rereads the file after the request, possibly after a cut.
    first = row.get("copy_end", 0)
    if (
        row["offset"] == first
        and not row.get("pending")
        and (window := session.read_window)
        and (window[0] > first or window[1][first - window[0] :] != data)
    ):
        session.read_window = (first, data)
        cut = _grok_changed(row, first, data)
        _grok_bind_marks(session, options["periods"], cut)
    step_ends: list[int] = []
    piece = project_grok_session(
        data,
        **options,
        step_ends=step_ends,
        exact_turns=True,
        results=_grok_load_results(session),
        turns=_grok_matched_turns(session, options["periods"]),
        base_offset=row["offset"],
        cancels=row.get("cancels"),
    )
    if piece.consumed and "next_step_id" in options:
        _grok_checkpoint(session, row["offset"] + piece.consumed, step_ends)
    return _grok_count(session, piece, options["periods"])


def _grok_confirm_steps(session: Session, consumed_bytes: bytes) -> None:
    """Delete confirmed/dropped results; marks advance atomically via `carried`."""
    if not consumed_bytes:
        return
    # Review (SETTINGS-FILE): confirmed results are deleted on confirm rather than
    # kept on disk for a rare DB restore; a 409 rewind replays visible turns with
    # [no output recorded] while kept turn entries preserve off-period privacy.
    for call_id in extract_grok_call_ids(consumed_bytes):
        _grok_result_path(session, call_id).unlink(missing_ok=True)


def _grok_cleanup_results(session: Session) -> None:
    """Delete leftover tool results and cancels once the session end is confirmed."""
    for kind in ("results", "cancels"):
        folder = session.state_dir / kind
        if not folder.is_dir():
            continue
        for item in folder.glob("*.json"):
            item.unlink(missing_ok=True)
        with suppress(OSError):
            folder.rmdir()


def _grok_add_hooks() -> tuple[Path, str]:
    """Add our handlers to `$GROK_HOME/hooks/standardenvs.json` cleanly."""
    # SessionEnd waits (timeout 10s) before Grok's daemon reaps children;
    # prompt and stop hooks measure the transcript before detaching.
    capture = [_GROK_EVENTS[name] for name in POS_CAPTURE["grok"]["events"]]
    return _merge_command_hooks(
        _grok_home() / "hooks" / "standardenvs.json",
        "grok",
        _GROK_HOOKS,
        "Grok",
        event_flags={
            **dict.fromkeys(capture, "--capture-pos"),
            "SessionEnd": "--wait",
        },
    )


def _grok_prompt_time(
    event: dict[str, Any], row: dict[str, Any], start: int, stop: int
) -> float | Literal["pending"] | None:
    """Match a Grok user record to its saved UserPromptSubmit hook timestamp."""
    msg = event.get("message")
    if (
        event.get("role") != "user"
        or not isinstance(msg, dict)
        or not _content_text(msg.get("content"), ("text",))
    ):
        return None
    turns = _grok_turns(row.get("turns"))
    return max(
        (e.prompt_ts for e in turns if start <= e.pos <= stop), default="pending"
    )


GROK = WorkflowCli(
    name="grok",
    home=_grok_home,
    accept_hook=_grok_accept_hook,
    read_group=_grok_read_group,
    project_session=project_grok_session,
    add_hooks=_grok_add_hooks,
    approval=(
        "Grok sends nothing until you trust the project folder: open Grok in this "
        "project and accept the folder trust prompt, run /hooks-trust, or start "
        "Grok with --trust."
    ),
    note_wake=_grok_note_wake,
    record_hook=_grok_record_hook,
    record_off_hook=_grok_record_off_hook,
    project_stateful=_grok_project_stateful,
    on_confirmed=_grok_confirm_steps,
    on_ended=_grok_cleanup_results,
    session_env_vars=("GROK_SESSION_ID",),
    prompt_time=_grok_prompt_time,
)

WORKFLOW_CLIS: dict[str, WorkflowCli] = {
    row.name: row for row in (CLAUDE_CODE, CODEX, ANTIGRAVITY, PI, GROK)
}
