"""Detached Claude Code uploads recover from interruptions and concurrent hooks."""

from __future__ import annotations

import contextlib
import io
import json
import runpy
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from ge_cli import _entry, _push
from ge_cli import _workflow_state as state
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
KEY = "mapped-workflow-fixture-key"
URL = "https://example.test/api"


def _line(kind, content, **fields):
    """Encode a Claude Code message in a session file."""
    message = {"role": kind, "content": content, **fields}
    return json.dumps({"type": kind, "message": message, "version": "2.1.354"}) + "\n"


def _answer(text, name="msg-1"):
    """Build a complete assistant message with an independently countable usage."""
    return _line(
        "assistant",
        [{"type": "text", "text": text}],
        id=name,
        model="claude-opus-5-6",
        stop_reason="end_turn",
        usage={"input_tokens": 3, "output_tokens": 2},
    )


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    """Connect an isolated project with a workflow key separate from the login."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    for name in (
        *PROVIDER_CREDENTIAL_ENV_NAMES,
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url=URL, key="login-key-never-sent"))
    key = state.key_path(WORKFLOW)
    key.parent.mkdir(parents=True)
    key.write_text(KEY)
    path = tmp_path / ".claude" / "projects" / "-project" / f"{uuid4()}.jsonl"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def verify(client, url, *, headers):
        """Let the real reconnect command verify either fixture workflow."""
        return httpx.Response(
            200, json={"workflow_id": url.rsplit("/", 1)[-1], "name": "Research"}
        )

    monkeypatch.setattr(httpx.Client, "get", verify)
    return path


def _event(path: Path, name: str, **extra):
    """Return a plugin hook payload with the lead transcript path."""
    return dict(
        session_id=path.stem,
        transcript_path=str(path),
        cwd=str(Path.cwd()),
        hook_event_name=name,
        **extra,
    )


def _receipt(batch, step, *, stored=True):
    """Return the ingest counters after a write or duplicate."""
    return httpx.Response(
        200,
        json={
            "run_id": str(uuid4()),
            "session_id": str(uuid4()),
            "stored": stored,
            "last_batch": batch,
            "last_step_id": step,
        },
    )


def test_lost_reply_does_not_drop_later_steps(transcript, monkeypatch):
    """Replay the unacknowledged batch, then send the new step exactly once."""
    requests = []

    def post(client, url, *, json, headers):
        """Lose the response after the first write, as when the network drops."""
        requests.append((url, json, headers))
        if len(requests) == 1:
            raise httpx.ReadError("reply lost")
        if len(requests) == 2:
            return _receipt(1, 1, stored=False)
        return _receipt(2, 2)

    def launch(args, **kwargs):
        """Run the child in-process to observe requests from the hook entry point."""
        monkeypatch.setattr(sys, "argv", args[3:])
        runpy.run_module(args[3], run_name="__main__")

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(_entry.subprocess, "Popen", launch)
    transcript.write_text(_line("user", f"hello {KEY}"))
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(_event(transcript, "UserPromptSubmit")))
    )
    _entry.launch_hook()
    assert len(requests) == 1
    url, first, headers = requests[0]
    assert url == f"{URL}/workflows/{WORKFLOW}/batches"
    assert headers == {"Authorization": f"Bearer {KEY}"}
    assert KEY not in json.dumps(first)
    assert "hello" in first["steps"][0]["message"]
    with transcript.open("a") as stream:
        stream.write(_answer("done"))
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(_event(transcript, "Stop")))
    )
    _entry.launch_hook()
    assert [body["batch"] for _, body, _ in requests] == [1, 1, 2]
    assert requests[1][1] == first
    sent = requests[2][1]
    assert [(s["step_id"], s["message"]) for s in sent["steps"]] == [(2, "done")]
    assert sent["total_tokens"] == 5
    [(path, saved)] = state.sessions(Path.cwd(), WORKFLOW)
    assert saved["last_batch"] == saved["last_step_id"] == 2
    assert saved["offset"] == transcript.stat().st_size
    assert not saved.get("last_error")
    assert KEY not in path.read_text()


@pytest.fixture
def sent(monkeypatch):
    """Record the exact serialized request, accepting batches in session order."""
    requests = []

    def accept(request):
        """Return the last id in this batch or acknowledge an end."""
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        requests.append((route, body))
        if route == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        return _receipt(
            body["batch"], body["steps"][-1]["step_id"] if body["steps"] else 0
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    return requests


@pytest.mark.parametrize("kind", ["Stop", "SessionEnd", "SubagentStop"])
def test_stop_during_batch_waits_for_final_line(transcript, sent, monkeypatch, kind):
    """A stop at 950 ms must catch the last line at 1040 ms without another hook."""
    import fcntl
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event

    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "question"))
    source = transcript
    event = _event(transcript, kind)
    if kind == "SubagentStop":
        source = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
        source.parent.mkdir(parents=True)
        event.update(agent_id="child", agent_transcript_path=str(source))

    now = 0
    waiting = Event()
    flock = fcntl.flock

    def lock(handle, operation):
        """Signal once the late hook has recorded its wake and reached the send lock."""
        if operation == fcntl.LOCK_EX and now == 950:
            waiting.set()
        return flock(handle, operation)

    def advance(seconds):
        """Deliver the stop and the delayed write as the batching clock advances."""
        nonlocal now
        until = now + seconds * 1000
        if now < 950 <= until:
            now = 950
            pending.append(worker.submit(upload, event))
            assert waiting.wait(timeout=5)
        if now < 1040 <= until:
            with source.open("a") as stream:
                stream.write(_answer("final answer"))
        now = until

    monkeypatch.setattr(fcntl, "flock", lock)
    monkeypatch.setattr(time, "sleep", advance)
    pending: list[Future[None]] = []
    with ThreadPoolExecutor(max_workers=1) as worker:
        upload(_event(transcript, "PostToolUse"))
        for waiter in pending:
            waiter.result()
    assert [step["message"] for _, body in sent for step in body.get("steps", [])] == [
        "question",
        "final answer",
    ]
    assert [route for route, _ in sent] == ["batches", "batches"] + (
        [] if kind == "Stop" else ["end"]
    )
    if kind == "SubagentStop":
        assert sent[1][1]["session"] == sent[2][1]["session"] == "child"


def test_fifty_wakes_have_one_sender_and_one_waiter(transcript, monkeypatch):
    """Blocked sends leave one successor to drain every step and the final end."""
    import fcntl
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ge_cli._workflow_upload import upload

    sending, waiting, release = Event(), Event(), Event()
    requests = []
    flock = fcntl.flock

    def lock(handle, operation):
        """Observe the blocking lock while letting the OS enforce both locks."""
        if operation == fcntl.LOCK_EX and sending.is_set():
            waiting.set()
        return flock(handle, operation)

    def accept(request):
        """Hold the first response until every subsequent hook registered."""
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            sending.set()
            release.wait()
        if "batch" in body:
            return _receipt(body["batch"], body["steps"][-1]["step_id"])
        return httpx.Response(200)

    monkeypatch.setattr(fcntl, "flock", lock)
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_line("user", "0"))
    event = _event(transcript, "PostToolUse")
    with ThreadPoolExecutor(max_workers=3) as workers:
        try:
            first = workers.submit(upload, event)
            assert sending.wait(timeout=0.5)
            with transcript.open("a") as stream:
                stream.write(_line("user", "1"))
            second = workers.submit(upload, event)
            assert waiting.wait(timeout=0.5)
            for i in range(2, 51):
                with transcript.open("a") as stream:
                    stream.write(_line("user", str(i)))
                wake = event if i < 50 else _event(transcript, "SessionEnd")
                workers.submit(upload, wake).result(timeout=0.5)
            assert len(requests) == 1
        finally:
            release.set()
        first.result()
        second.result()
    assert [body.get("batch") for body in requests] == [1, 2, None]
    assert requests[-1] == {"run": transcript.stem}
    assert [(s["step_id"], s["message"]) for s in requests[1]["steps"]] == [
        (i + 1, str(i)) for i in range(1, 51)
    ]


def test_named_children_and_nested_spawner(transcript, sent, monkeypatch):
    """Find siblings in both layouts with no child hooks, including a pending spawn."""
    from ge_cli._workflow_upload import upload

    monkeypatch.setenv("SE_WORKFLOW_RUN", "daily")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "mac")
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "builder")
    transcript.write_text(_line("user", "lead") + _spawn("root"))
    folder = transcript.with_suffix("") / "subagents"
    nested = folder / "workflows" / "wf_42"
    nested.mkdir(parents=True)
    (folder / "agent-absent.meta.json").write_text("{}")
    (nested / "journal.jsonl").write_text(_line("user", "ignore"))
    parent = folder / "agent-a1.jsonl"
    parent.with_suffix(".meta.json").write_text('{"toolUseId":"root"}')
    parent.write_text(
        _line("user", "child")
        + _line(
            "assistant",
            [{"type": "tool_use", "id": "tool-1", "name": "Agent", "input": {}}],
            id="m",
            stop_reason="tool_use",
        )
    )
    child = nested / "agent-a2.jsonl"
    child.with_suffix(".meta.json").write_text(json.dumps({"toolUseId": "tool-1"}))
    child.write_text(
        json.dumps(
            {
                "type": "user",
                "isSidechain": True,
                "agentId": "a2",
                "sessionId": transcript.stem,
                "message": {"role": "user", "content": f"nested {KEY}"},
            }
        )
        + "\n"
    )
    upload(_event(transcript, "PostToolUseFailure"))
    assert len(sent) == 3
    batches = {b["session"]: b for route, b in sent if route == "batches"}
    assert batches["a2"]["parent_session"] == "a1"
    assert batches["a1"]["parent_session"] == transcript.stem
    assert batches[transcript.stem]["parent_session"] is None
    assert "nested" in batches["a2"]["steps"][0]["message"]
    assert KEY not in json.dumps(sent)
    assert {b["seat"] for b in batches.values()} == {"builder"}
    with child.open("a") as stream:
        stream.write(_answer("child done"))
    upload(
        _event(
            transcript, "SubagentStop", agent_id="a2", agent_transcript_path=str(child)
        )
    )
    assert sent[-2][1]["steps"][0]["message"] == "child done"
    assert sent[-1][0] == "end" and sent[-1][1]["session"] == "a2"
    upload(_event(transcript, "SessionEnd"))
    assert {b["session"] for route, b in sent if route == "end"} == {
        transcript.stem,
        "a1",
        "a2",
    }
    assert all(
        b["run"] == "daily" and b["lane"] == "mac" and b["cli"] == "claude-code"
        for _, b in sent
    )
    assert sent[-1][1]["session"] == transcript.stem


def test_single_oversize_step_is_named_in_status(transcript, monkeypatch):
    """Bridge refusal of one whole step leaves a visible id and serialized size."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import upload
    from ge_cli.main import app

    def reject(request):
        """Simulate an older bridge refusing even one step."""
        return httpx.Response(413, text=KEY)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(reject))
    )
    transcript.write_text(_line("user", "héllo"))
    upload(_event(transcript, "Stop"))
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 0
    assert (
        "step 1" in result.output
        and "bytes" in result.output
        and "413" in result.output
    )
    assert KEY not in result.output
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["offset"] == row["last_step_id"] == 0


