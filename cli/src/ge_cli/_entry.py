"""Dispatch the workflow hook before importing the rest of the CLI."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ge_cli import COMMAND, COMMAND_NAMES

if TYPE_CHECKING:
    from pathlib import Path

#: CLIs that can run every terminal's hooks in one shared server, with the variables of
#: the terminal that started it, and the first argument that server is started with.
#: Review #4352 (5018645374): its tools run there too, so a variable only another
#: terminal has never reaches their output.
SHARED_SERVERS = {"codex": "app-server", "antigravity": "server"}
#: What a caller with no terminal keeps if the pair is set: where to send, not who.
_PAIR = ("SE_WORKFLOW_KEY", "SE_WORKFLOW_URL")
_CONNECTION = ("SE_WORKFLOW_ID", *_PAIR)
_PS, _PROC = "/bin/ps", "/proc"
_SHELLS = frozenset({"bash", "dash", "fish", "ksh", "sh", "zsh"})
DEFAULT_CLI = "claude-code"

#: Per-CLI data for measuring confined transcript byte size before detaching.
#: Adding another CLI needs only a row here.
POS_CAPTURE: dict[str, dict[str, Any]] = {
    "grok": {
        "event_keys": ("hookEventName", "hook_event_name"),
        "events": frozenset(
            {"userpromptsubmit", "stop", "stopcancelled", "stopfailure"}
        ),
        "id_keys": ("sessionId", "session_id"),
        "path_keys": ("transcriptPath", "transcript_path"),
        "home_env": "GROK_HOME",
        "default_home": (".grok",),
        "pattern": (
            "agent-host",
            "projects",
            "*",
            "agent-transcripts",
            "{id}",
            "{id}.jsonl",
        ),
        "wake_key": "pos",
        # Review #4499 (5033370611), invalid. Both Grok readers default a
        # missing Stop size to zero. Neither proves a reply preceded a switch.
        "missing_pos": 0,
    },
    "antigravity": {
        "event_keys": ("hookEventName",),
        "events": frozenset({"stop"}),
        "require": {"fullyIdle": True},
        "id_keys": ("conversationId",),
        "path_keys": ("transcriptPath",),
        "cwd_key": "cwd",
        "home_env": None,
        "default_home": (".gemini", "antigravity-cli"),
        "settings_home": (".gemini", "config"),
        "pattern": (
            "brain",
            "{id}",
            ".system_generated",
            "logs",
            "transcript_full.jsonl",
        ),
        "wake_key": "idle_boundary",
        "capture_generation": True,
    },
}


#: Where each CLI's hook shows a refused key: its names for the event and the session.
#: Antigravity has no row: there only `se workflow status` says why.
_PROMPT_OR_END = {
    "event_keys": ("hook_event_name",),
    "events": frozenset({"userpromptsubmit", "stop"}),
    "id_keys": ("session_id",),
}
NOTICE_ROWS: dict[str, dict[str, Any]] = {
    **dict.fromkeys((DEFAULT_CLI, "codex"), _PROMPT_OR_END),
    "grok": {
        **_PROMPT_OR_END,
        "event_keys": ("hookEventName", "hook_event_name"),
        "id_keys": ("sessionId", "session_id"),
    },
    "pi": {**_PROMPT_OR_END, "event_keys": ("event",), "events": {"turnend"}},
}
_NOT_SENT = (
    f"so this session's trace is not being sent. Run: {COMMAND} workflow status --check"
)
#: What the session is told, by the server's status. No other failure says anything.
NOTICES = {
    401: f"Standard Environments did not accept this workflow key, {_NOT_SENT}",
    403: (
        "Standard Environments says this key does not open this workflow (the workflow "
        f"was deleted, or the key is for another one), {_NOT_SENT}"
    ),
}


def config_dirs() -> list[str]:
    """The folders a login is read from, newest name first: only the first
    `<NAME>_CONFIG_HOME` that is set, else `~/.config/<name>` for each name."""
    for name in COMMAND_NAMES:
        # Review note (PR 1455): a set home is read alone, with no fallback to
        # `~/.config/ge`. Tests and CI set it to keep the real login out of reach,
        # and before this PR no `SE_CONFIG_HOME` existed, so no stored login is lost.
        if folder := os.environ.get(f"{name.upper()}_CONFIG_HOME"):
            return [folder]
    # No `pathlib`: hooks pass here, and importing it takes milliseconds.
    if (home := os.path.expanduser("~")) == "~":
        raise RuntimeError("Could not determine home directory.")
    return [os.path.join(home, ".config", name) for name in COMMAND_NAMES]


def _notice_folder() -> str:
    """Where this user's refusals wait to be shown."""
    return os.path.join(config_dirs()[0], "workflows", "notices")


