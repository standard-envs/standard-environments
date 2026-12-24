"""Pi sessions reach their workflow live, from made-up files and hook envelopes."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli.main import app
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
OTHER = "87654321-4321-4321-8321-cba987654321"
KEY = "mapped-workflow-fixture-key"
URL = "https://example.test/api"
SESSION = "01a29d61-4f65-7706-ba8b-d6b1d009939e"
OTHER_SESSION = "01a29d62-6a92-7706-ba8b-d6b288a57014"
USAGE = {
    "input": 10,
    "output": 5,
    "cacheRead": 2,
    "cacheWrite": 1,
    "reasoning": 3,
    "totalTokens": 18,
}
METRICS = {
    "prompt_tokens": 13,
    "completion_tokens": 5,
    "cached_tokens": 2,
    "extra": {"cache_creation_input_tokens": 1, "reasoning_tokens": 3},
}
EPOCH = datetime(2026, 12, 22, tzinfo=UTC).timestamp()


class Pi:
    """A scratch Pi home and session folder with made-up session files."""

    def __init__(self, tmp_path: Path) -> None:
        """Use *tmp_path* for the agent home and session directory."""
        self.home = tmp_path / "pi"
        self.sessions = tmp_path / "sessions"
        self.counts: dict[Path, int] = {}

    def file(
        self,
        name: str = SESSION,
        *,
        folder: str | None = None,
        stamp: str = "2026-12-22T10-52-09-957Z",
    ) -> Path:
        """The session file Pi keeps for *name* in the custom or default folder."""
        base = self.sessions / folder if folder else self.sessions
        return base / f"{stamp}_{name}.jsonl"

    def _next_ts(self, path: Path) -> str:
        """A made-up timestamp after the header."""
        count = self.counts.get(path, 0)
        self.counts[path] = count + 1
        return f"2026-12-22T10:52:{10 + count:02d}.000Z"

    def header(
        self,
        path: Path,
        name: str = SESSION,
        *,
        timestamp: str = "2026-12-22T10:52:09.957Z",
        parent: str | None = None,
    ) -> None:
        """Write the session header."""
        record: dict[str, Any] = {
            "type": "session",
            "version": 3,
            "id": name,
            "timestamp": timestamp,
            "cwd": "/example/project",
        }
        if parent is not None:
            record["parentSession"] = parent
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record) + "\n")
        self.counts[path] = 0

    def add(
        self,
        path: Path,
        kind: str,
        *,
        timestamp: str | None = None,
        **fields: Any,
    ) -> None:
        """Append one complete record."""
        timestamp = timestamp or self._next_ts(path)
        count = self.counts.get(path, 0) + 1
        self.counts[path] = count
        record = {
            "type": kind,
            "id": f"e{count}",
            "parentId": None if count == 1 else f"e{count - 1}",
            "timestamp": timestamp,
            **fields,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps(record) + "\n")

    def user(self, path: Path, text: str, *, timestamp: str | None = None) -> None:
        """Append one user text message."""
        self.add(
            path,
            "message",
            timestamp=timestamp,
            message={"role": "user", "content": [{"type": "text", "text": text}]},
        )

    def assistant(
        self,
        path: Path,
        text: str = "",
        *,
        timestamp: str | None = None,
        usage: dict[str, Any] | None = USAGE,
        calls: list[tuple[str, str, dict[str, Any]]] | None = None,
    ) -> None:
        """Append one assistant message."""
        blocks: list[dict[str, Any]] = []
        if text:
            blocks.append({"type": "text", "text": text})
        for call_id, name, arguments in calls or []:
            blocks.append(
                {
                    "type": "toolCall",
                    "id": call_id,
                    "name": name,
                    "arguments": arguments,
                }
            )
        message: dict[str, Any] = {
            "role": "assistant",
            "content": blocks,
            "model": "made-up-model",
            "stopReason": "toolUse" if calls else "stop",
        }
        if usage is not None:
            message["usage"] = dict(usage)
        self.add(path, "message", timestamp=timestamp, message=message)

    def result(
        self,
        path: Path,
        call_id: str,
        text: str,
        *,
        timestamp: str | None = None,
        error: bool = False,
    ) -> None:
        """Append one tool result message."""
        self.add(
            path,
            "message",
            timestamp=timestamp,
            message={
                "role": "toolResult",
                "toolCallId": call_id,
                "toolName": "bash",
                "content": [{"type": "text", "text": text}],
                "isError": error,
            },
        )

    def hook(
        self,
        kind: str,
        path: Path | None,
        *,
        name: str = SESSION,
        reason: str | None = None,
    ) -> None:
        """Deliver one extension envelope to the uploader."""
        from ge_cli._workflow_upload import upload

        event: dict[str, Any] = {
            "event": kind,
            "session_id": name,
            "session_file": str(path) if path else None,
        }
        if reason is not None:
            event["reason"] = reason
        upload(event, cli="pi")


def _answer_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the server that `connect` asks about the workflow and its key."""

    def answer(request: httpx.Request) -> httpx.Response:
        """Reply to the check for the workflow named in the path."""
        workflow = request.url.path.rsplit("/", 1)[-1]
        assert (request.method, workflow) == ("GET", WORKFLOW)
        return httpx.Response(
            200, json={"workflow_id": WORKFLOW, "name": "made-up workflow"}
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Connect a scratch project with Pi's scratch home and session folders."""
    folder = tmp_path / "project"
    (folder / ".se").mkdir(parents=True)
    (folder / ".se" / "workflow.json").write_text(json.dumps({"workflow_id": WORKFLOW}))
    monkeypatch.chdir(folder)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "sessions"))
    for name in (
        *PROVIDER_CREDENTIAL_ENV_NAMES,
        "SE_WORKFLOW_ID",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url=URL, key="login-key-never-sent"))
    for workflow in (WORKFLOW, OTHER):
        key = state.key_path(workflow)
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text(KEY)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    _answer_check(monkeypatch)
    return folder