def test_split_then_gap_and_retry(transcript, monkeypatch):
    """A partial batch can be accepted before a gap sends us back to byte zero."""
    from ge_cli._workflow_upload import upload

    sent = []

    def accept(request):
        """Accept only one step at a time and forget the first stored batch once."""
        body = json.loads(request.content)
        steps = [s["step_id"] for s in body["steps"]]
        sent.append((body["batch"], steps, body["total_tokens"]))
        if len(steps) > 1:
            return httpx.Response(413)
        if len(sent) == 3:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "batch_gap",
                        "message": "gap",
                        "last_batch": 0,
                        "last_step_id": 0,
                    }
                },
            )
        return _receipt(body["batch"], steps[0])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_line("user", "start") + _answer("done"))
    upload(_event(transcript, "Stop"))
    assert sent == [(1, [1, 2], 5), (1, [1], 0), (2, [2], 5)] * 2
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["offset"] == transcript.stat().st_size
    assert row["base_tokens"] == 5


def test_gap_behind_checkpoint(transcript, monkeypatch):
    """The server may forget a session after its first turn was checkpointed."""
    from ge_cli._workflow_upload import upload

    sent = []

    def accept(request):
        """Require the second hook to restart its projection from the beginning."""
        body = json.loads(request.content)
        sent.append((body["batch"], [s["step_id"] for s in body["steps"]]))
        if len(sent) == 2:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "step_gap",
                        "message": "gap",
                        "last_batch": 0,
                        "last_step_id": 0,
                    }
                },
            )
        return _receipt(1, body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_line("user", "start"))
    upload(_event(transcript, "UserPromptSubmit"))
    with transcript.open("a") as stream:
        stream.write(_answer("done"))
    upload(_event(transcript, "Stop"))
    assert sent == [(1, [1]), (2, [2]), (1, [1, 2])]


def test_resume_until_stored_after_state_loss(transcript, monkeypatch):
    """A duplicate does not acknowledge reopen, even when no new steps remain."""
    from ge_cli._workflow_upload import upload

    sent = []

    def accept(request):
        """Simulate a client with no state resuming an ended session."""
        body = json.loads(request.content)
        sent.append(body)
        if len(sent) == 1:
            return _receipt(8, 1, stored=False)
        return _receipt(9, 1)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_line("user", "old"))
    upload(_event(transcript, "SessionStart", source="resume"))
    upload(_event(transcript, "SessionStart", source="compact"))
    assert [(b["batch"], b["reopen"], len(b["steps"])) for b in sent] == [
        (1, True, 1),
        (9, True, 0),
    ]
    assert "lane" not in sent[1]


@pytest.mark.parametrize("code", [400, 401, 403, 422])
def test_refusal_preserves_cursor_and_end(transcript, monkeypatch, code):
    """Status excludes server text, and a new hook can finish an interrupted end."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []

    def accept(request):
        """Fail one request then accept a retried batch and an idempotent end."""
        routes.append(request.url.path.split("/")[-1])
        if len(routes) == 1:
            return httpx.Response(code, text="sensitive response text")
        if routes[-1] == "end":
            return httpx.Response(404)
        return _receipt(1, 1)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == (["batches", "end"] if code == 422 else ["batches"])
    assert sleeps == [1]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["last_error"]["status"] == code
    assert row["offset"] == 0 and "sensitive" not in path.read_text()
    upload(_event(transcript, "PostToolUse"))
    assert routes == (
        ["batches", "end", "batches"] if code == 422 else ["batches", "batches", "end"]
    )
    assert json.loads(path.read_text())["last_error"] is None


def test_session_end_retryable_503_recovers_last_turn_and_end(transcript, monkeypatch):
    """A transient 503 on SessionEnd retries the last turn and sends the end."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    attempts = 0

    def accept(request):
        """Refuse the first batch with 503, then accept the retry and end."""
        nonlocal attempts
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "batches":
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, text="busy")
            body = json.loads(request.content)
            return _receipt(body["batch"], body["steps"][-1]["step_id"])
        return httpx.Response(
            200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches", "batches", "end"]
    assert sleeps == [1, 1]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert not row.get("ending") and row["offset"] > 0
    assert json.loads(path.read_text())["last_error"] is None


def test_session_end_503_recovers_on_third_attempt(transcript, monkeypatch):
    """A transient 503 that clears on the third request sends both batch and end."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    attempts = 0

    def accept(request):
        """Refuse the first two batches with 503, then accept the retry and end."""
        nonlocal attempts
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "batches":
            attempts += 1
            if attempts <= 2:
                return httpx.Response(503, text="busy")
            body = json.loads(request.content)
            return _receipt(body["batch"], body["steps"][-1]["step_id"])
        return httpx.Response(
            200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches", "batches", "batches", "end"]
    assert sleeps == [1, 1, 2]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert not row.get("ending") and row["offset"] > 0
    assert json.loads(path.read_text())["last_error"] is None


def test_session_end_503_exhaustion_preserves_cursor_and_end(transcript, monkeypatch):
    """Persistent 503 retries all seven delays, then a later hook can finish."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    offline = True

    def accept(request):
        """Refuse batches while offline, then accept a batch and idempotent end."""
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if offline:
            return httpx.Response(503, text="sensitive busy")
        if route == "end":
            return httpx.Response(404)
        body = json.loads(request.content)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches"] * 8
    assert sleeps == [1, 1, 2, 4, 8, 16, 32, 64]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["ending"] and row["last_error"]["status"] == 503
    assert row["offset"] == 0 and "sensitive" not in path.read_text()
    offline = False
    upload(_event(transcript, "PostToolUse"))
    assert routes == ["batches"] * 8 + ["batches", "end"]
    assert json.loads(path.read_text())["last_error"] is None


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("offline"),
        httpx.ReadTimeout("slow"),
        408,
        429,
        502,
        503,
    ],
    ids=["ConnectError", "ReadTimeout", "408", "429", "502", "503"],
)
def test_session_end_retryable_failure_recovers(transcript, monkeypatch, failure):
    """Network errors and 408/429/5xx on batches retry and complete the end."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    failed = False

    def accept(request):
        """Fail the first batch as given, then accept the retry and end."""
        nonlocal failed
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if not failed:
            failed = True
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, text="busy")
        if route == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        body = json.loads(request.content)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches", "batches", "end"]
    assert sleeps == [1, 1]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert not row.get("ending") and row["offset"] > 0
    assert json.loads(path.read_text())["last_error"] is None


def test_session_end_503_on_end_only_recovers(transcript, monkeypatch):
    """A 503 on /end alone retries the end without resending the accepted batch."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    ends = 0

    def accept(request):
        """Accept the batch, refuse the first end, then accept the retry end."""
        nonlocal ends
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "end":
            ends += 1
            if ends == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        body = json.loads(request.content)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches", "end", "end"]
    assert sleeps == [1, 1]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert not row.get("ending") and row["offset"] > 0
    assert json.loads(path.read_text())["last_error"] is None


def test_session_end_retries_end_pending_from_failed_done(transcript, monkeypatch):
    """A saved end from a failed done retries on SessionEnd until accepted."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import upload
    from ge_cli.main import app

    routes = []
    sleeps: list[float] = []
    ends = 0

    def accept(request):
        """Refuse the first two ends with 503, then accept the saved end."""
        nonlocal ends
        route = request.url.path.split("/")[-1]
        routes.append(route)
        body = json.loads(request.content)
        if route == "end":
            ends += 1
            if ends <= 2:
                return httpx.Response(503, text="busy")
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", transcript.stem)
    transcript.write_text(_line("user", "start"))
    upload(_event(transcript, "UserPromptSubmit", prompt="start"))
    with transcript.open("a") as stream:
        stream.write(_answer("done"))
    result = CliRunner().invoke(app, ["workflow", "done"])
    assert result.exit_code == 1
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches", "end", "batches", "end", "end"]
    assert sleeps == [1, 1, 1]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert not row.get("ending") and row["last_error"] is None
    assert not any(
        meta.get("end_pending") for _, meta in state.leads(Path.cwd(), WORKFLOW)
    )


@pytest.mark.parametrize("code", [400, 401, 403, 404, 413, 422, 302])
def test_non_retryable_refusal_has_no_retry(transcript, monkeypatch, code):
    """Permanent statuses make no second request and only the coalesce sleep."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []

    def accept(request):
        """Refuse the batch with the given status and accept a later end as absent."""
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "end":
            return httpx.Response(404)
        return httpx.Response(code, text="sensitive response text")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == (["batches", "end"] if code in (413, 422) else ["batches"])
    assert sleeps == [1]


def test_invalid_url_has_no_retry(transcript, monkeypatch):
    """A malformed URL is local and never retried."""
    from ge_cli._workflow_upload import upload

    posts = []
    sleeps: list[float] = []

    def post(self, url, **kwargs):
        """Refuse the address the way httpx does for a malformed URL."""
        posts.append(url)
        raise httpx.InvalidURL("bad url")

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert len(posts) == 1 and sleeps == [1]


def test_settings_change_has_no_retry(transcript, monkeypatch):
    """A switch that changes tracing periods stops the send without retries."""
    from ge_cli._workflow_batches import Destination, UploadFailed
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []

    def accept(request):
        """Record a request that the period check should prevent."""
        routes.append(request.url.path.split("/")[-1])
        return _receipt(1, 1)

    def changed(self):
        """Refuse the stale periods like a switch during the send."""
        raise UploadFailed("workflow tracing settings changed")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(Destination, "check_periods", changed)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == [] and sleeps == [1]


def test_mid_session_503_has_no_retry(transcript, monkeypatch):
    """A mid-session hook failure waits for the next hook, not a retry sleep."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []

    def accept(request):
        """Refuse the batch with 503."""
        routes.append(request.url.path.split("/")[-1])
        return httpx.Response(503, text="busy")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_line("user", "hello"))
    upload(_event(transcript, "PostToolUse"))
    assert routes == ["batches"] and sleeps == [1]


def test_healthy_session_end_has_no_retry_sleep(transcript, monkeypatch):
    """A healthy session end sleeps only for the wake coalesce."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []

    def accept(request):
        """Accept the batch and end."""
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        body = json.loads(request.content)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches", "end"] and sleeps == [1]


def test_retry_releases_send_lock_and_resume_cancels_it(transcript, monkeypatch):
    """A resume during backoff sees a free send lock and cancels further requests."""
    import fcntl

    from ge_cli._workflow_upload import upload

    meta_path = state.lead_path(WORKFLOW, "default", "claude-code", transcript.stem)
    folder = state.lead_folder(meta_path)
    routes = []
    sleeps: list[float] = []
    attempts = 0
    last_step = 0
    lock_free = []
    after_resume = []
    resumed = False

    def accept(request):
        """Refuse the first batch, then accept the resumed batches and end."""
        nonlocal attempts, last_step
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="busy")
        body = json.loads(request.content)
        if body["steps"]:
            last_step = body["steps"][-1]["step_id"]
        return _receipt(body["batch"], last_step)

    def sleep(seconds):
        """Check the send lock and resume during the retry backoff sleep."""
        nonlocal resumed
        sleeps.append(seconds)
        if len(sleeps) == 2 and not resumed:
            resumed = True
            with (folder / "send").open("a") as held:
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_free.append(True)
                except BlockingIOError:
                    lock_free.append(False)
            upload(_event(transcript, "SessionStart", source="resume"))
            after_resume.append(len(routes))

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleep)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert lock_free == [True]
    assert after_resume and len(routes) == after_resume[0]
    assert routes == ["batches", "batches", "batches"]
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert not row.get("ending") and not row.get("ended")