def notice_marker(cli: str, session: str) -> str | None:
    """Where a refusal of *cli*'s *session* waits (`.pending`) and is kept once shown
    (`.shown`), or None for a CLI that shows none."""
    if cli not in NOTICE_ROWS:
        return None
    import hashlib
    import json

    name = hashlib.sha256(json.dumps([cli, session]).encode()).hexdigest()
    return os.path.join(_notice_folder(), name)


def _show_notice(cli: str, raw: bytes) -> None:
    """Print a waiting refusal once, at a prompt or turn end of its own session."""
    import json

    row, event = NOTICE_ROWS[cli], json.loads(raw)
    kind = _first_str(event, row["event_keys"]) or ""
    session = _first_str(event, row["id_keys"])
    # A subagent's event names the lead as its session, but is not the lead's own.
    other = event.get("agent_id") not in (None, "", session)
    if not session or other or kind.replace("_", "").lower() not in row["events"]:
        return
    marker = notice_marker(cli, session)
    shown = ""
    with suppress(FileNotFoundError), open(f"{marker}.shown") as last:
        shown = last.read()
    # Only one of two hooks can move it; os.write leaves nothing for exit to flush.
    # A send may replace it before the move, so the status is read from what moved.
    os.replace(f"{marker}.pending", f"{marker}.shown")
    with open(f"{marker}.shown") as moved:
        status = moved.read()
    if status != shown:
        os.write(1, json.dumps({"systemMessage": NOTICES[int(status)]}).encode())


def cli_home(cli: str) -> Path:
    """Return *cli*'s configured home folder as the user spells it."""
    from pathlib import Path

    spec = POS_CAPTURE[cli]
    env_name = spec.get("home_env")
    raw = os.environ.get(env_name) if env_name else None
    return (
        Path(raw) if raw else Path.home().joinpath(*spec["default_home"])
    ).absolute()


def cli_settings_home(cli: str) -> Path:
    """Return *cli*'s user settings folder as configured in `POS_CAPTURE`."""
    from pathlib import Path

    return Path.home().joinpath(*POS_CAPTURE[cli]["settings_home"]).absolute()


def cli_transcript_rel(
    cli: str, raw: str, name: str, homes: tuple[Path, Path]
) -> str | None:
    """Return *raw* relative to a home in *homes* when it matches *cli*'s layout."""
    from pathlib import Path

    if Path(name).name != name or name in (".", ".."):
        return None
    pattern: tuple[str, ...] = POS_CAPTURE[cli]["pattern"]
    path = Path(raw)
    for home in homes:
        if not path.is_relative_to(home):
            continue
        rel = path.relative_to(home)
        if len(rel.parts) != len(pattern) or ".." in rel.parts:
            continue
        if all(
            (
                part not in ("", ".", "..")
                if expected == "*"
                else part == expected.replace("{id}", name)
            )
            for part, expected in zip(rel.parts, pattern, strict=True)
        ):
            return rel.as_posix()
    return None


def confined_file_size(
    root: Path, rel: str | None, *, missing: int | None = None
) -> int | None:
    """Return *rel*'s confined byte size under *root*, or *missing* if absent."""
    if not rel:
        return None
    from ge_cli_core.harbor.safe_read import (
        ConfinedReadRefusedError,
        open_confined_bytes,
    )

    try:
        with open_confined_bytes(root / rel, root=root) as stream:
            return stream.seek(0, os.SEEK_END)
    except FileNotFoundError:
        return missing
    except (ConfinedReadRefusedError, NotADirectoryError, OSError):
        return None


