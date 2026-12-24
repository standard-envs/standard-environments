"""A session says once in the chat that the server refuses its workflow key."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_workflow_upload as uploads
from test_workflow_upload import _event, _line, _receipt

from ge_cli import _entry, _push, _workflow_batches
from ge_cli._workflow_upload import upload

#: The upload tests' connected project with a Claude Code log.
transcript = uploads.transcript
END = "so this session's trace is not being sent. Run: se workflow status --check"
WORDS = {
    401: f"Standard Environments did not accept this workflow key, {END}",
    403: (
        "Standard Environments says this key does not open this workflow (the "
        f"workflow was deleted, or the key is for another one), {END}"
    ),
}


class Server:
    """Answers each request with `status`, or not at all when it is None."""

    def __init__(self) -> None:
        """Accept everything until a test says otherwise."""
        self.status: int | None = 200
        self.sessions: list[tuple[str, int | None]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        """Refuse with `status`, or store the batch."""
        body = json.loads(request.content)
        self.sessions.append((body.get("session"), self.status))
        if self.status is None:
            raise httpx.ConnectError("no network", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "made up"})
        steps = body["steps"]
        return _receipt(body["batch"], steps[-1]["step_id"] if steps else 0)


class Sender:
    """Stands in for the detached uploader, keeping what the hook hands it."""

    def __init__(self) -> None:
        """Start with nothing launched."""
        self.piped: list[Any] = []
        self.args: list[str] = []
        self.data = b""
        self.stdin = self

    def __call__(self, args: list[str], **options: Any) -> Sender:
        """Note whether the hook pipes the event or leaves it to the sender."""
        self.args = args
        self.piped.append(options["stdin"])
        return self

    def write(self, data: bytes) -> None:
        """Take the event."""
        self.data += data

    def close(self) -> None:
        """Nothing to close."""


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    """A platform on a mock transport."""
    server = Server()
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(transport=httpx.MockTransport(server.answer)),
    )
    return server


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> Any:
    """Run one hook over an event; what it printed and what the sender got."""

    def run(event: Any, cli: str | None = None) -> tuple[str, Sender]:
        """Feed *event* on stdin, with a stand-in sender."""
        sender = Sender()
        text = event if isinstance(event, str) else json.dumps(event)
        monkeypatch.setattr(_entry.subprocess, "Popen", sender)
        # `ps` would start through the stand-in too; test_workflow_caller covers it.
        monkeypatch.setattr(_entry, "_in_own_terminal", lambda server: True)
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        _entry.launch_hook(cli)
        printed = capfd.readouterr()
        assert printed.err == ""
        return printed.out, sender

    return run


def _turn(path: Path, text: str) -> None:
    """Add a prompt to the log and let the sender post it."""
    with path.open("a") as stream:
        stream.write(_line("user", text))
    upload(_event(path, "UserPromptSubmit"))


def _notice(status: int) -> str:
    """What a hook prints for *status*."""
    return json.dumps({"systemMessage": WORDS[status]})


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_send_shows_once(
    transcript: Path, server: Server, hook: Any, status: int
) -> None:
    """The next turn end says why, and no later hook says it again."""
    server.status = status
    _turn(transcript, "one")
    assert hook(_event(transcript, "Stop"))[0] == _notice(status)
    _turn(transcript, "two")
    assert hook(_event(transcript, "UserPromptSubmit"))[0] == ""


@pytest.mark.parametrize("status", [503, 413, 422, None])
def test_an_error_that_is_no_refusal_leaves_the_hook_as_it_was(
    transcript: Path, server: Server, hook: Any, status: int | None
) -> None:
    """Nothing is printed, and the event is still the sender's own to read."""
    server.status = status
    _turn(transcript, "one")
    printed, sender = hook(_event(transcript, "Stop"))
    assert server.sessions and printed == ""
    assert sender.piped == [None]


def test_the_same_reason_stays_silent_and_a_new_one_shows(
    transcript: Path, server: Server, hook: Any
) -> None:
    """A stored batch starts over, and drops a refusal nothing showed yet."""
    stop = _event(transcript, "Stop")
    for turn, (status, printed) in enumerate(
        [(401, 401), (401, None), (403, 403), (200, None), (403, 403)]
    ):
        server.status = status
        _turn(transcript, f"turn {turn}")
        said, sender = hook(stop)
        assert said == (_notice(printed) if printed else ""), turn
        # Nothing waits after a silent turn, so no hook reads the event for itself.
        assert sender.piped != [None] if printed else sender.piped == [None], turn
    for status in (200, 401, 200):
        server.status = status
        _turn(transcript, f"unshown {status}")
    assert hook(stop)[0] == ""