def test_retry_stops_when_tracing_turned_off_during_sleep(transcript, monkeypatch):
    """Turning tracing off during backoff cancels the retry without a request."""
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    turned_off = False

    def accept(request):
        """Refuse the batch with 503."""
        routes.append(request.url.path.split("/")[-1])
        return httpx.Response(503, text="busy")

    def sleep(seconds):
        """Switch tracing off during the retry backoff sleep."""
        nonlocal turned_off
        sleeps.append(seconds)
        if len(sleeps) == 2 and not turned_off:
            turned_off = True
            with state.tracing_switch(Path.cwd(), off=True):
                pass

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleep)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches"] and sleeps == [1, 1]
    assert state.off_periods(Path.cwd()).off


def test_retry_lock_deduplicates_concurrent_retry_workers(transcript, monkeypatch):
    """A held retry lock makes the failed sender return without a retry loop."""
    import fcntl

    from ge_cli._workflow_upload import upload

    meta_path = state.lead_path(WORKFLOW, "default", "claude-code", transcript.stem)
    folder = state.lead_folder(meta_path)
    folder.mkdir(parents=True, exist_ok=True)
    routes = []
    sleeps: list[float] = []

    def accept(request):
        """Refuse the batch with 503."""
        routes.append(request.url.path.split("/")[-1])
        return httpx.Response(503, text="busy")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    with (folder / "retry").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        upload(_event(transcript, "SessionEnd"))
    assert routes == ["batches"] and sleeps == [1]


@pytest.fixture
def pinned_clock(monkeypatch):
    """Pin the monotonic clock, advanced by each sleep, and record the sleeps."""
    clock = SimpleNamespace(now=0.0, sleeps=[])

    def sleep(seconds):
        """Advance the pinned clock instead of waiting."""
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(time, "sleep", sleep)
    return clock


@pytest.mark.parametrize(
    ("slow", "expected_sleeps", "expected_batches"),
    [(0, [1, 1, 2, 4], 4), (4, [1, 1, 2], 3), (7, [1, 1], 2)],
)
def test_wait_retry_stays_within_grok_budget(
    transcript, monkeypatch, pinned_clock, slow, expected_sleeps, expected_batches
):
    """wait=True starts no retry past its budget, which slow requests use up."""
    from ge_cli._workflow_upload import upload

    routes = []

    def accept(request):
        """Refuse every batch after 0.05 s, and the second after *slow* more."""
        routes.append(request.url.path.split("/")[-1])
        pinned_clock.now += 0.05 + (slow if len(routes) == 2 else 0)
        return httpx.Response(503, text="busy")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"), wait=True)
    assert routes == ["batches"] * expected_batches
    assert pinned_clock.sleeps == expected_sleeps


def test_wait_retry_sends_end_after_a_slow_batch(transcript, monkeypatch, pinned_clock):
    """A retry whose batch lands past the budget still sends the end."""
    from ge_cli._workflow_upload import upload

    routes = []

    def accept(request):
        """Refuse the first batch, then store the retry after ten seconds."""
        routes.append(request.url.path.split("/")[-1])
        if routes[-1] == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        if len(routes) == 1:
            return httpx.Response(503, text="busy")
        pinned_clock.now += 10
        body = json.loads(request.content)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"), wait=True)
    assert routes == ["batches", "batches", "end"]


def test_spent_wait_budget_keeps_the_platform_error(
    transcript, monkeypatch, pinned_clock
):
    """Status keeps the 503 when the budget runs out before a retry sends."""
    from ge_cli._workflow_upload import upload

    routes: list[str] = []

    def client():
        """Take ten seconds to get going on the retry."""
        pinned_clock.now += 10 if routes else 0
        return httpx.Client(transport=httpx.MockTransport(accept))

    def accept(request):
        """Refuse every batch."""
        routes.append(request.url.path.split("/")[-1])
        return httpx.Response(503, text="busy")

    monkeypatch.setattr(_push, "client", client)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"), wait=True)
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["last_error"]["status"] == 503
    assert row["last_error"]["message"] == "platform refused batch (503)"


def test_read_group_upload_failure_is_retried(transcript, monkeypatch):
    """A retryable failure while reading the group is retried, not unhandled."""
    from dataclasses import replace

    from ge_cli import _workflow_cli as registry
    from ge_cli._workflow_batches import UploadFailed
    from ge_cli._workflow_upload import upload

    routes = []
    sleeps: list[float] = []
    calls = []
    original = registry.WORKFLOW_CLIS["claude-code"]

    def read_group(lead, target, load_session):
        """Fail the first group read with a retryable upload error, then recover."""
        calls.append(1)
        if len(calls) == 1:
            raise UploadFailed("network error sending batches", retryable=True)
        return original.read_group(lead, target, load_session)

    def accept(request):
        """Accept the recovered batch and end."""
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        body = json.loads(request.content)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setitem(
        registry.WORKFLOW_CLIS, "claude-code", replace(original, read_group=read_group)
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    assert calls == [1, 1]
    assert routes == ["batches", "end"] and sleeps == [1, 1]


def test_read_group_upload_failure_is_recorded(transcript, monkeypatch):
    """A non-retryable read_group failure leaves a last_error for status."""
    from dataclasses import replace

    from ge_cli import _workflow_cli as registry
    from ge_cli._workflow_batches import UploadFailed
    from ge_cli._workflow_upload import upload

    original = registry.WORKFLOW_CLIS["claude-code"]
    sleeps: list[float] = []

    def read_group(lead, target, load_session):
        """Raise a settings-style permanent failure before any batch."""
        raise UploadFailed("workflow tracing settings changed")

    monkeypatch.setitem(
        registry.WORKFLOW_CLIS, "claude-code", replace(original, read_group=read_group)
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    transcript.write_text(_answer("done").rstrip())
    upload(_event(transcript, "SessionEnd"))
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["last_error"]["message"] == "workflow tracing settings changed"
    assert sleeps == [1]


def test_incomplete_turn_waits_for_force(transcript, sent):
    """Stop doesn't close an incomplete assistant message or consume partial JSON."""
    from ge_cli._workflow_upload import upload

    answer = _answer("unclosed").replace('"end_turn"', "null")
    transcript.write_text(_line("user", "start") + answer[:-8])
    upload(_event(transcript, "PostToolUse"))
    with transcript.open("a") as stream:
        stream.write(answer[-8:])
    upload(_event(transcript, "Stop"))
    assert len(sent) == 1 and len(sent[0][1]["steps"]) == 1
    upload(_event(transcript, "SessionEnd"))
    assert sent[1][1]["steps"][0]["message"] == "unclosed"
    assert sent[2] == ("end", {"run": transcript.stem})


def test_override_root_and_off(transcript, sent, monkeypatch, tmp_path):
    """Only the configured Claude home may supply files and off overrides the id."""
    from ge_cli._workflow_upload import main

    root = tmp_path / "private"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
    transcript.write_text(_line("user", "wrong root"))
    path = root / "projects" / "folder" / transcript.name
    path.parent.mkdir(parents=True)
    path.symlink_to(transcript)
    for file in (transcript, path):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_event(file, "Stop"))))
        main()
    assert not sent
    path.unlink()
    path.write_text(_line("user", "correct root"))
    marker = state.marker(tmp_path)
    marker.parent.mkdir()
    marker.touch()
    event = json.dumps(_event(path, "Stop"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(event))
    main()
    assert not sent
    marker.unlink()
    monkeypatch.setattr(sys, "stdin", io.StringIO(event))
    main()
    assert sent[0][1]["steps"][0]["message"] == "correct root"


@pytest.mark.parametrize(
    "case", ["missing-key", "unsupported", "linked-config", "malformed"]
)
def test_no_upload_without_safe_connection(transcript, sent, monkeypatch, case):
    """A disabled or unusable connection leaves the detached child quiet."""
    import os

    from ge_cli._workflow_upload import main

    transcript.write_text(_line("user", "private"))
    payload = json.dumps(_event(transcript, "Stop"))
    if case == "missing-key":
        state.key_path(WORKFLOW).unlink()
    elif case == "unsupported":
        monkeypatch.setattr(os, "supports_dir_fd", set())
    elif case == "linked-config":
        Path(".se").symlink_to(Path.cwd())
    else:
        payload = "{"
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    main()
    assert not sent and not state.sessions(Path.cwd(), WORKFLOW)


def test_late_subagent_file_keeps_its_stop(transcript, sent):
    """A stop can arrive before Claude writes its sidechain transcript."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "lead"))
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    child = folder / "agent-late.jsonl"
    upload(
        _event(
            transcript,
            "SubagentStop",
            agent_id="late",
            agent_transcript_path=str(child),
        )
    )
    assert len(sent) == 1
    child.write_text(_line("user", "question") + _answer("late answer"))
    upload(_event(transcript, "PostToolUse"))
    assert [step["message"] for step in sent[1][1]["steps"]] == [
        "question",
        "late answer",
    ]
    assert sent[2] == (
        "end",
        {"run": transcript.stem, "cli": "claude-code", "session": "late"},
    )


def test_resume_does_not_reset_tokens_while_file_catches_up(transcript, monkeypatch):
    """A receipt ahead of the local transcript has no authoritative local total."""
    from ge_cli._workflow_upload import upload

    sent = []

    def accept(request):
        """Report that a prior upload had already covered the missing answer."""
        body = json.loads(request.content)
        sent.append(body)
        if len(sent) == 1:
            return _receipt(2, 2, stored=False)
        return _receipt(3, 2)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_line("user", "start"))
    upload(_event(transcript, "SessionStart", source="resume"))
    assert [b["batch"] for b in sent] == [1, 3]
    assert sent[1]["steps"] == [] and sent[1]["reopen"]
    assert "total_tokens" not in sent[1]
    # The answer the platform already had arrives, and nothing is sent twice.
    with transcript.open("a") as stream:
        stream.write(_answer("done"))
    upload(_event(transcript, "Stop"))
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert [b["steps"] for b in sent] == [sent[0]["steps"], []]
    assert row["base_tokens"] == 5


def test_tool_result_masks_available_credentials(transcript, sent, monkeypatch):
    """One short provider value must not disable masking of the other credentials."""
    from ge_cli._workflow_upload import upload

    provider = "unpatterned-provider-value"
    nested = "opaque-refresh-material"
    monkeypatch.setenv("OPENAI_API_KEY", provider)
    monkeypatch.setenv("CODEX_AUTH_JSON", json.dumps({"refresh_token": nested}))
    monkeypatch.setenv("GOOGLE_API_KEY", "tiny")
    other = "made/up+cloud+value+0123456789"
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", other)
    secrets = [provider, nested, "login-key-never-sent", KEY, other]
    call = {"type": "tool_use", "id": "tool-1", "name": "Bash", "input": {}}
    result = {
        "type": "tool_result",
        "tool_use_id": "tool-1",
        "content": "output " + " ".join(secrets),
    }
    transcript.write_text(
        _line("assistant", [call], id="msg-1", stop_reason="tool_use")
        + _line("user", [result])
    )
    upload(_event(transcript, "SessionEnd"))
    body = sent[0][1]
    assert "output" in body["steps"][0]["observation"]["results"][0]["content"]
    assert all(secret not in json.dumps(body) for secret in secrets)


@pytest.mark.parametrize("resolved", [False, True])
def test_linked_claude_home(transcript, sent, tmp_path, resolved):
    """Claude can report either spelling of the chosen root, but no linked child."""
    from ge_cli._workflow_upload import upload

    home = tmp_path / ".claude"
    moved = home.rename(tmp_path / "dotfiles")
    home.symlink_to(moved, target_is_directory=True)
    transcript.write_text(_line("user", "inside"))
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-linked.jsonl").symlink_to(transcript)
    path = transcript.resolve() if resolved else transcript
    upload(_event(path, "PostToolUse"))
    assert [(b["session"], b["steps"][0]["message"]) for _, b in sent] == [
        (transcript.stem, "inside")
    ]


@pytest.mark.parametrize("code", [413, 422])
@pytest.mark.parametrize("named", [False, True])
def test_refused_lead_does_not_block_child_or_end(transcript, monkeypatch, code, named):
    """A bad lead batch retains its error while the child and end still arrive."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import upload
    from ge_cli.main import app

    if named:
        monkeypatch.setenv("SE_WORKFLOW_RUN", "shared")
    transcript.write_text(_line("user", "lead"))
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-child.jsonl").write_text(_line("user", "child"))
    ends = []
    messages: list[str] = []

    def accept(request):
        """Refuse the lead, including when a named run ends sessions separately."""
        body = json.loads(request.content)
        if request.url.path.endswith("/end"):
            ends.append(body)
            return httpx.Response(200)
        if body["session"] == transcript.stem:
            return httpx.Response(code)
        messages.extend(step["message"] for step in body["steps"])
        return _receipt(1, 1)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    upload(_event(transcript, "SessionEnd"))
    assert messages == ["child"]
    assert ends == (
        [
            {"run": "shared", "cli": "claude-code", "session": name}
            for name in ("child", transcript.stem)
        ]
        if named
        else [{"run": transcript.stem}]
    )
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 0 and str(code) in result.output
    if code == 413:
        assert "step 1" in result.output
    lead = next(
        row
        for _, row in state.sessions(Path.cwd(), WORKFLOW)
        if row["session"] == transcript.stem
    )
    assert not lead["ending"] and lead["offset"] == 0


def test_missing_login_records_error_and_retains_end(transcript, sent, monkeypatch):
    """Missing login shows a remedy and a later hook can still send the last turn."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import main, upload
    from ge_cli.main import app

    login = _push.load_login()
    _push.login_path().unlink()
    before = CliRunner().invoke(app, ["workflow", "status"])
    assert before.exit_code == 0 and "Last error: none" in before.output
    transcript.write_text(_answer("final"))
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(_event(transcript, "SessionEnd")))
    )
    main()
    assert not sent
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 0 and "not signed in: run se auth" in result.output
    _push.save_login(login)
    upload(_event(transcript, "PostToolUse"))
    assert sent[0][1]["steps"][0]["message"] == "final"
    assert sent[1] == ("end", {"run": transcript.stem})
    assert state.sessions(Path.cwd(), WORKFLOW)[0][1]["last_error"] is None


def test_child_stop_survives_temporary_end_failure(transcript, monkeypatch):
    """Retry the child's end after a 503 without repeating accepted steps."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "lead"))
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    child = folder / "agent-child.jsonl"
    child.write_text(_answer("final"))
    calls = []

    def accept(request):
        """Drop the first child end, then allow the next hook to retry it."""
        body = json.loads(request.content)
        calls.append((request.url.path.split("/")[-1], body["session"]))
        if "batch" in body:
            return _receipt(1, 1)
        return httpx.Response(503 if len(calls) == 3 else 200)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    upload(
        _event(
            transcript,
            "SubagentStop",
            agent_id="child",
            agent_transcript_path=str(child),
        )
    )
    upload(_event(transcript, "PostToolUse"))
    upload(_event(transcript, "PostToolUse"))
    assert calls == [
        ("batches", transcript.stem),
        ("batches", "child"),
        ("end", "child"),
        ("end", "child"),
    ]


def _dated(line, second):
    """Give a Claude record a UTC timestamp matching the test clock."""
    row = json.loads(line)
    row["timestamp"] = f"2026-01-01T00:00:{second:02}.000Z"
    return json.dumps(row) + "\n"


def _switch(monkeypatch, second, *, off):
    """Change tracing with the real CLI and a pinned wall clock."""
    from typer.testing import CliRunner

    from ge_cli.main import app

    args = ["off"] if off else ["connect", WORKFLOW, "--key-stdin"]
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: 1767225600 + second)
        result = CliRunner().invoke(app, ["workflow", *args], input=KEY + "\n")
    assert result.exit_code == 0, result.output