def _first_str(event: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    """Return the first non-empty string under *keys* in *event*."""
    for key in keys:
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _read_stdin_bytes() -> bytes | None:
    """Read raw bytes from stdin when readable, or None if unavailable or empty."""
    try:
        stream = getattr(sys.stdin, "buffer", None)
        data = stream.read() if stream is not None else sys.stdin.read().encode("utf-8")
    except (AttributeError, OSError, UnicodeError, ValueError):
        return None
    return data if isinstance(data, bytes) and data else None


def hook_cwd(event: dict[str, Any], cwd_key: str | None) -> Path | None:
    """Return the project directory for *event*, or None if *cwd_key* is unusable."""
    from pathlib import Path

    if cwd_key is None:
        return Path.cwd()
    raw = event.get(cwd_key)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else None


def _capture_generation(cli: str, project_cwd: Path) -> tuple[int, float | None] | None:
    """Read *project_cwd*'s current switch count and reset time before detach."""
    from ge_cli import _workflow_state as state

    try:
        state.require_supported()
        project = state.project_for(state.project_config(project_cwd))
        if "settings_home" in POS_CAPTURE.get(cli, {}):
            settings = state.Settings.read_home(cli, cli_settings_home(cli))
            boundaries, _ = settings.boundaries(project)
        else:
            boundaries, _ = state.off_boundaries(project)
        return len(boundaries), state.reset_from_boundaries(boundaries)
    except (OSError, ValueError):
        return None


def _capture_hook(cli: str, raw: bytes) -> tuple[int | None, int | None, float | None]:
    """Measure *cli*'s confined transcript size, switch count and reset time."""
    import json

    from ge_cli_core.harbor.safe_read import (
        ConfinedReadRefusedError,
        resolve_chosen_root,
    )

    spec = POS_CAPTURE.get(cli)
    if spec is None:
        return None, None, None
    try:
        event = json.loads(raw)
    except (ValueError, TypeError):
        return None, None, None
    if not isinstance(event, dict):
        return None, None, None
    kind = _first_str(event, spec["event_keys"])
    if not kind or kind.replace("_", "").lower() not in spec["events"]:
        return None, None, None
    if any(
        event.get(key) is not expected
        for key, expected in spec.get("require", {}).items()
    ):
        return None, None, None
    cwd_key = spec.get("cwd_key")
    project_cwd = hook_cwd(event, cwd_key) if cwd_key is not None else None
    if cwd_key is not None and project_cwd is None:
        return None, None, None
    name = _first_str(event, spec["id_keys"])
    if not name:
        return None, None, None
    raw_path = next((event[key] for key in spec["path_keys"] if key in event), None)
    if raw_path is None:
        pos = spec.get("missing_pos")
    elif not isinstance(raw_path, str):
        return None, None, None
    else:
        chosen = cli_home(cli)
        try:
            root = resolve_chosen_root(chosen)
        except (ConfinedReadRefusedError, OSError):
            return None, None, None
        rel = cli_transcript_rel(cli, raw_path, name, (chosen, root))
        if rel is None:
            return None, None, None
        pos = confined_file_size(root, rel, missing=spec.get("missing_pos"))
    if pos is None:
        return None, None, None
    generation: int | None = None
    reset: float | None = None
    if spec.get("capture_generation"):
        gen_cwd = project_cwd if project_cwd is not None else hook_cwd(event, None)
        captured = _capture_generation(cli, gen_cwd) if gen_cwd is not None else None
        if captured is not None:
            generation, reset = captured
    return pos, generation, reset


def _caller(pid: str) -> list[str]:
    """The parent, terminal and command of *pid*, from `/proc` if there is no `ps`."""
    try:
        # By full path, as PATH can put a project's folder first. The wait is short
        # because Codex waits for this hook, at its exit for three seconds at most.
        return subprocess.run(
            [_PS, "-ww", "-o", "ppid=,tty=,args=", "-p", pid],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=0.5,
            check=True,
        ).stdout.split()
    except FileNotFoundError:
        with open(f"{_PROC}/{pid}/stat", "rb") as stat:
            # The name before the last `)` can hold spaces. Terminal 0 is none.
            _, parent, _, _, tty, *_ = stat.read().rpartition(b")")[2].decode().split()
        with open(f"{_PROC}/{pid}/cmdline", "rb") as cmdline:
            command = cmdline.read().split(b"\0")[:-1]
        return [parent, "?" if tty == "0" else tty, *map(os.fsdecode, command)]


def _in_own_terminal(server: str) -> bool | None:
    """Whether the first caller that is not a shell has a terminal, or None for the
    *server* or an unreadable caller: its variables may be another session's."""
    pid, program = str(os.getppid()), "sh"
    try:
        while os.path.basename(program).lstrip("-") in _SHELLS:
            pid, tty, program, *arguments = _caller(pid)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if arguments[:1] == [server]:
        return None
    # Review, shown invalid: "a headless codex exec loses its named run". It is meant to
    # (STA-1146): a helper started from a seat's shell must not show as that seat, so it
    # keeps at most the connection. No terminal is ? in `ps` on Linux and ?? on macOS.
    return not tty.startswith("?")


def launch_hook(
    cli: str | None = None,
    *,
    wait: bool = False,
    capture_pos: bool = False,
    session_start: bool = False,
) -> None:
    """Detach the uploader for *cli*; print only asked-for context or a notice."""
    with suppress(Exception):
        # The agent goes on once this hook returns, so only a time taken here is
        # before its next line. One word, as an older worker reads any other as a CLI.
        at = f"--at={time.time()}"
        server = SHARED_SERVERS.get(cli or "")
        if server and not (terminal := _in_own_terminal(server)):
            paired = all(os.environ.get(name, "").strip() for name in _PAIR)
            kept = _CONNECTION if terminal is False and paired else ()
            for name in list(os.environ):
                if name.startswith("SE_WORKFLOW_") and name not in kept:
                    del os.environ[name]
        reads = session_start or (capture_pos and cli in POS_CAPTURE)
        notify, shows = False, cli or DEFAULT_CLI
        if shows in NOTICE_ROWS:
            # Review (PR 4660), not built: shown markers stay, as listing 10,000 of
            # them took 2.9 ms (median of 20, 2026-12-24).
            with suppress(Exception), os.scandir(_notice_folder()) as files:
                notify = any(file.name.endswith(".pending") for file in files)
        raw = _read_stdin_bytes() if reads or notify else None
        if session_start and raw is not None:
            from ge_cli import _workflow_cli as registry

            with suppress(Exception):
                if line := registry.session_start_output(cli, raw):
                    os.write(1, f"{line}\n".encode())
            row = registry.WORKFLOW_CLIS.get(cli or registry.DEFAULT_CLI)
            if row and not row.session_start_uploads:
                return
        pos, generation, reset = (
            _capture_hook(cli, raw)
            if reads and raw is not None and cli is not None
            else (None, None, None)
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-PE",
                "-m",
                "ge_cli._workflow_upload",
                *([cli] if cli else []),
                *(["--wait"] if wait else []),
                at,
                *(["--pos", str(pos)] if pos is not None else []),
                *(["--generation", str(generation)] if generation is not None else []),
                *(["--reset", repr(reset)] if reset is not None else []),
            ],
            stdin=subprocess.PIPE if raw is not None else None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if raw is not None and (pipe := getattr(proc, "stdin", None)) is not None:
            try:
                pipe.write(raw)
            finally:
                pipe.close()
        if notify and raw is not None:
            with suppress(Exception):
                _show_notice(shows, raw)
        if wait:
            proc.wait()


def main() -> None:
    """Run the fast hook path or load the ordinary CLI."""
    match sys.argv[1:]:
        case ["workflow", "hook"]:
            return launch_hook()
        case ["workflow", "hook", "--session-start"]:
            return launch_hook(session_start=True)
        case ["workflow", "hook", cli] if not cli.startswith("-"):
            return launch_hook(cli)
        case ["workflow", "hook", cli, "--wait"] if not cli.startswith("-"):
            return launch_hook(cli, wait=True)
        case ["workflow", "hook", cli, "--capture-pos"] if not cli.startswith("-"):
            return launch_hook(cli, capture_pos=True)
        case ["workflow", "hook", cli, "--session-start"] if not cli.startswith("-"):
            return launch_hook(cli, session_start=True)
    from ge_cli.main import app

    app()