@pytest.fixture
def pi(tmp_path: Path, project: Path) -> Pi:
    """A scratch Pi layout under the connected project's temp root."""
    del project
    return Pi(tmp_path)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any], str]]:
    """Capture requests behind a server that keeps each session's step count."""
    requests: list[tuple[str, dict[str, Any], str]] = []
    counts: dict[tuple[str, str], int] = {}

    def accept(request: httpx.Request) -> httpx.Response:
        """Accept connect checks, batches and ends as the platform does."""
        if request.method == "GET":
            workflow = request.url.path.rsplit("/", 1)[-1]
            assert workflow == WORKFLOW
            return httpx.Response(
                200, json={"workflow_id": WORKFLOW, "name": "made-up workflow"}
            )
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        workflow = request.url.path.split("/")[-2]
        requests.append((route, body, workflow))
        if route == "end":
            return httpx.Response(200, json={"run_id": str(uuid4()), "ended_at": "now"})
        key = (workflow, body["session"])
        for step in body["steps"]:
            assert step["step_id"] == counts.get(key, 0) + 1
            counts[key] = step["step_id"]
        return httpx.Response(
            200,
            json=dict(
                stored=True,
                last_batch=body["batch"],
                last_step_id=counts.get(key, 0),
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    return requests


def _shown(
    sent: list[tuple[str, dict[str, Any], str]],
    session: str,
    workflow: str = WORKFLOW,
) -> list[str]:
    """Every message the page has for *session* in *workflow*."""
    return [
        step["message"]
        for route, body, seen in sent
        if route == "batches" and body["session"] == session and seen == workflow
        for step in body["steps"]
    ]


def _connect(*options: str) -> Any:
    """Connect the current project, answering the key prompt."""
    return CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW, *options], input=f"{KEY}\n"
    )


def _payload(
    path: Path | None,
    *,
    kind: str = "turn_end",
    name: str = SESSION,
    reason: Any = None,
) -> dict[str, Any]:
    """One extension envelope."""
    event: dict[str, Any] = {
        "event": kind,
        "session_id": name,
        "session_file": str(path) if path else None,
    }
    if reason is not None:
        event["reason"] = reason
    return event