def test_off_periods_without_hooks(transcript, sent, monkeypatch):
    """Keep unseen earlier turns from both files, even after two disconnected spans."""
    from ge_cli._workflow_upload import upload

    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    child = folder / "agent-child.jsonl"
    private = folder / "agent-private.jsonl"
    for path in (transcript, child):
        path.write_text(_dated(_line("user", "before"), 1))
    _switch(monkeypatch, 2, off=True)
    private.write_text(_line("user", "undated first") + _dated(_answer("hidden"), 3))
    _switch(monkeypatch, 4, off=True)
    _switch(monkeypatch, 5, off=False)
    _switch(monkeypatch, 7, off=True)
    _switch(monkeypatch, 9, off=False)
    for path in (transcript, child):
        with path.open("a") as stream:
            stream.write(_dated(_line("user", "hidden"), 2))
            stream.write(_line("user", "undated"))
            stream.write(_dated(_line("user", "between"), 5))
            stream.write(_dated(_line("user", "private"), 8))
            stream.write(_dated(_answer("late answer"), 10))
            stream.write(_dated(_line("user", "next"), 11))
            stream.write(_dated(_answer("after", "msg-2"), 12))
    upload(_event(transcript, "SessionEnd"))
    assert [route for route, _ in sent] == ["batches", "batches", "end"]
    for _, batch in sent[:2]:
        assert [(s["step_id"], s["message"]) for s in batch["steps"]] == [
            (1, "before"),
            (2, "between"),
            (3, "next"),
            (4, "after"),
        ]
        assert batch["total_tokens"] == 5
    assert "private" not in json.dumps(sent)


def test_wholly_off_session_sends_nothing(transcript, sent, monkeypatch):
    """Neither an end nor a late hook can reveal an entirely private session."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    transcript.write_text(_line("user", "before date") + _dated(_answer("hidden"), 3))
    upload(_event(transcript, "SessionEnd"))
    assert not sent
    _switch(monkeypatch, 4, off=False)
    upload(_event(transcript, "SessionEnd"))
    assert not sent


def test_off_keeps_end_until_next_wake(transcript, sent, monkeypatch):
    """The server learns of a prior public session's end only after reconnect."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_dated(_line("user", "before"), 1))
    upload(_event(transcript, "UserPromptSubmit"))
    _switch(monkeypatch, 2, off=True)
    with transcript.open("a") as stream:
        stream.write(_dated(_answer("private"), 3))
    upload(_event(transcript, "SessionEnd"))
    assert len(sent) == 1
    _switch(monkeypatch, 4, off=False)
    upload(_event(transcript, "PostToolUse"))
    assert sent[1:] == [("end", {"run": transcript.stem})]


def test_off_replays_pending_before_new_turn(transcript, monkeypatch):
    """Rebuild the same request after a lost response without sending hidden bytes."""
    from ge_cli._workflow_upload import upload

    requests = []

    def accept(request):
        """Lose the first reply and return a duplicate receipt on reconnect."""
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            raise httpx.ReadError("lost")
        if len(requests) == 2:
            return _receipt(1, 1, stored=False)
        return _receipt(2, body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_dated(_line("user", "before"), 1))
    upload(_event(transcript, "PostToolUse"))
    _switch(monkeypatch, 2, off=True)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "private"), 3))
    _switch(monkeypatch, 4, off=False)
    with transcript.open("a") as stream:
        stream.write(_dated(_answer("private answer"), 5))
        stream.write(_dated(_line("user", "next"), 6))
        stream.write(_dated(_answer("after", "msg-2"), 7))
    upload(_event(transcript, "Stop"))
    assert requests[0] == requests[1]
    assert [(s["step_id"], s["message"]) for s in requests[2]["steps"]] == [
        (2, "next"),
        (3, "after"),
    ]
    assert "private" not in json.dumps(requests)


@pytest.mark.parametrize("start,finish", [(1, 3), (3, 5), (1, 5)])
def test_off_drops_whole_turn(transcript, sent, monkeypatch, start, finish):
    """Dropping just the hidden line would split a message or leave an orphan call."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    call = {"type": "tool_use", "id": "call", "name": "Read", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "call", "content": "private"}
    transcript.write_text(
        _dated(_line("user", "before"), 0)
        + _dated(_line("assistant", [call], id="m", model="private"), start)
        + _dated(_line("user", [result]), finish)
        + _dated(
            _line(
                "assistant", [{"type": "thinking", "thinking": "private"}], id="msg-1"
            ),
            start,
        )
        + _dated(_answer("private"), finish)
        + _dated(_line("user", "after"), 6)
    )
    upload(_event(transcript, "SessionEnd"))
    assert "private" not in json.dumps(sent)
    assert [s["message"] for s in sent[0][1]["steps"]] == ["before", "after"]
    assert sent[0][1]["total_tokens"] == 0


def test_off_undated_across_checkpoint(transcript, sent, monkeypatch):
    """The last timestamp still applies when the next hook starts mid-file."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    transcript.write_text(
        _dated(_line("user", "public"), 1) + _dated(_line("user", "private"), 3)
    )
    upload(_event(transcript, "PostToolUse"))
    with transcript.open("a") as stream:
        stream.write(_line("user", "private again") + _dated(_answer("late"), 5))
        stream.write(_dated(_line("user", "next"), 6))
        stream.write(_dated(_answer("after", "msg-2"), 7))
    upload(_event(transcript, "SessionEnd"))
    assert [s["message"] for _, b in sent for s in b.get("steps", [])] == [
        "public",
        "next",
        "after",
    ]


def _texts_by_session(sent):
    """Every step sent so far, under its session's name."""
    texts: dict[str, list[str]] = {}
    for route, body in sent:
        if route == "batches":
            steps = texts.setdefault(body["session"], [])
            steps += [step["message"] for step in body["steps"]]
    return texts