def test_a_reason_nothing_showed_goes_when_the_old_one_is_back(
    transcript: Path, server: Server, hook: Any
) -> None:
    """A 403 that no hook showed is not shown once the refusal is 401 again."""
    server.status = 401
    _turn(transcript, "one")
    assert hook(_event(transcript, "Stop"))[0] == _notice(401)
    for status in (403, 401):
        server.status = status
        _turn(transcript, str(status))
    assert hook(_event(transcript, "Stop"))[0] == ""


def test_a_refusal_saved_again_while_it_is_shown_stays_silent(hook: Any) -> None:
    """A send can save the same reason just as a hook shows it."""
    marker = Path(f"{_entry.notice_marker('claude-code', 'lead')}")
    marker.parent.mkdir(parents=True)
    event = {"hook_event_name": "Stop", "session_id": "lead"}
    marker.with_suffix(".pending").write_text("401")
    assert hook(event)[0] == _notice(401)
    marker.with_suffix(".pending").write_text("401")
    assert hook(event)[0] == ""


def test_the_notice_printed_is_the_one_marked_shown(
    hook: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A send can save a new reason while a hook is taking the old one."""
    marker = Path(f"{_entry.notice_marker('claude-code', 'lead')}")
    marker.parent.mkdir(parents=True)
    marker.with_suffix(".pending").write_text("401")
    replace = os.replace

    def late_reply(source: str, target: str) -> None:
        """A 403 lands just before the hook moves the file."""
        Path(source).write_text("403")
        replace(source, target)

    monkeypatch.setattr(_entry.os, "replace", late_reply)
    assert hook({"hook_event_name": "Stop", "session_id": "lead"})[0] == _notice(403)
    assert marker.with_suffix(".shown").read_text() == "403"


@pytest.mark.parametrize("status", [200, 409])
def test_a_reply_that_took_the_key_clears_the_markers(
    tmp_path: Path, status: int
) -> None:
    """A batch's 409 is its position, sent once the key is taken."""
    marker = tmp_path / "session"
    marker.with_suffix(".pending").write_text("401")
    marker.with_suffix(".shown").write_text("403")
    _workflow_batches._note_reply(str(marker), status)
    assert list(tmp_path.glob("session.*")) == []


def test_only_the_sessions_own_prompt_or_turn_end_shows(
    transcript: Path, server: Server, hook: Any
) -> None:
    """Every other event is passed on to the sender and prints nothing."""
    server.status = 401
    _turn(transcript, "one")
    for event in (
        _event(transcript, "PostToolUse"),
        _event(transcript, "SessionStart", source="startup"),
        _event(transcript, "SubagentStop", agent_id="child"),
        _event(transcript, "Stop", agent_id="child"),
        _event(transcript, "Stop") | {"session_id": "another"},
    ):
        printed, sender = hook(event)
        assert printed == ""
        assert sender.data == json.dumps(event).encode()
    assert hook(_event(transcript, "Stop"))[0] == _notice(401)


@pytest.mark.parametrize(
    ("cli", "event"),
    [
        ("codex", {"hook_event_name": "UserPromptSubmit", "session_id": "s"}),
        ("codex", {"hook_event_name": "Stop", "session_id": "s"}),
        ("grok", {"hookEventName": "user_prompt_submit", "sessionId": "s"}),
        ("grok", {"hook_event_name": "Stop", "session_id": "s"}),
        ("pi", {"event": "turn_end", "session_id": "s"}),
    ],
)
def test_each_cli_shows_at_its_own_events(
    hook: Any, cli: str, event: dict[str, str]
) -> None:
    """Each tool names its event and session its own way."""
    pending = Path(f"{_entry.notice_marker(cli, 's')}.pending")
    pending.parent.mkdir(parents=True)
    pending.write_text("403")
    assert hook(event, cli)[0] == _notice(403)


def test_reading_for_a_notice_captures_no_position(hook: Any, tmp_path: Path) -> None:
    """Only a --capture-pos hook measures the log, notice waiting or not."""
    pending = Path(f"{_entry.notice_marker('grok', 's')}.pending")
    pending.parent.mkdir(parents=True)
    pending.write_text("403")
    event = {"hookEventName": "stop", "sessionId": "s", "cwd": str(tmp_path)}
    printed, sender = hook(event, "grok")
    assert printed == _notice(403) and "--pos" not in sender.args


def test_antigravity_has_no_notice(hook: Any) -> None:
    """It gets no marker, and another session's refusal leaves its hook alone."""
    assert _entry.notice_marker("antigravity", "s") is None
    pending = Path(f"{_entry.notice_marker('claude-code', 's')}.pending")
    pending.parent.mkdir(parents=True)
    pending.write_text("401")
    printed, sender = hook({"hookEventName": "PostToolUse"}, "antigravity")
    assert (printed, sender.piped) == ("", [None])


def test_prompt_and_turn_end_print_only_the_notice_also_when_it_fails(
    transcript: Path, server: Server, hook: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code gives the model what a prompt's hook prints in plain text."""
    events = [_event(transcript, "UserPromptSubmit"), _event(transcript, "Stop")]
    assert [hook(event)[0] for event in events] == ["", ""]
    server.status = 401
    _turn(transcript, "one")
    assert hook("not json")[0] == ""
    assert hook("[]")[0] == ""
    marker = Path(f"{_entry.notice_marker('claude-code', transcript.stem)}")
    marker.with_suffix(".shown").mkdir()  # reading it fails, with the refusal waiting
    for event in events:
        printed, sender = hook(event)
        assert (printed, sender.data) == ("", json.dumps(event).encode())

    def fail(*args: Any, **kwargs: Any) -> None:
        """No sender can start."""
        raise OSError("unavailable")

    marker.with_suffix(".shown").rmdir()
    monkeypatch.setattr(_entry.subprocess, "Popen", fail)
    for event in events:
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        _entry.launch_hook()


def test_a_stdout_nobody_reads_leaves_the_exit_code_alone() -> None:
    """A host that stopped reading still gets exit 0 and no traceback."""
    pending = Path(f"{_entry.notice_marker('claude-code', 'lead')}.pending")
    pending.parent.mkdir(parents=True)
    pending.write_text("401")
    code = (
        "import subprocess; from ge_cli import _entry; "
        "subprocess.Popen = lambda *args, **kwargs: None; _entry.launch_hook()"
    )
    read, write = os.pipe()
    os.close(read)
    done = subprocess.run(
        [sys.executable, "-c", code],
        input=b'{"hook_event_name": "Stop", "session_id": "lead"}',
        stdout=write,
        stderr=subprocess.PIPE,
    )
    os.close(write)
    assert (done.returncode, done.stderr) == (0, b"")
    assert not pending.exists()  # the hook got as far as printing


def test_a_session_start_nobody_reads_leaves_the_exit_code_alone() -> None:
    """The hook's other print keeps its newline, and exits 0 with no reader."""
    code = (
        "import subprocess; from ge_cli import _entry, _workflow_cli; "
        "subprocess.Popen = lambda *args, **kwargs: None; "
        "_workflow_cli.session_start_output = lambda cli, raw: 'context'; "
        "_entry.launch_hook(session_start=True)"
    )
    args = [sys.executable, "-c", code]
    heard = subprocess.run(args, input=b"{}", capture_output=True)
    assert (heard.returncode, heard.stdout, heard.stderr) == (0, b"context\n", b"")
    read, write = os.pipe()
    os.close(read)
    done = subprocess.run(args, input=b"{}", stdout=write, stderr=subprocess.PIPE)
    os.close(write)
    assert (done.returncode, done.stderr) == (0, b"")


def test_a_subagents_refused_batch_shows_in_the_leads_session(
    transcript: Path, server: Server, hook: Any
) -> None:
    """The lead's sender posts a subagent's log, so the lead's hooks say it."""
    _turn(transcript, "lead")
    child = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text(_line("user", "child task"))
    server.status = 403
    upload(
        _event(
            transcript,
            "SubagentStop",
            agent_id="child",
            agent_transcript_path=str(child),
        )
    )
    assert server.sessions[-1] == ("child", 403)
    assert hook(_event(transcript, "Stop"))[0] == _notice(403)