def test_extension_text_registers_five_handlers_and_skips_no_session(
    pi: Pi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installed extension spawns hooks and asks for the start rule once."""
    from ge_cli._workflow_cli import WORKFLOW_CLIS

    row = WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    path, content = row.add_hooks()
    assert path == pi.home / "extensions" / "se-workflow.ts"
    assert content.count("pi.on(") == 5
    for event in (
        "session_start",
        "session_compact",
        "before_agent_start",
        "turn_end",
        "session_shutdown",
    ):
        assert f'pi.on("{event}"' in content
    from ge_cli import _workflow_cli

    assert json.dumps(_workflow_cli.hook_command("pi")) in content
    assert "--session-start" in content
    assert "timeout: 2000" in content
    assert 'spawn("se"' not in content
    assert "shell: true" in content
    assert "detached: true" in content
    assert "getSessionFile()" in content
    assert "if (!file) return undefined;" in content
    assert "session_file: file" in content
    assert "session_id: ctx.sessionManager.getSessionId()" in content
    assert "reason?: string" in content
    assert "await" not in content


def test_installed_extension_uses_the_connect_installation(
    pi: Pi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extension keeps the Python, package and user folder connect used."""
    from ge_cli import _workflow_cli

    install = tmp_path / "se install"
    install.mkdir()
    python = install / "python"
    user = install / "user base"
    monkeypatch.setattr(_workflow_cli.sys, "argv", [str(install / "se")])
    monkeypatch.setattr(_workflow_cli.sys, "executable", str(python))
    monkeypatch.setattr(_workflow_cli.site, "getuserbase", lambda: str(user))
    row = _workflow_cli.WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    path, content = row.add_hooks()
    assert path == pi.home / "extensions" / "se-workflow.ts"
    command = _workflow_cli.hook_command("pi")
    assert json.dumps(command) in content
    assert str(python) in command
    assert str(user) in command


def test_installed_extension_holds_hook_command_as_shell_command(
    pi: Pi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extension passes the whole prefixed hook_command line to a shell."""
    from ge_cli import _workflow_cli

    command = (
        f"PYTHONUSERBASE={shlex.quote(str(tmp_path / 'user base'))} "
        f"{shlex.quote(str(tmp_path / 'python tools' / 'python'))} "
        "-PE -m ge_cli workflow hook pi"
    )
    monkeypatch.setattr(_workflow_cli, "hook_command", lambda cli: command)
    row = _workflow_cli.WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    _, content = row.add_hooks()
    assert f"spawn({json.dumps(command)}, {{" in content
    assert "shell: true" in content
    assert "detached: true" in content


def test_connect_installs_only_our_extension_and_is_idempotent(
    pi: Pi, project: Path
) -> None:
    """Connect writes one extension, leaves other files byte-identical, and repeats."""
    extensions = pi.home / "extensions"
    extensions.mkdir(parents=True)
    other = extensions / "other.ts"
    other.write_text("export default function other() {}\n")
    settings = pi.home / "settings.json"
    settings.write_text('{"keep": true}\n')
    before_other, before_settings = other.read_bytes(), settings.read_bytes()

    first = _connect("--cli", "pi")
    assert first.exit_code == 0, first.output
    assert "Start Pi again" in first.output
    assert "/reload" in first.output
    path = extensions / "se-workflow.ts"
    assert path.is_file()
    from ge_cli import _workflow_cli

    content = path.read_bytes()
    assert json.dumps(_workflow_cli.hook_command("pi")).encode() in content
    assert other.read_bytes() == before_other
    assert settings.read_bytes() == before_settings
    assert json.loads((project / ".se" / "workflow.json").read_text()) == {
        "workflow_id": WORKFLOW
    }
    assert state.key_path(WORKFLOW).read_text() == KEY

    second = _connect("--cli", "pi")
    assert second.exit_code == 0, second.output
    assert path.read_bytes() == content
    assert other.read_bytes() == before_other
    assert settings.read_bytes() == before_settings


def test_connect_replaces_an_older_marked_copy_and_keeps_its_link(
    pi: Pi, tmp_path: Path
) -> None:
    """An older copy of our own file is replaced through a link and keeps its mode."""
    target = tmp_path / "dotfiles" / "se-workflow.ts"
    target.parent.mkdir(parents=True)
    target.write_text("// Managed by se workflow connect --cli pi.\nold\n")
    target.chmod(0o640)
    path = pi.home / "extensions" / "se-workflow.ts"
    path.parent.mkdir(parents=True)
    path.symlink_to(target)

    result = _connect("--cli", "pi")

    assert result.exit_code == 0, result.output
    assert path.is_symlink()
    from ge_cli import _workflow_cli

    assert "old" not in target.read_text()
    assert json.dumps(_workflow_cli.hook_command("pi")) in target.read_text()
    assert target.stat().st_mode & 0o777 == 0o640


def test_connect_refuses_a_foreign_file_at_our_extension_path(
    pi: Pi, project: Path
) -> None:
    """A foreign file at our path stops connect before the project or key changes."""
    path = pi.home / "extensions" / "se-workflow.ts"
    path.parent.mkdir(parents=True)
    path.write_text("foreign\n")
    project_file = project / ".se" / "workflow.json"
    project_file.write_text(json.dumps({"workflow_id": OTHER}))
    state.key_path(WORKFLOW).write_text("old-key")
    with state.tracing_switch(project, off=True):
        pass

    result = _connect("--cli", "pi")

    assert result.exit_code == 1
    assert "se-workflow.ts" in result.output
    assert path.read_text() == "foreign\n"
    assert json.loads(project_file.read_text()) == {"workflow_id": OTHER}
    assert state.key_path(WORKFLOW).read_text() == "old-key"
    assert state.off_periods(project).off


def test_connect_says_when_only_the_extension_failed(
    pi: Pi, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project is connected and the extension is not, and the message says both."""
    project_file = project / ".se" / "workflow.json"
    project_file.write_text(json.dumps({"workflow_id": OTHER}))
    replace = os.replace

    def refuse(source: str, target: Path) -> None:
        """Fail as a folder the user cannot write to does."""
        if Path(target).name == "se-workflow.ts":
            raise PermissionError(13, "Permission denied", str(target))
        replace(source, target)

    with monkeypatch.context() as locked:
        locked.setattr(os, "replace", refuse)
        result = _connect("--cli", "pi")
    assert result.exit_code == 1
    assert f"Connected workflow made-up workflow ({WORKFLOW})" in result.output
    assert "pi hooks were not added" in result.output
    assert json.loads(project_file.read_text()) == {"workflow_id": WORKFLOW}
    assert not (pi.home / "extensions" / "se-workflow.ts").exists()


def test_accept_hook_confines_paths_and_maps_wakes(
    pi: Pi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid envelopes map lifecycle events; invalid names and paths are refused."""
    from ge_cli._workflow_cli import _pi_accept_hook  # noqa: PLC2701

    path = pi.file()
    accepted = _pi_accept_hook(_payload(path, kind="session_start", reason="startup"))
    assert accepted is not None
    assert (accepted.root, accepted.file, accepted.session_id) == (
        pi.sessions.resolve(),
        path.resolve(),
        SESSION,
    )
    assert accepted.wake == {
        "kind": "SessionStart",
        "resume": False,
        "agent": None,
    }

    pi.header(path)
    existing = _pi_accept_hook(_payload(path, kind="session_start", reason="startup"))
    assert existing is not None and existing.wake["resume"] is True
    for reason, resume in (
        ("resume", True),
        ("reload", True),
        ("new", False),
        ("fork", False),
    ):
        wake = _pi_accept_hook(_payload(path, kind="session_start", reason=reason))
        assert wake is not None and wake.wake == {
            "kind": "SessionStart",
            "resume": resume,
            "agent": None,
        }
    stop = _pi_accept_hook(_payload(path, kind="turn_end"))
    assert stop is not None and stop.wake == {
        "kind": "Stop",
        "resume": False,
        "agent": None,
    }
    shutdown = _pi_accept_hook(_payload(path, kind="session_shutdown", reason="quit"))
    assert shutdown is not None and shutdown.wake == {
        "kind": "SessionEnd",
        "resume": False,
        "agent": None,
    }

    assert _pi_accept_hook(_payload(None)) is None
    assert _pi_accept_hook({"event": "turn_end", "session_id": SESSION}) is None
    assert _pi_accept_hook(_payload(path, kind="unknown")) is None
    assert _pi_accept_hook(_payload(path, name=OTHER_SESSION)) is None
    assert _pi_accept_hook(_payload(path, reason=3)) is None
    wrong_stamp = pi.sessions / f"_{SESSION}.jsonl"
    assert _pi_accept_hook(_payload(wrong_stamp)) is None
    wrong_folder = pi.sessions / "folder" / path.name
    assert _pi_accept_hook(_payload(wrong_folder)) is None
    traversal = pi.sessions / ".." / path.name
    assert _pi_accept_hook(_payload(traversal)) is None
    outside = pi.file(folder="--other--")
    assert _pi_accept_hook(_payload(outside)) is not None
    escaped = pi.sessions.parent / "elsewhere" / path.name
    assert _pi_accept_hook(_payload(escaped)) is None

    link = pi.sessions / f"2026-12-22T10-52-11-000Z_{SESSION}.jsonl"
    link.symlink_to(path)
    assert _pi_accept_hook(_payload(link)) is None
    folder_link = pi.sessions / "--folder-link--"
    folder_link.symlink_to(pi.sessions)
    assert _pi_accept_hook(_payload(folder_link / path.name)) is None

    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR")
    envless = pi.home / "sessions" / "--example-project--" / path.name
    accepted_envless = _pi_accept_hook(_payload(envless, kind="turn_end"))
    assert accepted_envless is not None
    assert accepted_envless.root == (pi.home / "sessions").resolve()


def test_linked_pi_session_folder_accepts_both_spellings_and_refuses_links_below(
    pi: Pi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked Pi folder accepts both spellings; a link below the root is refused."""
    from ge_cli._workflow_cli import _pi_accept_hook  # noqa: PLC2701

    real = tmp_path / "real-sessions"
    real.mkdir()
    linked = tmp_path / "linked-sessions"
    linked.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(linked))
    filename = f"2026-12-22T10-52-09-957Z_{SESSION}.jsonl"
    resolved = real / filename
    pi.header(resolved)
    through = linked / filename

    for path in (through, resolved):
        accepted = _pi_accept_hook(_payload(path, kind="turn_end"))
        assert accepted is not None
        assert (accepted.root, accepted.file) == (real.resolve(), resolved)

    linked_file = real / f"2026-12-22T10-52-10-000Z_{OTHER_SESSION}.jsonl"
    linked_file.symlink_to(resolved)
    assert (
        _pi_accept_hook(_payload(linked_file, name=OTHER_SESSION, kind="turn_end"))
        is None
    )


def test_turn_end_sends_once_with_pi_identity_and_metrics(
    pi: Pi, sent: list[tuple[str, dict[str, Any], str]]
) -> None:
    """A turn sends its user and assistant steps once with Pi's identity."""
    path = pi.file()
    pi.hook("session_start", path, reason="startup")
    assert not sent
    pi.header(path)
    pi.user(path, "made-up ask")
    pi.assistant(path, "made-up answer")

    pi.hook("turn_end", path)

    assert [route for route, _, _ in sent] == ["batches"]
    route, body, workflow = sent[0]
    assert workflow == WORKFLOW
    assert (body["cli"], body["run"], body["session"]) == ("pi", SESSION, SESSION)
    assert body["model_name"] == "made-up-model"
    assert body["total_tokens"] == 18
    assert [step["message"] for step in body["steps"]] == [
        "made-up ask",
        "made-up answer",
    ]
    assert body["steps"][1]["metrics"] == METRICS
    assert "agent_version" not in body

    pi.user(path, "more")
    pi.assistant(path, "again")
    pi.hook("turn_end", path)
    assert _shown(sent, SESSION) == ["made-up ask", "made-up answer", "more", "again"]
    assert [step["step_id"] for step in sent[1][1]["steps"]] == [3, 4]
    assert sent[1][1]["total_tokens"] == 36


def test_tool_call_stays_pending_between_hooks_and_then_sends_in_order(
    pi: Pi, sent: list[tuple[str, dict[str, Any], str]]
) -> None:
    """A hook between a tool call and its result sends only the user step."""
    path = pi.file()
    pi.header(path)
    pi.user(path, "go")
    pi.assistant(path, "looking", calls=[("c1", "bash", {"command": "ls"})])

    pi.hook("turn_end", path)
    assert _shown(sent, SESSION) == ["go"]

    pi.result(path, "c1", "made-up output")
    pi.assistant(path, "done")
    pi.hook("turn_end", path)
    assert _shown(sent, SESSION) == ["go", "looking", "done"]
    assert sent[1][1]["steps"][0]["observation"]["results"] == [
        {"source_call_id": "c1", "content": "made-up output"}
    ]
    assert [step["step_id"] for step in sent[1][1]["steps"]] == [2, 3]


def test_terminal_settings_reach_pi_uploads(
    pi: Pi, sent: list[tuple[str, dict[str, Any], str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extension hook sees the terminal's ID, named run, lane and seat."""
    monkeypatch.setenv("SE_WORKFLOW_ID", OTHER)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "made-up-run")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "made-up-lane")
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "made-up-seat")
    path = pi.file()
    pi.header(path)
    pi.user(path, "ask")
    pi.assistant(path, "answer")

    pi.hook("turn_end", path)

    assert [workflow for _, _, workflow in sent] == [OTHER]
    body = sent[0][1]
    assert (
        body["cli"],
        body["run"],
        body["lane"],
        body["seat"],
        body["session"],
    ) == ("pi", "made-up-run", "made-up-lane", "made-up-seat", SESSION)


def test_masking_and_only_the_named_file_is_read(
    pi: Pi, sent: list[tuple[str, dict[str, Any], str]]
) -> None:
    """Credential shapes are masked and a sibling session sends nothing."""
    shaped = "sk-ant-api03-" + "aB4x" * 16
    sibling = pi.file(OTHER_SESSION, stamp="2026-12-22T10-52-10-000Z")
    pi.header(sibling, OTHER_SESSION)
    pi.user(sibling, "sibling text must not appear")
    path = pi.file()
    pi.header(path)
    pi.user(path, f"prompt {KEY} and {shaped}")
    pi.assistant(path, "calling", calls=[("c1", "bash", {})])
    pi.result(path, "c1", f"tool output {shaped}")

    pi.hook("turn_end", path)

    body = sent[0][1]
    payload = json.dumps(body)
    assert KEY not in payload
    assert shaped not in payload
    assert "sibling text" not in payload
    assert "prompt" in payload and "tool output" in payload
    for state_path, saved in state.sessions(Path.cwd(), WORKFLOW):
        assert KEY not in state_path.read_text()
        assert saved["last_step_id"] == 2


def test_shutdown_ends_the_run_and_a_new_session_gets_its_own(
    pi: Pi, sent: list[tuple[str, dict[str, Any], str]]
) -> None:
    """Shutdown flushes and ends one session; /new starts a different run."""
    first = pi.file()
    pi.header(first)
    pi.user(first, "first ask")
    pi.assistant(first, "first answer")
    pi.hook("session_shutdown", first, reason="quit")
    assert [route for route, _, _ in sent] == ["batches", "end"]
    assert sent[1] == ("end", {"run": SESSION}, WORKFLOW)

    second = pi.file(OTHER_SESSION, stamp="2026-12-22T10-53-22-451Z")
    pi.hook("session_start", second, name=OTHER_SESSION, reason="new")
    pi.header(second, OTHER_SESSION)
    pi.user(second, "second ask")
    pi.assistant(second, "second answer")
    pi.hook("turn_end", second, name=OTHER_SESSION)
    assert _shown(sent, OTHER_SESSION) == ["second ask", "second answer"]
    pi.hook("session_shutdown", second, name=OTHER_SESSION, reason="quit")
    assert sent[-1] == ("end", {"run": OTHER_SESSION}, WORKFLOW)


def test_resume_reopens_the_run_and_no_shutdown_sends_no_end(
    pi: Pi, sent: list[tuple[str, dict[str, Any], str]]
) -> None:
    """A turn without shutdown leaves the run open; restart reopens it."""
    path = pi.file()
    pi.header(path)
    pi.user(path, "first")
    pi.assistant(path, "one")
    pi.hook("turn_end", path)
    assert [route for route, _, _ in sent] == ["batches"]

    pi.user(path, "second")
    pi.assistant(path, "two")
    pi.hook("session_shutdown", path, reason="quit")
    assert [route for route, _, _ in sent] == ["batches", "batches", "end"]
    assert sent[2] == ("end", {"run": SESSION}, WORKFLOW)

    pi.user(path, "third")
    pi.assistant(path, "three")
    pi.hook("session_start", path, reason="startup")
    assert _shown(sent, SESSION) == ["first", "one", "second", "two", "third", "three"]
    assert sent[-1][1]["reopen"] is True
    assert sent[-1][1]["batch"] == 3
    assert [route for route, _, _ in sent].count("end") == 1


def test_off_period_records_are_not_sent_after_reconnect(
    pi: Pi,
    sent: list[tuple[str, dict[str, Any], str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn written while off is omitted after reconnect; later turns send."""
    now = [EPOCH + 10]
    monkeypatch.setattr(time, "time", lambda: now[0])
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    path = pi.file()

    def stamp(offset: float) -> str:
        """An ISO timestamp *offset* seconds after the test epoch."""
        instant = datetime.fromtimestamp(EPOCH + offset, UTC)
        return instant.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    pi.header(path, timestamp=stamp(9))
    pi.user(path, "while off", timestamp=stamp(15))
    pi.assistant(path, "off answer", timestamp=stamp(16))
    pi.hook("turn_end", path)
    assert not sent

    now[0] = EPOCH + 20
    assert _connect().exit_code == 0
    pi.user(path, "after on", timestamp=stamp(25))
    pi.assistant(path, "on answer", timestamp=stamp(26))
    pi.hook("turn_end", path)

    assert _shown(sent, SESSION) == ["after on", "on answer"]
    [_, saved] = state.sessions(Path.cwd(), WORKFLOW)[0]
    assert saved["offset"] == path.stat().st_size


def test_tilde_env_paths_expand_only_home_and_home_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only '~' and '~/' expand in Pi directory env vars, matching Pi."""
    from ge_cli import _workflow_cli

    home = tmp_path / "home"
    home.mkdir()
    row = _workflow_cli.WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/custom/pi")
    path, _ = row.add_hooks()
    assert path == home / "custom" / "pi" / "extensions" / "se-workflow.ts"

    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~")
    path, _ = row.add_hooks()
    assert path == home / "extensions" / "se-workflow.ts"

    sessions = home / "custom" / "sessions"
    sessions.mkdir(parents=True)
    transcript = sessions / f"2026-12-22T10-52-00-000Z_{SESSION}.jsonl"
    transcript.write_text("")
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", "~/custom/sessions")
    accepted = _workflow_cli._pi_accept_hook(
        {
            "event": "turn_end",
            "session_id": SESSION,
            "session_file": str(transcript),
        }
    )
    assert accepted is not None and accepted.file == transcript

    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", "~other/sessions")
    assert _workflow_cli._pi_session_root() == Path.cwd() / "~other" / "sessions"


def test_extension_spawns_hook_in_ctx_cwd_and_skips_missing_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All three Pi handlers spawn in ctx.cwd and skip a missing cwd silently."""
    from ge_cli import _workflow_cli

    project_a = tmp_path / "project_a"
    project_b = tmp_path / "project_b"
    project_a.mkdir()
    project_b.mkdir()
    missing = tmp_path / "gone"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "spawned.jsonl"
    stub = tmp_path / "stub.mjs"
    stub.write_text(
        "import { appendFileSync, readFileSync } from 'node:fs';\n"
        "const env = JSON.parse(readFileSync(0, 'utf8'));\n"
        "const line = JSON.stringify({ cwd: process.cwd(), env });\n"
        f"appendFileSync({json.dumps(str(log_file))}, line + '\\n');\n"
    )
    command = f"node {shlex.quote(str(stub))}"
    monkeypatch.setattr(_workflow_cli, "hook_command", lambda cli: command)
    row = _workflow_cli.WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    _, content = row.add_hooks()
    ext = tmp_path / "se-workflow.ts"
    ext.write_text(content)
    driver = tmp_path / "driver.mjs"
    b_json = json.dumps(str(project_b))
    log_dir_json = json.dumps(str(log_dir))
    log_json = json.dumps(str(log_file))
    driver.write_text(
        "import { existsSync, readFileSync, watch } from 'node:fs';\n"
        f"import ext from {json.dumps(ext.as_uri())};\n"
        "const handlers = {};\n"
        "ext({ on(name, fn) { handlers[name] = fn; } });\n"
        "const makeCtx = (cwd) => ({ cwd, sessionManager: {\n"
        f"  getSessionFile: () => {json.dumps(str(project_b / 's.jsonl'))},\n"
        f"  getSessionId: () => {json.dumps(SESSION)},\n"
        "} });\n"
        f"const logFile = {log_json};\n"
        "const done = () => existsSync(logFile)\n"
        "  && readFileSync(logFile, 'utf8').trim().split('\\n').filter(Boolean)"
        ".length >= 3;\n"
        "const watcher = watch("
        f"{log_dir_json}, () => {{ if (done()) finish(0); }});\n"
        "const timer = setTimeout(() => finish(1), 10000);\n"
        "function finish(code) {\n"
        "  clearTimeout(timer);\n"
        "  watcher.close();\n"
        "  process.exit(code);\n"
        "}\n"
        f"handlers.turn_end({{}}, makeCtx({json.dumps(str(missing))}));\n"
        f"handlers.session_start({{ reason: 'resume' }}, makeCtx({b_json}));\n"
        f"handlers.turn_end({{}}, makeCtx({b_json}));\n"
        f"handlers.session_shutdown({{ reason: 'quit' }}, makeCtx({b_json}));\n"
        "if (done()) finish(0);\n"
    )
    run = subprocess.run(
        ["node", str(driver)], cwd=project_a, capture_output=True, text=True, check=True
    )
    assert run.returncode == 0
    rows = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert sorted(row["env"]["event"] for row in rows) == [
        "session_shutdown",
        "session_start",
        "turn_end",
    ]
    assert [row["cwd"] for row in rows] == [str(project_b)] * 3


@pytest.mark.parametrize(
    ("answers", "steps", "told", "calls"),
    [
        (["fail", "rule"], "ppp", [False, True, False], 2),
        (["fail", "fail", "rule"], "pppp", [False] * 4, 2),
        (["empty", "rule"], "ppp", [False] * 3, 1),
        (["rule", "rule"], "ppcp", [True, False, True], 2),
    ],
    ids=["retry-once", "stop-after-two", "nothing-to-say", "again-after-compaction"],
)
def test_extension_asks_for_the_start_rule_until_the_hook_answers(
    answers: list[str],
    steps: str,
    told: list[bool],
    calls: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed first call is asked once more; an answer, even empty, is final."""
    from ge_cli import _workflow_cli

    project = tmp_path / "project"
    project.mkdir()
    rule = {"message": {"customType": "se-workflow", "content": "x", "display": False}}
    bodies = {"fail": "exit 1", "empty": "exit 0", "rule": f"echo '{json.dumps(rule)}'"}
    log = tmp_path / "calls"
    log.write_text("")
    stub = tmp_path / "stub.sh"
    stub.write_text(
        # Read stdin as the real hook does, or Node can report a broken pipe.
        f"cat > /dev/null; pwd >> {shlex.quote(str(log))}\n"
        f"case $(wc -l < {shlex.quote(str(log))} | tr -d ' ') in\n"
        + "".join(f"{n}) {bodies[a]};;\n" for n, a in enumerate(answers, 1))
        + "esac\n"
    )
    command = f"sh {shlex.quote(str(stub))}"
    monkeypatch.setattr(_workflow_cli, "hook_command", lambda cli: command)
    row = _workflow_cli.WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    ext = tmp_path / "se-workflow.ts"
    ext.write_text(row.add_hooks()[1])
    ctx = {"cwd": str(project), "file": str(project / "s.jsonl"), "id": SESSION}
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f"import ext from {json.dumps(ext.as_uri())};\n"
        f"const c = {json.dumps(ctx)};\n"
        "const ctx = { cwd: c.cwd, sessionManager: {\n"
        "  getSessionFile: () => c.file, getSessionId: () => c.id } };\n"
        "const on = {};\n"
        "ext({ on(name, fn) { on[name] = fn; } });\n"
        "const told = [];\n"
        f"for (const step of {json.dumps(steps)}) {{\n"
        "  if (step === 'c') on.session_compact({}, ctx);\n"
        "  else told.push(on.before_agent_start({}, ctx) ?? null);\n"
        "}\n"
        "console.log(JSON.stringify(told));\n"
    )
    run = subprocess.run(
        ["node", str(driver)], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert json.loads(run.stdout) == [rule if yes else None for yes in told]
    assert log.read_text().splitlines() == [str(project)] * calls


def test_extension_shows_a_refusal_at_turn_end_only_with_a_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook's answer is read and shown, unless Pi runs with no UI."""
    from ge_cli import _workflow_cli

    stub = tmp_path / "stub.sh"
    stub.write_text('cat > /dev/null; echo \'{"systemMessage": "not sent"}\'\n')
    command = f"sh {shlex.quote(str(stub))}"
    monkeypatch.setattr(_workflow_cli, "hook_command", lambda cli: command)
    row = _workflow_cli.WORKFLOW_CLIS["pi"]
    assert row.add_hooks is not None
    ext = tmp_path / "se-workflow.ts"
    ext.write_text(row.add_hooks()[1])
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f"import ext from {json.dumps(ext.as_uri())};\n"
        "const on = {};\n"
        "ext({ on(name, fn) { on[name] = fn; } });\n"
        "const shown = [];\n"
        "for (const hasUI of [true, false]) {\n"
        "  on.turn_end({}, {\n"
        f"    cwd: {json.dumps(str(tmp_path))}, hasUI,\n"
        "    ui: { notify: (words, type) => shown.push([hasUI, words, type]) },\n"
        "    sessionManager: {\n"
        f"      getSessionFile: () => {json.dumps(str(tmp_path / 's.jsonl'))},\n"
        f"      getSessionId: () => {json.dumps(SESSION)},\n"
        "    },\n"
        "  });\n"
        "}\n"
        "process.on('exit', () => console.log(JSON.stringify(shown)));\n"
    )
    run = subprocess.run(
        ["node", str(driver)], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert json.loads(run.stdout) == [[True, "not sent", "warning"]]