def _subagents(transcript, **files):
    """Write each sub-agent's log beside the call that started it."""
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    for name, (call, text) in files.items():
        (folder / f"agent-{name}.jsonl").write_text(text)
        meta = json.dumps({"toolUseId": call})
        (folder / f"agent-{name}.meta.json").write_text(meta)


def test_subagents_of_a_private_turn_stay_private(transcript, sent, monkeypatch):
    """Each starts after tracing came back, one of them once a new prompt was sent."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    transcript.write_text(
        _dated(_line("user", "private"), 3)
        + _dated(_spawn("hidden"), 5)
        + _dated(_line("user", "next"), 8)
        + _dated(_spawn("shown"), 9)
    )
    # "inner" sorts before its parent, "outer", so its log is found first.
    _subagents(
        transcript,
        outer=(
            "hidden",
            _dated(_line("user", "private outer"), 6) + _dated(_spawn("nested"), 10),
        ),
        inner=("nested", _dated(_line("user", "private inner"), 11)),
        shown=("shown", _dated(_line("user", "public task"), 10)),
    )
    upload(_event(transcript, "SessionEnd"))
    assert _texts_by_session(sent) == {
        transcript.stem: ["next", ""],
        "shown": ["public task"],
    }


def _fork(call, second):
    """A fork's log: a copy of the call that started it, then its task and its work."""
    ref = json.dumps({"type": "fork-context-ref", "agentId": "a1", "contextLength": 19})
    result = {"type": "tool_result", "tool_use_id": call, "content": "Fork started"}
    task = {"type": "text", "text": f"<fork-boilerplate> {call}"}
    return (
        ref
        + "\n"
        + _dated(_spawn(call), second)
        + _dated(_line("user", [result, task]), second)
        + _dated(_answer(f"work {call}", f"msg-work-{call}"), second)
    )


@pytest.mark.parametrize("backwards", [False, True])
def test_a_fork_shows_under_the_agent_that_started_it(
    transcript, sent, monkeypatch, backwards
):
    """Two come from one reply, and a third from a helper, whichever log comes first."""
    from ge_cli._workflow_upload import upload

    found = Path.glob
    monkeypatch.setattr(
        Path, "glob", lambda *args: sorted(found(*args), reverse=backwards)
    )
    calls = [
        {"type": "tool_use", "id": call, "name": "Agent", "input": {}}
        for call in ("one", "two", "three")
    ]
    transcript.write_text(
        _dated(_line("user", "ask"), 1)
        + _dated(_line("assistant", calls, id="m", stop_reason="tool_use"), 1)
    )
    helper = _dated(_line("user", "task"), 1) + _dated(_spawn("nested"), 1)
    _subagents(
        transcript,
        a=("one", _fork("one", 1)),
        b=("nested", _fork("nested", 1)),
        c=("three", helper),
        d=("two", _fork("two", 1)),
    )
    upload(_event(transcript, "PostToolUse"))
    parents = {body["session"]: body["parent_session"] for _, body in sent}
    lead = transcript.stem
    assert parents == {lead: None, "a": lead, "b": "c", "c": lead, "d": lead}
    assert _texts_by_session(sent)["a"] == ["", "<fork-boilerplate> one"]


@pytest.mark.parametrize(("asked", "expected"), [(3, None), (5, ["work one"])])
def test_a_fork_after_a_switch_follows_its_parents_turn(
    transcript, sent, monkeypatch, asked, expected
):
    """Its own log holds no turn of its parent's, only the call."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    transcript.write_text(
        _dated(_line("user", "ask"), asked) + _dated(_spawn("one"), 6)
    )
    _subagents(transcript, kid=("one", _fork("one", 6)))
    upload(_event(transcript, "SessionEnd"))
    assert _texts_by_session(sent).get("kid") == expected


def test_a_fork_whose_own_call_was_saved_finds_its_parent(tmp_path):
    """Saved calls are left out like those just read."""
    from unittest.mock import Mock

    from ge_cli._workflow_batches import Destination, Session
    from ge_cli._workflow_cli import CLAUDE_CODE

    def load(root, file, name):
        """A session no batch was sent for, with the call an older read saved."""
        saved = {} if name == "lead" else {"spawned": ["one"]}
        row = {"session": name, "offset": 0, "last_batch": 0, "stopped": {}, **saved}
        return Session(root / f"{name}.json", file, root, row)

    file = tmp_path / "lead.jsonl"
    file.write_text(_spawn("one"))
    _subagents(file, kid=("one", _fork("one", 1)))
    lead = load(tmp_path, file, "lead")
    _, (kid, _) = CLAUDE_CODE.read_group(lead, Mock(spec=Destination), load)
    assert kid.row["parent_session"] == "lead"


def _refusing(monkeypatch, code, refused):
    """Answer *code* to the sessions in *refused* and accept the rest."""
    requests: list[tuple[str, dict]] = []

    def accept(request):
        """Record each request, then refuse it or return its last step."""
        body = json.loads(request.content)
        requests.append((request.url.path.rsplit("/", 1)[-1], body))
        if body.get("session") in refused:
            return httpx.Response(code)
        steps = body.get("steps")
        return _receipt(body.get("batch", 0), steps[-1]["step_id"] if steps else 0)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    return requests


@pytest.mark.parametrize("code", [413, 422])
def test_subagent_of_a_refused_parent_stays_private(transcript, monkeypatch, code):
    """The parent's turns are never saved, so nothing shows the prompt was public."""
    from ge_cli._workflow_upload import upload

    requests = _refusing(monkeypatch, code, {transcript.stem})
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    transcript.write_text(
        _dated(_line("user", "public"), 1)
        + _dated(_line("user", "private"), 3)
        + _dated(_spawn("call"), 5)
    )
    _subagents(transcript, child=("call", _dated(_line("user", "private task"), 6)))
    upload(_event(transcript, "PostToolUse"))
    assert _texts_by_session(requests) == {transcript.stem: ["public"]}


def test_subagent_of_a_parent_refused_later_stays_private(transcript, monkeypatch):
    """The turns saved from the parent's first batch end before the private one."""
    from ge_cli._workflow_upload import upload

    refused: set[str] = set()
    requests = _refusing(monkeypatch, 422, refused)
    transcript.write_text(_dated(_line("user", "ask"), 0))
    upload(_event(transcript, "UserPromptSubmit"))
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    refused.add(transcript.stem)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "more"), 1))
        stream.write(_dated(_line("user", "private"), 3))
        stream.write(_dated(_spawn("call"), 5))
    _subagents(transcript, child=("call", _dated(_line("user", "private task"), 6)))
    upload(_event(transcript, "PostToolUse"))
    assert _texts_by_session(requests) == {transcript.stem: ["ask", "more"]}


def test_a_refusal_before_any_switch_does_not_hide_a_subagent(transcript, monkeypatch):
    """It is sent at once, and after a switch once its parent's turns are known."""
    from ge_cli._workflow_upload import upload

    refused = {transcript.stem}
    requests = _refusing(monkeypatch, 422, refused)
    transcript.write_text(_dated(_line("user", "ask"), 0) + _dated(_spawn("call"), 0))
    _subagents(transcript, child=("call", _dated(_line("user", "task"), 1)))
    upload(_event(transcript, "PostToolUse"))
    assert _texts_by_session(requests)["child"] == ["task"]
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    refused.clear()
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "next"), 5))
    child = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
    with child.open("a") as stream:
        stream.write(_dated(_line("user", "message"), 6))
    upload(_event(transcript, "PostToolUse"))
    assert _texts_by_session(requests)["child"] == ["task", "message"]


def test_a_rewound_subagent_keeps_its_private_turn(transcript, monkeypatch):
    """The server lost its steps, so its log is read again from the first byte."""
    from ge_cli._workflow_upload import upload

    requests: list[tuple[str, dict]] = []
    lost: list[bool] = []

    def accept(request):
        """Store each batch until told to answer that the sub-agent has none."""
        body = json.loads(request.content)
        requests.append((request.url.path.rsplit("/", 1)[-1], body))
        if lost and body.get("session") == "child" and body.get("batch", 0) > 1:
            lost.clear()
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        steps = body.get("steps")
        return _receipt(body.get("batch", 0), steps[-1]["step_id"] if steps else 0)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_dated(_line("user", "ask"), 0) + _dated(_spawn("call"), 0))
    _subagents(transcript, child=("call", _dated(_line("user", "task"), 1)))
    child = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
    upload(_event(transcript, "PostToolUse"))
    with child.open("a") as stream:
        stream.write(_dated(_answer("work"), 1))
        stream.write(_dated(_line("user", "more"), 1))
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    with child.open("a") as stream:
        stream.write(_dated(_line("user", "private message"), 5))
    lost.append(True)
    upload(_event(transcript, "PostToolUse"))
    again = _texts_by_session(requests)["child"]
    assert again[-3:] == ["task", "work", "more"]
    assert "private" not in json.dumps(requests)


@pytest.mark.parametrize("calls,results", [(1, 1), (2, 2), (1, 0), (2, 1)])
def test_subagent_stop_tool_results(transcript, sent, calls, results):
    """A stopped child finishes on the last matching result, regardless of tool name."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "lead"))
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    child = folder / "agent-child.jsonl"
    tools = [
        {"type": "tool_use", "id": f"t{i}", "name": "HandOff", "input": {}}
        for i in range(calls)
    ]
    rows = [
        {"type": "attachment"},
        json.loads(_line("user", "task")),
        {"type": "attachment"},
        json.loads(_line("user", "details")),
        {"type": "attachment"},
        {"type": "api-request-shape"},
        {"type": "api-request-blob"},
        {"type": "api-request-blob"},
        {"type": "api-request"},
        json.loads(
            _line(
                "assistant",
                tools,
                id="m",
                stop_reason="tool_use",
                usage={"input_tokens": 10100, "output_tokens": 293},
            )
        ),
    ]
    for i in range(results):
        result = {"type": "tool_result", "tool_use_id": f"t{i}", "content": "done"}
        rows.append(json.loads(_line("user", [result])))
    rows.append({"type": "attachment"})
    child.write_text(
        "".join(json.dumps(dict(row, isSidechain=True)) + "\n" for row in rows)
    )
    upload(_event(transcript, "SubagentStop", agent_id="child"))
    upload(_event(transcript, "PostToolUse"))
    [batch] = [b for route, b in sent if route == "batches" and b["session"] == "child"]
    if calls != results:
        assert len(batch["steps"]) == 2 and batch["total_tokens"] == 0
        return
    assert batch["total_tokens"] == 10393
    assert len(batch["steps"]) == 3
    step = batch["steps"][2]
    assert [c["tool_call_id"] for c in step["tool_calls"]] == ["t0", "t1"][:calls]
    assert [r["content"] for r in step["observation"]["results"]] == ["done"] * calls


@pytest.mark.parametrize("late", ["PostToolUse", "Stop", "SubagentStop"])
def test_prompt_recovers_lost_resume_once(transcript, sent, late):
    """Late notifications cannot reopen the lead but its next prompt can."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "first"))
    upload(_event(transcript, "SessionEnd"))
    for event in (late, "UserPromptSubmit", "UserPromptSubmit"):
        with transcript.open("a") as stream:
            stream.write(_line("user", event))
        upload(_event(transcript, event))
    assert [body["reopen"] for route, body in sent if route == "batches"] == [
        False,
        False,
        True,
        False,
    ]


@pytest.mark.parametrize("end_first", [False, True])
def test_prompt_and_end_in_one_burst(transcript, sent, end_first):
    """An ended lead reopens on its prompt, with a new end only if it came later."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "first"))
    upload(_event(transcript, "SessionEnd"))
    [(checkpoint, _)] = state.sessions(Path.cwd(), WORKFLOW)
    first, second = (
        ("SessionEnd", "UserPromptSubmit")
        if end_first
        else ("UserPromptSubmit", "SessionEnd")
    )
    state.write_state(
        checkpoint.with_suffix("") / "0.wake",
        dict(kind=first, resume=False, agent=None),
    )
    with transcript.open("a") as stream:
        stream.write(_line("user", "second"))
    upload(_event(transcript, second))
    assert sent[2][1]["reopen"]
    assert [route for route, _ in sent[3:]] == ([] if end_first else ["end"])


def test_a_replayed_subagent_then_reads_its_parents_newer_turn(transcript, monkeypatch):
    """The retry keeps what it first knew; the bytes after it must not."""
    from ge_cli._workflow_upload import upload

    requests: list[tuple[str, dict]] = []

    def accept(request):
        """Lose the first reply about the sub-agent and take everything else."""
        body = json.loads(request.content)
        first = all(sent.get("session") != "child" for _, sent in requests)
        requests.append((request.url.path.rsplit("/", 1)[-1], body))
        if body.get("session") == "child" and first:
            raise httpx.ReadError("lost")
        steps = body.get("steps")
        return _receipt(body.get("batch", 0), steps[-1]["step_id"] if steps else 0)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    transcript.write_text(_dated(_line("user", "ask"), 0) + _dated(_spawn("call"), 0))
    _subagents(transcript, child=("call", _dated(_line("user", "task"), 1)))
    upload(_event(transcript, "PostToolUse"))
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 4, off=False)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "next"), 5))
    child = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
    with child.open("a") as stream:
        stream.write(_dated(_line("user", "message"), 6))
    upload(_event(transcript, "PostToolUse"))
    assert _texts_by_session(requests)["child"] == ["task", "task", "message"]


def test_off_during_read_never_submits_a_private_session(transcript, sent, monkeypatch):
    """A stale worker must not record a pending request for newly private data."""
    from ge_cli._workflow_batches import Session
    from ge_cli._workflow_upload import upload

    original = Session.read

    def read(session):
        """Cross both switches while this worker is collecting files."""
        _switch(monkeypatch, 2, off=True)
        transcript.write_text(_dated(_line("user", "private"), 3))
        _switch(monkeypatch, 4, off=False)
        return original(session)

    with monkeypatch.context() as worker:
        worker.setattr(Session, "read", read)
        upload(_event(transcript, "SessionEnd"))
    upload(_event(transcript, "PostToolUse"))
    assert not sent


def test_off_replay_undated_pending(transcript, sent, monkeypatch):
    """Retry already attempted bytes even if the first timestamp arrived while off."""
    from ge_cli._workflow_upload import upload

    first = []

    def lose(request):
        """Simulate a response lost before the first off period."""
        first.append(json.loads(request.content))
        raise httpx.ReadError("lost")

    transcript.write_text(_line("user", "before"))
    with monkeypatch.context() as worker:
        worker.setattr(
            _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(lose))
        )
        upload(_event(transcript, "PostToolUse"))
    _switch(monkeypatch, 2, off=True)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "private"), 3))
    _switch(monkeypatch, 4, off=False)
    upload(_event(transcript, "SessionEnd"))
    assert first[0]["steps"][0]["message"] == "before"
    assert sent == [("batches", first[0]), ("end", {"run": transcript.stem})]


def _spawn(call):
    """Record a pending Agent call in the spawner's own transcript."""
    return _line(
        "assistant",
        [{"type": "tool_use", "id": call, "name": "Agent", "input": {}}],
        id="msg-" + call,
        stop_reason="tool_use",
    )


@pytest.mark.parametrize("later_turn", [False, True])
def test_delayed_child_result_consumes_just_its_stop(transcript, sent, later_turn):
    """An old stop finishes its own tool call without forcing a newer answer."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "lead"))
    child = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text(_line("user", "child") + _spawn("task"))
    upload(_event(transcript, "SubagentStop", agent_id="child"))
    before = [route for route, _ in sent]
    with child.open("a") as stream:
        stream.write(
            _line(
                "user",
                [{"type": "tool_result", "tool_use_id": "task", "content": "late"}],
            )
        )
        if later_turn:
            stream.write(_answer("another turn"))
    upload(_event(transcript, "PostToolUse"))
    upload(_event(transcript, "PostToolUse"))
    steps = [
        step
        for route, body in sent
        if route == "batches" and body["session"] == "child"
        for step in body["steps"]
    ]
    assert [step["step_id"] for step in steps] == [1, 2]
    assert steps[1]["observation"]["results"][0]["content"] == "late"
    # Review #4333. The first stop still lacks its result, so the child stays open.
    assert before == ["batches", "batches"]
    assert [route for route, _ in sent] == ["batches", "batches", "batches", "end"]
    if later_turn:
        upload(_event(transcript, "SubagentStop", agent_id="child"))
        assert sent[-2][1]["steps"][0]["message"] == "another turn"


def test_delayed_lead_text_keeps_stop(transcript, sent):
    """A thinking fragment cannot consume the last answer's stop."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(
        _line("user", "prompt")
        + _line(
            "assistant",
            [{"type": "thinking", "thinking": "working"}],
            id="msg-1",
            stop_reason="end_turn",
        )
    )
    upload(_event(transcript, "Stop"))
    with transcript.open("a") as stream:
        stream.write(_answer("late"))
    upload(_event(transcript, "PostToolUse"))
    assert [s["message"] for _, b in sent for s in b["steps"]] == ["prompt", "late"]


@pytest.mark.parametrize("missing", ["metadata", "call", "legacy"])
def test_child_waits_for_parent_before_first_batch(transcript, sent, missing):
    """An unresolved parent can change until the first batch creates the session."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "lead") + _spawn("outer"))
    folder = transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    parent = folder / "agent-parent.jsonl"
    parent.write_text(
        _line("user", "work") + (_spawn("inner") if missing == "metadata" else "")
    )
    parent.with_suffix(".meta.json").write_text('{"toolUseId":"outer"}')
    child = folder / "agent-child.jsonl"
    child.write_text(_line("user", "child") + _answer("finished"))
    meta = child.with_suffix(".meta.json")
    if missing == "call":
        meta.write_text('{"toolUseId":"inner"}')
    upload(_event(transcript, "PostToolUse"))
    assert {body["session"] for _, body in sent} == {transcript.stem, "parent"}
    if missing == "metadata":
        meta.write_text('{"toolUseId":"inner"}')
    elif missing == "call":
        with parent.open("a") as stream:
            stream.write(_spawn("inner"))
    upload(_event(transcript, "PostToolUse"))
    if missing == "legacy":
        assert len(sent) == 2
        upload(_event(transcript, "SessionEnd"))
    [first] = [b for route, b in sent if route == "batches" and b["session"] == "child"]
    assert first["parent_session"] == (
        transcript.stem if missing == "legacy" else "parent"
    )
    if missing == "legacy":
        assert [s["message"] for s in first["steps"]] == ["child", "finished"]


@pytest.mark.parametrize(
    "raw",
    [
        b"o",
        b"",
        b"\xff",
        b"{}",
        b'{"boundaries":null}',
        b'{"boundaries":[1, false]}',
        b'{"boundaries":[3,2]}',
        b'{"boundaries":[1,NaN]}',
        b'{"boundaries":"12"}',
    ],
)
def test_damaged_history_stays_off(transcript, sent, raw):
    """Malformed history must never reclassify potentially private bytes as public."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import upload
    from ge_cli.main import app

    marker = state.marker(Path.cwd())
    marker.parent.mkdir(parents=True)
    marker.write_bytes(raw)
    transcript.write_text(_dated(_line("user", "private"), 3))
    runner = CliRunner()
    status = runner.invoke(app, ["workflow", "status"])
    upload(_event(transcript, "SessionEnd"))
    blocked = runner.invoke(
        app, ["workflow", "connect", WORKFLOW, "--key-stdin"], input=KEY
    )
    disabled = runner.invoke(app, ["workflow", "off"])
    assert disabled.exit_code == 0, disabled.exception
    assert status.exit_code == 0 and "Sending: off" in status.output
    reconnect = runner.invoke(
        app, ["workflow", "connect", WORKFLOW, "--key-stdin"], input=KEY
    )
    assert "se workflow off" in status.output and "connect" in status.output
    assert blocked.exit_code == 1 and "history" in blocked.output
    assert reconnect.exit_code == 0
    upload(_event(transcript, "SessionEnd"))
    assert not sent


def test_backward_clock_cannot_expose_a_private_turn(transcript, sent, monkeypatch):
    """Rolling back behind a prior reconnect makes future intervals uncertain."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 8, off=False)
    _switch(monkeypatch, 1, off=True)
    _switch(monkeypatch, 4, off=False)
    transcript.write_text(
        _dated(_line("user", "private"), 1)
        + _dated(_line("user", "uncertain"), 7)
        + _dated(_line("user", "public"), 9)
    )
    upload(_event(transcript, "SessionEnd"))
    assert [s["message"] for s in sent[0][1]["steps"]] == ["public"]


def test_reset_history_discards_pending_retry(transcript, sent, monkeypatch):
    """An older retry cannot bypass the repaired project's off interval."""
    from ge_cli._workflow_upload import upload

    def lose(request):
        """Make the first request fail before receiving a receipt."""
        raise httpx.ReadError("offline")

    transcript.write_text(_dated(_line("user", "unconfirmed"), 1))
    with monkeypatch.context() as offline:
        offline.setattr(
            _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(lose))
        )
        upload(_event(transcript, "PostToolUse"))
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 1, off=False)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "public"), 3))
    upload(_event(transcript, "SessionEnd"))
    assert [s["message"] for _, b in sent for s in b.get("steps", [])] == ["public"]


@pytest.mark.parametrize("undated", [False, True])
def test_a_session_begun_after_a_reset_is_read_from_its_start(
    transcript, sent, monkeypatch, undated
):
    """A hook woke it, so only its first work says when its turn began."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 1, off=False)
    woken = json.loads(_line("user", "<task-notification>made up"))
    lines = [json.dumps({**woken, "promptSource": "system"}), _answer("work")]
    lines = [_dated(line, 5) for line in lines]
    if undated:
        lines.insert(0, _line("user", "from before"))
    transcript.write_text("".join(lines))
    upload(_event(transcript, "SessionEnd"))
    messages = [step["message"] for _, body in sent for step in body.get("steps", [])]
    assert messages == ([] if undated else ["work"])


def test_blank_run_and_lane_use_implicit_run(transcript, sent, monkeypatch):
    """Blank overrides leave the default session run and whole-run end intact."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import upload
    from ge_cli.main import app

    monkeypatch.setenv("SE_WORKFLOW_RUN", "  ")
    monkeypatch.setenv("SE_WORKFLOW_LANE", " \t")
    transcript.write_text(_line("user", "start"))
    upload(_event(transcript, "Stop"))
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    assert sent[0][1]["run"] == transcript.stem and "lane" not in sent[0][1]
    assert sent[1:] == [("end", {**state.RUN_ENDED, "run": transcript.stem})]


@pytest.mark.parametrize("accepted", [False, True])
def test_reset_skips_pending_turn_but_keeps_next_fragment(
    transcript, monkeypatch, accepted
):
    """The next turn starts in the lost request's read, after the completed answer."""
    from ge_cli._workflow_upload import upload

    requests = []

    def accept(request):
        """Simulate either outcome of a missing response, then accept the next batch."""
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            raise httpx.ReadError("lost")
        if len(requests) == 2:
            return _receipt(1, int(accepted), stored=not accepted)
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    _switch(monkeypatch, 2, off=True)
    _switch(monkeypatch, 8, off=False)
    later = _dated(_line("user", "new"), 10)
    transcript.write_text(_dated(_answer("uncertain"), 9) + later[:20])
    upload(_event(transcript, "Stop"))
    assert [s["message"] for s in requests[0]["steps"]] == ["uncertain"]
    _switch(monkeypatch, 1, off=True)
    _switch(monkeypatch, 4, off=False)
    with transcript.open("a") as stream:
        stream.write(later[20:])
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: 1767225604)
        upload(_event(transcript, "PostToolUse"))
    assert requests[1]["steps"] == [] and requests[1]["batch"] == 1
    assert [(s["step_id"], s["message"]) for b in requests[2:] for s in b["steps"]] == [
        (2 if accepted else 1, "new")
    ]
    assert requests[-1]["total_tokens"] == (5 if accepted else 0)
    [(_, saved)] = state.sessions(Path.cwd(), WORKFLOW)
    assert saved["offset"] == transcript.stat().st_size


def test_damaged_history_refuses_connect_before_writing(transcript, monkeypatch):
    """A refused change must preserve the selected workflow and both saved keys."""
    from typer.testing import CliRunner

    from ge_cli.main import app

    monkeypatch.delenv("SE_WORKFLOW_ID")
    runner = CliRunner()
    args = ["workflow", "connect", WORKFLOW, "--key-stdin"]
    assert runner.invoke(app, args, input=KEY).exit_code == 0
    other = str(uuid4())
    state.key_path(other).write_text("existing-other-key")
    marker = state.marker(Path.cwd())
    marker.write_text("broken")
    result = runner.invoke(
        app, ["workflow", "connect", other, "--key-stdin"], input="replacement-key"
    )
    assert result.exit_code == 1 and "history" in result.output
    assert state.connection(Path.cwd())[1] == WORKFLOW
    assert state.key_path(WORKFLOW).read_text() == KEY
    assert state.key_path(other).read_text() == "existing-other-key"


@pytest.mark.parametrize("connect_during_wait", [False, True])
def test_off_resume_cancels_saved_end(
    transcript, sent, monkeypatch, connect_during_wait
):
    """Only a later enabled hook may send after a private resume."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_dated(_line("user", "before"), 1))
    upload(_event(transcript, "UserPromptSubmit"))
    _switch(monkeypatch, 2, off=True)
    upload(_event(transcript, "SessionEnd"))
    with monkeypatch.context() as worker:
        if connect_during_wait:
            worker.setattr(time, "sleep", lambda _: _switch(monkeypatch, 4, off=False))
        upload(_event(transcript, "SessionStart", source="resume"))
    assert len(sent) == 1
    if not connect_during_wait:
        _switch(monkeypatch, 4, off=False)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "after"), 5))
    upload(_event(transcript, "UserPromptSubmit"))
    assert [route for route, _ in sent] == ["batches", "batches"]
    assert sent[-1][1]["reopen"]
    assert [step["message"] for step in sent[-1][1]["steps"]] == ["after"]


def test_off_resume_for_unseen_session_creates_no_state(transcript, sent, monkeypatch):
    """A private resume with no prior upload needs no lifecycle record."""
    from ge_cli._workflow_upload import upload

    _switch(monkeypatch, 2, off=True)
    transcript.write_text(_dated(_line("user", "private"), 3))
    upload(_event(transcript, "SessionStart", source="resume"))
    assert not sent
    assert not state.sessions(Path.cwd(), WORKFLOW)
    assert not (state.home() / "sessions").exists()


@pytest.mark.parametrize("url", [42, URL + "?query", URL + "#fragment"])
def test_invalid_saved_address_records_upload_error(transcript, sent, url, monkeypatch):
    """A bad address leaves the last turn available for the next hook."""
    from ge_cli._workflow_upload import upload

    login = _push.load_login()
    _push.login_path().write_text(json.dumps({"url": url, "key": login.key}))
    transcript.write_text(_answer("final"))
    with monkeypatch.context() as patch:
        patch.setattr(_push, "client", lambda: pytest.fail("attempted HTTP"))
        upload(_event(transcript, "SessionEnd"))
    assert not sent
    row = state.sessions(Path.cwd(), WORKFLOW)[0][1]
    assert row["last_error"]["message"] == "invalid API address"

    _push.save_login(login)
    upload(_event(transcript, "PostToolUse"))
    assert sent[0][1]["steps"][0]["message"] == "final"
    assert sent[1] == ("end", {"run": transcript.stem})
    assert state.sessions(Path.cwd(), WORKFLOW)[0][1]["last_error"] is None


def _call(*calls, reply="msg-call"):
    """Build one line for each parallel call, repeating the reply's usage on each."""
    return [
        _line(
            "assistant",
            [{"type": "tool_use", "id": call, "name": "Bash", "input": {}}],
            id=reply,
            model="claude-opus-5-6",
            stop_reason="tool_use",
            usage={"input_tokens": 10, "output_tokens": 5},
        )
        for call in calls
    ]


def _result(call):
    """Build the line Claude Code writes when *call* finishes."""
    block = {"type": "tool_result", "tool_use_id": call, "content": f"{call} done"}
    return _line("user", [block])


def _batch(path, *calls, **extra):
    """Return the hook Claude Code runs once every call of a reply has finished."""
    listed = [
        dict(tool_name="Bash", tool_input={}, tool_use_id=call, tool_response="private")
        for call in calls
    ]
    return _event(path, "PostToolBatch", tool_calls=listed, **extra)


def _steps(sent, session):
    """Return the step numbers and call ids stored for *session*."""
    return [
        (step["step_id"], [c["tool_call_id"] for c in step.get("tool_calls", [])])
        for route, body in sent
        if route == "batches" and body["session"] == session
        for step in body["steps"]
    ]


@pytest.mark.parametrize("kind", ["PostToolBatch", "PostToolUse"])
def test_batch_hook_sends_a_finished_call_at_once(transcript, sent, kind):
    """Without the batch hook, a finished call still waits for a later line."""
    from ge_cli._workflow_upload import upload

    [call] = _call("a")
    transcript.write_text(_line("user", "go") + call + _result("a"))
    batch = kind == "PostToolBatch"
    own = _event(transcript, kind, tool_name="Bash", tool_use_id="a")
    upload(_batch(transcript, "a") if batch else own)
    finished = [(2, ["a"])] if batch else []
    assert _steps(sent, transcript.stem) == [(1, []), *finished]
    assert "private" not in json.dumps(sent)


def test_sender_uses_a_batch_hook_that_arrives_during_its_wait(
    transcript, sent, monkeypatch
):
    """The last tool's own hook sends the call, not the batch hook a wait later."""
    from ge_cli._workflow_upload import upload

    [call] = _call("a")
    transcript.write_text(_line("user", "go") + call)

    def arrive(seconds):
        """Leave the later hook's wake and the result line during the first wait."""
        [folder] = (state.home() / "sessions").glob("*/")
        wake = dict(kind="PostToolBatch", resume=False, agent=None, calls=["a"])
        state.write_state(folder / "9.wake", wake)
        with transcript.open("a") as stream:
            stream.write(_result("a"))
        monkeypatch.setattr(time, "sleep", lambda seconds: None)

    monkeypatch.setattr(time, "sleep", arrive)
    upload(_event(transcript, "PostToolUse"))
    assert _steps(sent, transcript.stem) == [(1, []), (2, ["a"])]
    assert len(list((state.home() / "sessions").glob("*/9.wake"))) == 1


def test_lost_reply_to_a_finished_call_is_repeated_the_same(transcript, monkeypatch):
    """The retry has no batch hook of its own, so it uses the one saved with it."""
    from ge_cli._workflow_upload import upload

    bodies = []

    def accept(request):
        """Store the first batch but lose its reply."""
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            raise httpx.ReadError("reply lost")
        return _receipt(1, 2, stored=False)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    [call] = _call("a")
    transcript.write_text(_line("user", "go") + call + _result("a"))
    upload(_batch(transcript, "a"))
    upload(_event(transcript, "PostToolUse"))
    assert [step["step_id"] for step in bodies[0]["steps"]] == [1, 2]
    assert bodies == [bodies[0]] * 2


def test_late_line_of_a_sent_reply_is_one_step_and_counts_no_tokens(transcript, sent):
    """Its line repeats the usage already counted with the reply's first step."""
    from ge_cli._workflow_upload import upload

    first, late = _call("a", "b")
    transcript.write_text(_line("user", "go") + first + _result("a"))
    upload(_batch(transcript, "a"))
    with transcript.open("a") as stream:
        stream.write(late + _result("b") + _answer("done"))
    upload(_event(transcript, "Stop"))
    assert _steps(sent, transcript.stem) == [(1, []), (2, ["a"]), (3, ["b"]), (4, [])]
    steps = [step for _, body in sent for step in body["steps"]]
    assert [("metrics" in step) for step in steps] == [False, True, False, True]
    assert sent[-1][1]["total_tokens"] == 15 + 5


def test_a_server_that_lost_the_session_gets_its_tokens_again(transcript, monkeypatch):
    """A resend from the start counts the reply that a batch hook sent early."""
    from ge_cli._workflow_upload import upload

    bodies = []

    def accept(request):
        """Forget the session once its first batch is stored."""
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 2:
            detail = {"last_batch": 0, "last_step_id": 0}
            return httpx.Response(409, json={"detail": detail})
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    [call] = _call("a")
    transcript.write_text(_line("user", "go") + call + _result("a"))
    upload(_batch(transcript, "a"))
    with transcript.open("a") as stream:
        stream.write(_answer("done"))
    upload(_event(transcript, "Stop"))
    assert [step["step_id"] for step in bodies[-1]["steps"]] == [1, 2, 3]
    assert bodies[-1]["total_tokens"] == 15 + 5


def test_batch_hook_sends_a_subagents_finished_calls(transcript, sent):
    """Its hook names the lead's file, so the call ids find the child's reply."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_line("user", "lead") + _spawn("task"))
    child = transcript.with_suffix("") / "subagents" / "agent-child.jsonl"
    child.parent.mkdir(parents=True)
    child.with_suffix(".meta.json").write_text(json.dumps({"toolUseId": "task"}))
    lines = [_line("user", "go"), *_call("a", "b"), _result("b"), _result("a")]
    child.write_text("".join(lines))
    upload(_batch(transcript, "a", "b", agent_id="child"))
    assert _steps(sent, "child") == [(1, []), (2, ["a", "b"])]
    assert _steps(sent, transcript.stem) == [(1, [])]
    assert "end" not in [route for route, _ in sent]


def test_non_grok_pending_retry_keeps_original_bytes(transcript, monkeypatch):
    """A Claude Code retry stays byte-identical as its file grows."""
    from ge_cli._workflow_upload import upload

    requests = []

    def handle(request):
        """Lose the second batch's receipt after accepting the first batch."""
        requests.append(request.content)
        if len(requests) == 2:
            raise httpx.ReadError("lost")
        body = json.loads(request.content)
        return _receipt(
            body["batch"], body["steps"][-1]["step_id"], stored=len(requests) != 3
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    transcript.write_text(_line("user", "start"))
    upload(_event(transcript, "UserPromptSubmit"))
    with transcript.open("a") as stream:
        stream.write(_answer("one"))
    upload(_event(transcript, "Stop"))
    with transcript.open("a") as stream:
        stream.write(_line("user", "later"))
    upload(_event(transcript, "UserPromptSubmit"))
    assert requests[1] == requests[2]
    assert [[s["message"] for s in json.loads(r)["steps"]] for r in requests] == [
        ["start"],
        ["one"],
        ["one"],
        ["later"],
    ]


#: When the forks in these tests start, on the clock `_dated` uses.
FORKED_AT = 1767225600 + 10


def _copied(transcript, shape):
    """The parent's finished turn as Claude Code 2.1.354 copies it into a fork's log."""
    extra: dict[str, object] = {"promptId": "the-forks-own-prompt"}
    if shape == "/branch":
        extra = {"forkedFrom": {"sessionId": "parent", "messageUuid": "copied"}}
    lines = [_line("user", "parent asks"), _answer("parent replies", "msg-parent")]
    return "".join(
        json.dumps({**json.loads(_dated(line, second)), **extra}) + "\n"
        for second, line in enumerate(lines, 1)
    )


def _start_fork(transcript, at=FORKED_AT):
    """Run the start hook as its worker does, which ignores a log not written yet."""
    from ge_cli._workflow_upload import upload

    with contextlib.suppress(FileNotFoundError):
        upload(_event(transcript, "SessionStart", source="fork"), at=at)


def _own_turn(second=11, name="msg-fork"):
    """A fork's first new turn, which its log dates after its start."""
    return _dated(_line("user", "fork asks"), second) + _dated(
        _answer("fork replies", name), second + 1
    )


def _messages(sent):
    """Every step sent, in order."""
    return [
        (step["step_id"], step["message"])
        for route, body in sent
        if route == "batches"
        for step in body["steps"]
    ]


OWN = [(1, "fork asks"), (2, "fork replies")]
ALL = [
    (1, "parent asks"),
    (2, "parent replies"),
    (3, "fork asks"),
    (4, "fork replies"),
]


@pytest.mark.parametrize("shape", ["--fork-session", "/branch"])
def test_a_fork_sends_only_its_own_steps(transcript, sent, shape):
    """Its parent's turns, copied into its log, add no step, number or token."""
    from ge_cli._workflow_upload import upload

    copied = _copied(transcript, shape)
    if shape == "/branch":
        transcript.write_text(copied)
    _start_fork(transcript)
    assert not sent
    transcript.write_text(copied + _own_turn())
    upload(_event(transcript, "Stop"))
    assert _messages(sent) == OWN
    assert sent[-1][1]["total_tokens"] == 5
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "again"), 13))
    upload(_event(transcript, "SessionEnd"))
    assert _messages(sent) == [*OWN, (3, "again")]
    assert sent[-1] == ("end", {"run": transcript.stem})


@pytest.mark.parametrize("at", ["hook lost", None, float("nan"), float("inf"), 9e11])
def test_a_fork_without_a_usable_start_drops_nothing(transcript, sent, at):
    """With no start to tell the copy by, the whole log is sent as before."""
    from ge_cli._workflow_upload import upload

    if at != "hook lost":
        _start_fork(transcript, at)
    transcript.write_text(_copied(transcript, "--fork-session") + _own_turn())
    upload(_event(transcript, "Stop"))
    assert _messages(sent) == ALL


def test_a_fork_prompted_in_the_millisecond_it_started_keeps_its_prompt(
    transcript, sent
):
    """Claude Code cuts its times to the millisecond, so that prompt sorts earlier."""
    from ge_cli._workflow_upload import upload

    _start_fork(transcript, FORKED_AT + 0.0004)
    transcript.write_text(_copied(transcript, "--fork-session") + _own_turn(10))
    upload(_event(transcript, "Stop"))
    assert _messages(sent) == OWN


def test_a_fork_closed_without_a_prompt_sends_nothing(transcript, sent):
    """A log that holds only the copy starts no session and ends no run."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_copied(transcript, "/branch"))
    _start_fork(transcript)
    upload(_event(transcript, "SessionEnd"))
    assert not sent


def test_a_fork_started_while_off_keeps_its_parents_turns_back(
    transcript, sent, monkeypatch
):
    """Turns the parent had while tracing was on are not sent again after a switch."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_copied(transcript, "/branch"))
    _switch(monkeypatch, 5, off=True)
    _start_fork(transcript)
    _switch(monkeypatch, 15, off=False)
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "private"), 12) + _own_turn(16))
    upload(_event(transcript, "Stop"))
    assert _messages(sent) == OWN


def test_a_fork_replayed_from_its_start_still_skips_the_copy(transcript, monkeypatch):
    """A server that lost the session gets the fork's own steps again, no others."""
    from ge_cli._workflow_upload import upload

    bodies = []

    def accept(request):
        """Forget everything once, when the second turn arrives."""
        body = json.loads(request.content)
        bodies.append([step["message"] for step in body["steps"]])
        if len(bodies) == 2:
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    _start_fork(transcript)
    transcript.write_text(_copied(transcript, "--fork-session") + _own_turn())
    upload(_event(transcript, "Stop"))
    with transcript.open("a") as stream:
        stream.write(_dated(_line("user", "again"), 13))
    upload(_event(transcript, "UserPromptSubmit"))
    assert bodies[2] == ["fork asks", "fork replies", "again"]


@pytest.mark.parametrize("lost", [False, True])
def test_a_forks_summary_of_its_parents_private_turns_stays_back(
    transcript, monkeypatch, lost
):
    """A compacted fork can repeat what its parent did while tracing was off."""
    from ge_cli._workflow_upload import upload

    bodies = []

    def accept(request):
        """Keep each batch, or forget everything when the second one arrives."""
        body = json.loads(request.content)
        bodies.append([step["message"] for step in body["steps"]])
        if lost and len(bodies) == 2:
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        return _receipt(body["batch"], body["steps"][-1]["step_id"])

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    _switch(monkeypatch, 0, off=True)
    _switch(monkeypatch, 5, off=False)
    _start_fork(transcript)
    transcript.write_text(_copied(transcript, "--fork-session") + _own_turn())
    upload(_event(transcript, "Stop"))
    recap = {**json.loads(_line("user", "parent asked")), "isCompactSummary": True}
    with transcript.open("a") as stream:
        stream.write(_dated(json.dumps(recap), 13) + _dated(_line("user", "again"), 14))
    upload(_event(transcript, "UserPromptSubmit"))
    own = [text for _, text in OWN]
    assert bodies == [own, ["again"], *([[*own, "again"]] if lost else [])]


def test_a_forks_start_is_noted_before_the_hook_lets_go(transcript, sent, monkeypatch):
    """Claude Code writes the first prompt once the hook returns, so a worker that
    looks at the clock later would take that prompt for a copied one."""
    launched = []
    monkeypatch.setattr(
        _entry.subprocess, "Popen", lambda args, **kwargs: launched.append(args)
    )
    monkeypatch.setattr(time, "time", lambda: float(FORKED_AT))
    _entry.launch_hook()
    # An older worker takes the first word that is no option for the CLI's name.
    assert all(arg.startswith("-") for arg in launched[0][4:])
    transcript.write_text(_copied(transcript, "--fork-session") + _own_turn())
    for name, extra in (("SessionStart", {"source": "fork"}), ("Stop", {})):
        monkeypatch.setattr(time, "time", lambda: FORKED_AT + 30.0)
        monkeypatch.setattr(sys, "argv", launched[0][3:])
        monkeypatch.setattr(
            sys, "stdin", io.StringIO(json.dumps(_event(transcript, name, **extra)))
        )
        runpy.run_module("ge_cli._workflow_upload", run_name="__main__")
    assert _messages(sent) == OWN


def test_a_resume_still_sends_its_whole_log(transcript, sent):
    """Only a fork's log opens with another session's turns."""
    from ge_cli._workflow_upload import upload

    transcript.write_text(_copied(transcript, "--fork-session"))
    upload(_event(transcript, "SessionStart", source="resume"), at=FORKED_AT)
    with transcript.open("a") as stream:
        stream.write(_own_turn())
    upload(_event(transcript, "Stop"))
    assert _messages(sent) == ALL


@pytest.mark.parametrize(
    ("variable", "value", "error"),
    [
        # httpx reads `hunter2`, the start of this password, as the port.
        ("HTTPS_PROXY", "http://user:hunter2/x@proxy:3128", "InvalidURL"),
        ("HTTPS_PROXY", "ftp://proxy:21", "ValueError"),
        ("SSL_CERT_FILE", "/nonexistent/ca.pem", "FileNotFoundError"),
    ],
)
def test_client_that_cannot_start_shows_in_status(
    transcript, monkeypatch, variable, value, error
):
    """The saved error names only its type, and a later hook sends the steps."""
    from typer.testing import CliRunner

    from ge_cli._workflow_upload import main, upload
    from ge_cli.main import app

    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    posted = []

    def post(client, url, *, json, headers):
        """Accept the batch and the end that follows it."""
        posted.append((url.rsplit("/", 1)[-1], json))
        if url.endswith("/end"):
            body = {"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            return httpx.Response(200, json=body)
        return _receipt(json["batch"], json["steps"][-1]["step_id"])

    monkeypatch.setattr(httpx.Client, "post", post)
    transcript.write_text(_answer("final"))
    event = _event(transcript, "SessionEnd")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    with monkeypatch.context() as broken:
        broken.setenv(variable, value)
        main()
    assert not posted
    status = CliRunner().invoke(app, ["workflow", "status"])
    assert status.exit_code == 0
    assert f"Last error: could not make the HTTP client ({error})" in status.output
    assert "hunter2" not in status.output and KEY not in status.output
    [(path, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["offset"] == 0 and "hunter2" not in path.read_text()

    upload(_event(transcript, "PostToolUse"))
    assert [route for route, _ in posted] == ["batches", "end"]
    assert posted[0][1]["steps"][0]["message"] == "final"
    assert state.sessions(Path.cwd(), WORKFLOW)[0][1]["last_error"] is None
