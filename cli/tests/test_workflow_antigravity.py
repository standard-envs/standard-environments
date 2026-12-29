"""Antigravity workflow tracing with made-up hook events and transcript records."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli._workflow_upload import upload

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
SESSION = "made-up-session"


def test_background_output_from_off_period_stays_private_after_worker_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late off-period result and a reply quoting it remain private until idle."""
    project = tmp_path / "project"
    (project / ".se").mkdir(parents=True)
    (project / ".se" / "workflow.json").write_text(
        json.dumps({"workflow_id": WORKFLOW})
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    for name in (
        "SE_WORKFLOW_ID",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
    key = state.key_path(WORKFLOW)
    key.parent.mkdir(parents=True)
    key.write_text("made-up-workflow-key")
    state.write_state(state.marker(project), {"boundaries": [100.0, 200.0]})
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    batches: list[dict[str, Any]] = []

    def accept(request: httpx.Request) -> httpx.Response:
        """Return receipts for consecutively accepted made-up batches."""
        body = json.loads(request.content)
        batches.append(body)
        count = sum(len(batch["steps"]) for batch in batches)
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "session",
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": count,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    path = (
        tmp_path
        / ".gemini/antigravity-cli/brain"
        / SESSION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    path.parent.mkdir(parents=True)

    def write(kind: str, text: str, timestamp: str, **fields: Any) -> None:
        """Append one invented record in the captured Antigravity shape."""
        with path.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "type": kind,
                        "content": text,
                        "created_at": timestamp,
                        "source": "fixture",
                        "status": "DONE",
                        "step_index": 1,
                        **fields,
                    }
                )
                + "\n"
            )

    def hook(kind: str, **fields: Any) -> None:
        """Deliver a captured-shape event to the real workflow uploader."""
        upload(
            {
                "hookEventName": kind,
                "conversationId": SESSION,
                "rootConversationId": SESSION,
                "transcriptPath": str(path),
                "cwd": str(project),
                **fields,
            },
            cli="antigravity",
        )

    write("USER_INPUT", "private question", "1970-01-01T00:02:30+00:00")
    write(
        "PLANNER_RESPONSE",
        "",
        "1970-01-01T00:02:31+00:00",
        tool_calls=[{"name": "run_command", "args": {"command": "private command"}}],
    )
    write("GENERIC", "running", "1970-01-01T00:02:32+00:00", status="RUNNING")
    write("SYSTEM_MESSAGE", "private result", "1970-01-01T00:03:30+00:00")
    write("PLANNER_RESPONSE", "private result quoted", "1970-01-01T00:03:31+00:00")
    hook("PostInvocation")
    hook("Stop", fullyIdle=False)
    assert not any(batch["steps"] for batch in batches)
    import importlib

    from ge_cli import _workflow_upload

    importlib.reload(_workflow_upload)
    hook("Stop", fullyIdle=True)
    write("USER_INPUT", "public question", "1970-01-01T00:03:40+00:00")
    write("PLANNER_RESPONSE", "public answer", "1970-01-01T00:03:41+00:00")
    hook("PostInvocation")
    assert [step["message"] for batch in batches for step in batch["steps"]] == [
        "public question",
        "public answer",
    ]
    assert "private" not in json.dumps(batches)


def test_connect_preserves_other_hooks_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connecting twice keeps an existing user's named hook and its settings."""
    from typer.testing import CliRunner

    from ge_cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.chdir(tmp_path)
    _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"workflow_id": WORKFLOW, "name": "made-up workflow"}
                )
            )
        ),
    )
    path = tmp_path / ".gemini/config/hooks.json"
    path.parent.mkdir(parents=True)
    theirs = {"enabled": True, "Stop": [{"command": "existing"}]}
    path.write_text(json.dumps({"my-hooks": theirs}))
    result = CliRunner().invoke(
        app,
        ["workflow", "connect", WORKFLOW, "--cli", "antigravity"],
        input="made-up-workflow-key\n",
    )
    assert result.exit_code == 0, result.output
    saved = json.loads(path.read_text())
    assert saved["my-hooks"] == theirs
    assert len(saved) == 2
    from ge_cli._workflow_cli import hook_command

    assert saved["standardenvs-workflow"]["SessionStart"] == [
        {"command": f"{hook_command('antigravity')} --session-start"}
    ]
    before = path.read_bytes()
    again = CliRunner().invoke(
        app,
        ["workflow", "connect", WORKFLOW, "--cli", "antigravity"],
        input="made-up-workflow-key\n",
    )
    assert again.exit_code == 0, again.output
    assert path.read_bytes() == before


class FixtureSession:
    """A made-up transcript and an in-memory receipt server for workflow hooks."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Connect a scratch project and isolate all settings under tmp_path."""
        self.project = tmp_path / "project"
        (self.project / ".se").mkdir(parents=True)
        (self.project / ".se/workflow.json").write_text(
            json.dumps({"workflow_id": WORKFLOW})
        )
        monkeypatch.chdir(self.project)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
        for name in (
            "SE_WORKFLOW_ID",
            "SE_WORKFLOW_RUN",
            "SE_WORKFLOW_LANE",
            "SE_WORKFLOW_SEAT",
        ):
            monkeypatch.delenv(name, raising=False)
        _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
        key = state.key_path(WORKFLOW)
        key.parent.mkdir(parents=True)
        key.write_text("made-up-workflow-key")
        monkeypatch.setattr(time, "sleep", lambda _: None)
        self.batches: list[dict[str, Any]] = []

        def accept(request: httpx.Request) -> httpx.Response:
            """Accept batches with independently counted contiguous steps."""
            body = json.loads(request.content)
            self.batches.append(body)
            return httpx.Response(
                200,
                json={
                    "run_id": "run",
                    "session_id": "session",
                    "stored": True,
                    "last_batch": body["batch"],
                    "last_step_id": sum(
                        len(batch["steps"])
                        for batch in self.batches
                        if batch["session"] == body["session"]
                    ),
                },
            )

        monkeypatch.setattr(
            _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
        )
        self.path = (
            tmp_path
            / ".gemini/antigravity-cli/brain"
            / SESSION
            / ".system_generated/logs/transcript_full.jsonl"
        )
        self.path.parent.mkdir(parents=True)

    def write(self, kind: str, text: str, second: int, **fields: Any) -> None:
        """Append a captured-shape record at a pinned Unix time."""
        from datetime import UTC, datetime

        with self.path.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "type": kind,
                        "content": text,
                        "created_at": datetime.fromtimestamp(second, UTC).isoformat(),
                        "source": "fixture",
                        "status": "DONE",
                        "step_index": 1,
                        **fields,
                    }
                )
                + "\n"
            )

    def hook(self, kind: str, **fields: Any) -> None:
        """Wake the real uploader with a captured-shape event."""
        upload(
            {
                "hookEventName": kind,
                "conversationId": SESSION,
                "rootConversationId": SESSION,
                "transcriptPath": str(self.path),
                "cwd": str(self.project),
                **fields,
            },
            cli="antigravity",
        )

    def switches(self, *boundaries: float) -> None:
        """Set a pinned tracing history without waiting for wall time."""
        state.write_state(state.marker(self.project), {"boundaries": list(boundaries)})

    def messages(self) -> list[str]:
        """Return the messages accepted by the local receipt server."""
        return [step["message"] for batch in self.batches for step in batch["steps"]]


@pytest.fixture
def agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FixtureSession:
    """Provide a scratch Antigravity session using invented data."""
    return FixtureSession(tmp_path, monkeypatch)


def test_repaired_history_releases_a_running_session_after_idle(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repaired history resets the old switch count and later idle releases it."""
    agy.switches(10.0, 20.0, 30.0, 40.0)
    agy.write("USER_INPUT", "before repair", 45)
    agy.hook("Stop", fullyIdle=True)
    assert agy.messages() == ["before repair"]
    state.marker(agy.project).write_text("damaged")
    monkeypatch.setattr(time, "time", lambda: 100.0)
    with state.tracing_switch(agy.project, off=True):
        pass
    monkeypatch.setattr(time, "time", lambda: 99.0)
    with state.tracing_switch(agy.project, off=False):
        pass
    assert len(state.off_periods(agy.project).boundaries) == 2
    agy.write("USER_INPUT", "held after repair", 110)
    agy.hook("PostInvocation")
    assert agy.messages() == ["before repair"]
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "after idle", 120)
    agy.hook("PostInvocation")
    assert agy.messages() == ["before repair", "after idle"]


def test_first_idle_after_history_repair_releases_later_work(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first idle wake after repair must survive the reset of old state."""
    agy.switches(10.0, 20.0, 30.0, 40.0)
    agy.write("USER_INPUT", "before repair", 45)
    agy.hook("Stop", fullyIdle=True)
    assert agy.messages() == ["before repair"]
    state.marker(agy.project).write_text("damaged")
    monkeypatch.setattr(time, "time", lambda: 100.0)
    with state.tracing_switch(agy.project, off=True):
        pass
    with state.tracing_switch(agy.project, off=False):
        pass
    agy.write("GENERIC", "private running", 90, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result", 110)
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "after idle", 120)
    agy.hook("PostInvocation")
    assert agy.messages() == ["before repair", "after idle"]


def test_no_running_call_sends_first_prompt_after_reconnect(
    agy: FixtureSession,
) -> None:
    """A completed text-only off turn does not wait for a later idle Stop."""
    agy.switches(100.0)
    agy.write("USER_INPUT", "private question", 150)
    agy.write("PLANNER_RESPONSE", "private answer", 151)
    agy.hook("Stop", fullyIdle=True)
    assert not agy.batches
    saved = "".join(path.read_text() for path in state.home().rglob("*.wake"))
    assert "private question" not in saved
    assert "private answer" not in saved
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "public question", 210)
    agy.hook("PostInvocation")
    assert agy.messages() == ["public question"]
    agy.write("PLANNER_RESPONSE", "public answer", 211)
    agy.hook("PostInvocation")
    assert agy.messages() == ["public question", "public answer"]


def test_sent_steps_remain_when_the_turn_crosses_a_switch(agy: FixtureSession) -> None:
    """A switch keeps accepted on-period steps and hides the remaining crossing turn."""
    agy.write("USER_INPUT", "on question", 90)
    agy.write("PLANNER_RESPONSE", "on answer", 95)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "on answer"]
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result", 210)
    agy.write("PLANNER_RESPONSE", "private answer", 211)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "on answer"]
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "new question", 220)
    agy.write("PLANNER_RESPONSE", "new answer", 221)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "on answer", "new question", "new answer"]


def test_named_log_rejects_other_homes_and_symlinks(
    agy: FixtureSession, tmp_path: Path
) -> None:
    """A hook cannot read another session or follow a link out of the CLI home."""
    other = tmp_path / "other" / "transcript_full.jsonl"
    other.parent.mkdir()
    other.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "content": "other private",
                "created_at": "1970-01-01T00:01:30Z",
                "source": "fixture",
                "status": "DONE",
                "step_index": 1,
            }
        )
        + "\n"
    )
    upload(
        {
            "hookEventName": "PostInvocation",
            "conversationId": SESSION,
            "rootConversationId": SESSION,
            "transcriptPath": str(other),
            "cwd": str(agy.project),
        },
        cli="antigravity",
    )
    agy.path.symlink_to(other)
    agy.hook("PostInvocation")
    assert not agy.batches


def test_an_old_idle_wake_cannot_release_a_later_off_period(
    agy: FixtureSession,
) -> None:
    """An idle marker from before the switch cannot release a new quarantine."""
    agy.write("USER_INPUT", "on question", 90)
    agy.hook("Stop", fullyIdle=True)
    assert agy.messages() == ["on question"]
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result", 210)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question"]
    agy.hook("Stop", fullyIdle=False)
    assert agy.messages() == ["on question"]


def test_idle_boundary_waits_for_a_partial_record(agy: FixtureSession) -> None:
    """The suffix of an off-period record never escapes after an idle Stop."""
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    with agy.path.open("ab") as stream:
        stream.write(b'{"type":"SYSTEM_MESSAGE","content":"private')
    agy.hook("Stop", fullyIdle=True)
    assert not agy.messages()
    with agy.path.open("ab") as stream:
        stream.write(b' result","created_at":"1970-01-01T00:03:30Z"}\n')
    agy.write("USER_INPUT", "public question", 220)
    agy.hook("PostInvocation")
    assert agy.messages() == ["public question"]
    assert "private" not in json.dumps(agy.batches)


def test_running_before_switch_stays_private_after_reconnect(
    agy: FixtureSession,
) -> None:
    """An uncompleted on-period command can still run throughout an off interval."""
    agy.write("USER_INPUT", "on question", 90)
    agy.write("GENERIC", "on running", 95, status="RUNNING")
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "on running"]
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "private question", 150)
    agy.write("PLANNER_RESPONSE", "private answer", 151)
    agy.write("USER_INPUT", "new question", 210)
    agy.write("SYSTEM_MESSAGE", "private result", 211)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "on running"]
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "safe question", 220)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "on running", "safe question"]


def test_child_idle_does_not_release_the_lead(agy: FixtureSession) -> None:
    """Only the lead's idle event can release its private background result."""
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result", 210)
    agy.hook("PostInvocation")
    child = (
        agy.path.parents[3]
        / "made-up-child/.system_generated/logs/transcript_full.jsonl"
    )
    child.parent.mkdir(parents=True)
    child.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "content": "child private",
                "created_at": "1970-01-01T00:02:30Z",
                "source": "fixture",
                "status": "DONE",
                "step_index": 1,
            }
        )
        + "\n"
    )
    upload(
        {
            "hookEventName": "Stop",
            "conversationId": "made-up-child",
            "rootConversationId": SESSION,
            "transcriptPath": str(child),
            "cwd": str(agy.project),
            "fullyIdle": True,
        },
        cli="antigravity",
    )
    agy.write("USER_INPUT", "later question", 220)
    agy.hook("PostInvocation")
    assert "private result" not in json.dumps(agy.batches)
    assert "later question" not in agy.messages()
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "safe question", 230)
    agy.hook("PostInvocation")
    assert agy.messages() == ["safe question"]


def test_lost_reply_is_replayed_without_repeating_steps(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored batch with a lost answer is retried and advances only once."""
    calls: list[dict[str, Any]] = []
    accepted: dict[int, dict[str, Any]] = {}

    def accept(request: httpx.Request) -> httpx.Response:
        """Store the first batch but lose its reply, then return its receipt."""
        body = json.loads(request.content)
        calls.append(body)
        batch = body["batch"]
        if batch not in accepted:
            accepted[batch] = body
            if len(calls) == 1:
                raise httpx.ReadError("lost response", request=request)
        count = sum(len(item["steps"]) for item in accepted.values())
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "session",
                "stored": False,
                "last_batch": batch,
                "last_step_id": count,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    agy.write("USER_INPUT", "question", 90)
    agy.write("PLANNER_RESPONSE", "answer", 95)
    agy.hook("PostInvocation")
    agy.hook("PostInvocation")
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert [
        step["message"] for body in accepted.values() for step in body["steps"]
    ] == ["question", "answer"]


def test_pending_receipt_survives_an_off_period(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost on-period reply is reconciled after idle without exposing off text."""
    calls: list[dict[str, Any]] = []
    accepted: dict[int, dict[str, Any]] = {}

    def accept(request: httpx.Request) -> httpx.Response:
        """Store each new batch once, dropping the first response."""
        body = json.loads(request.content)
        calls.append(body)
        batch = body["batch"]
        fresh = batch not in accepted
        accepted.setdefault(batch, body)
        if len(calls) == 1:
            raise httpx.ReadError("lost response", request=request)
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "session",
                "stored": fresh,
                "last_batch": batch,
                "last_step_id": sum(len(item["steps"]) for item in accepted.values()),
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    agy.write("USER_INPUT", "on question", 90)
    agy.hook("PostInvocation")
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result", 210)
    agy.hook("PostInvocation")
    assert len(calls) == 1
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "safe question", 220)
    agy.hook("PostInvocation")
    assert [
        step["message"] for body in accepted.values() for step in body["steps"]
    ] == ["on question", "safe question"]
    assert "private" not in json.dumps(calls)


def test_completed_on_period_call_does_not_delay_next_prompt(
    agy: FixtureSession,
) -> None:
    """An idle Stop closes earlier calls before a later text-only off interval."""
    agy.write("USER_INPUT", "on question", 90)
    agy.write(
        "PLANNER_RESPONSE",
        "checking",
        91,
        tool_calls=[{"name": "read_file", "args": {"path": "made-up"}}],
    )
    agy.write("GENERIC", "on result", 92)
    agy.hook("Stop", fullyIdle=True)
    assert agy.messages() == ["on question", "checking", "on result"]
    agy.switches(100.0)
    agy.write("USER_INPUT", "private question", 150)
    agy.write("PLANNER_RESPONSE", "private answer", 151)
    agy.hook("Stop", fullyIdle=True)
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "public question", 210)
    agy.hook("PostInvocation")
    assert agy.messages() == ["on question", "checking", "on result", "public question"]


def test_call_after_idle_during_wake_window_remains_active(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle Stop cannot clear a new call appended during its one-second window."""
    agy.write("USER_INPUT", "first question", 90)
    agy.write("PLANNER_RESPONSE", "first answer", 91)
    appended = False

    def append_next_turn(_: float) -> None:
        """Write a new turn after the Stop was captured but before its read."""
        nonlocal appended
        if not appended:
            appended = True
            agy.write("USER_INPUT", "second question", 92)
            agy.write("GENERIC", "second running", 93, status="RUNNING")

    monkeypatch.setattr(time, "sleep", append_next_turn)
    agy.hook("Stop", fullyIdle=True)
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "private question", 150)
    agy.write("PLANNER_RESPONSE", "private answer", 151)
    agy.write("USER_INPUT", "new question", 210)
    agy.write("SYSTEM_MESSAGE", "private output", 211)
    agy.hook("PostInvocation")
    assert "private output" not in agy.messages()
    assert "new question" not in agy.messages()


def test_second_switch_does_not_release_earlier_unresolved_call(
    agy: FixtureSession,
) -> None:
    """Another off/on cycle cannot discard an earlier unresolved command barrier."""
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    agy.write("PLANNER_RESPONSE", "private quote", 210)
    agy.hook("PostInvocation")
    assert not agy.messages()
    agy.switches(100.0, 200.0, 250.0, 300.0)
    agy.write("USER_INPUT", "another private prompt", 260)
    agy.write("PLANNER_RESPONSE", "another private answer", 261)
    agy.write("USER_INPUT", "premature question", 310)
    agy.write("SYSTEM_MESSAGE", "private result", 311)
    agy.hook("PostInvocation")
    assert not agy.messages()
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "safe question", 320)
    agy.hook("PostInvocation")
    assert agy.messages() == ["safe question"]


def test_multiple_switches_before_first_wake_keep_earlier_running_call_private(
    agy: FixtureSession,
) -> None:
    """An unread earlier off interval is considered alongside the latest one."""
    agy.switches(100.0, 200.0, 250.0, 300.0)
    agy.write("GENERIC", "private running", 150, status="RUNNING")
    agy.write("USER_INPUT", "private next question", 260)
    agy.write("PLANNER_RESPONSE", "private next answer", 261)
    agy.write("USER_INPUT", "premature question", 310)
    agy.write("SYSTEM_MESSAGE", "private result", 311)
    agy.hook("PostInvocation")
    assert not agy.messages()
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "safe question", 320)
    agy.hook("PostInvocation")
    assert agy.messages() == ["safe question"]


def test_terminal_settings_name_the_antigravity_run(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook with terminal settings uses its chosen run, seat and lane."""
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "another-project-run")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "another-project-lane")
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "another-project-seat")
    agy.write("USER_INPUT", "made-up question", 90)
    agy.write("PLANNER_RESPONSE", "made-up answer", 91)
    agy.hook("PostInvocation")
    assert agy.messages() == ["made-up question", "made-up answer"]
    [batch] = agy.batches
    assert (batch["run"], batch["seat"], batch["lane"]) == (
        "another-project-run",
        "another-project-seat",
        "another-project-lane",
    )


def test_installed_hooks_use_the_connect_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every Antigravity event invokes the installation that ran connect."""
    from ge_cli import _workflow_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    install = tmp_path / "se install"
    install.mkdir()
    monkeypatch.setattr(_workflow_cli.sys, "executable", str(install / "python"))
    monkeypatch.setattr(_workflow_cli.sys, "argv", [str(install / "se")])
    monkeypatch.setattr(
        _workflow_cli.site, "getuserbase", lambda: str(install / "user")
    )
    _, content = _workflow_cli._antigravity_add_hooks()
    hooks = json.loads(content)["standardenvs-workflow"]
    command = _workflow_cli.hook_command("antigravity")
    assert hooks["PostInvocation"][0]["command"] == command
    assert hooks["Stop"][0]["command"] == f"{command} --capture-pos"
    assert hooks["PostToolUse"][0]["hooks"][0]["command"] == command


def test_connect_updates_previous_installation_hook_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconnect upgrades existing commands in place while preserving user hooks."""
    from ge_cli import _workflow_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    install = tmp_path / "new install"
    install.mkdir()
    monkeypatch.setattr(_workflow_cli.sys, "executable", str(tmp_path / "old/python"))
    monkeypatch.setattr(_workflow_cli.sys, "argv", [str(tmp_path / "old/se")])
    monkeypatch.setattr(
        _workflow_cli.site, "getuserbase", lambda: str(install / "user")
    )
    previous = _workflow_cli.hook_command("antigravity")
    monkeypatch.setattr(_workflow_cli.sys, "executable", str(install / "python"))
    monkeypatch.setattr(_workflow_cli.sys, "argv", [str(install / "se")])
    path = tmp_path / ".gemini/config/hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "standardenvs-workflow": {
                    "enabled": True,
                    "Stop": [
                        {"command": "user-hook"},
                        {"command": previous},
                    ],
                }
            }
        )
    )
    _, content = _workflow_cli._antigravity_add_hooks()
    expected = f"{_workflow_cli.hook_command('antigravity')} --capture-pos"
    hooks = json.loads(content)["standardenvs-workflow"]["Stop"]
    assert hooks == [{"command": "user-hook"}, {"command": expected}]
    path.write_text(content)
    _, again = _workflow_cli._antigravity_add_hooks()
    assert json.loads(again)["standardenvs-workflow"]["Stop"] == hooks


def _deliver_captured_stop(
    monkeypatch: pytest.MonkeyPatch,
    captured: Any,
    event: dict[str, Any],
) -> None:
    """Deliver a previously accepted Stop hook without recomputing its boundary."""
    import dataclasses

    from ge_cli import _workflow_cli as registry

    replaced = dataclasses.replace(
        registry.ANTIGRAVITY, accept_hook=lambda _e: captured
    )
    original = registry.WORKFLOW_CLIS
    monkeypatch.setattr(
        registry, "WORKFLOW_CLIS", {**original, "antigravity": replaced}
    )
    try:
        upload(event, cli="antigravity")
    finally:
        monkeypatch.setattr(registry, "WORKFLOW_CLIS", original)


def test_delayed_stop_does_not_free_newer_running_command(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed Stop processed after a newer command never marks that command idle."""
    from ge_cli import _workflow_cli as registry

    agy.write("USER_INPUT", "first", 90)
    agy.write("PLANNER_RESPONSE", "first answer", 91)
    stop_event = {
        "hookEventName": "Stop",
        "conversationId": SESSION,
        "rootConversationId": SESSION,
        "transcriptPath": str(agy.path),
        "cwd": str(agy.project),
        "fullyIdle": True,
    }
    captured = registry.ANTIGRAVITY.accept_hook(stop_event)
    assert captured is not None

    agy.write("USER_INPUT", "second", 92)
    agy.write("GENERIC", "second running", 93, status="RUNNING")
    agy.hook("PostInvocation")
    assert agy.messages() == ["first", "first answer", "second", "second running"]

    _deliver_captured_stop(monkeypatch, captured, stop_event)

    agy.switches(100.0, 200.0)
    agy.write("SYSTEM_MESSAGE", "private result", 210)
    agy.hook("PostInvocation")
    assert "private result" not in agy.messages()


def test_delayed_stop_while_off_does_not_free_newer_running_command(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed Stop recorded during an off period never clears a newer command."""
    from ge_cli import _workflow_cli as registry

    agy.write("USER_INPUT", "first", 90)
    agy.write("PLANNER_RESPONSE", "first answer", 91)
    stop_event = {
        "hookEventName": "Stop",
        "conversationId": SESSION,
        "rootConversationId": SESSION,
        "transcriptPath": str(agy.path),
        "cwd": str(agy.project),
        "fullyIdle": True,
    }
    captured = registry.ANTIGRAVITY.accept_hook(stop_event)
    assert captured is not None

    agy.write("USER_INPUT", "second", 92)
    agy.write("GENERIC", "second running", 93, status="RUNNING")
    agy.hook("PostInvocation")
    assert agy.messages() == ["first", "first answer", "second", "second running"]

    agy.switches(100.0)
    _deliver_captured_stop(monkeypatch, captured, stop_event)

    agy.switches(100.0, 200.0)
    agy.write("SYSTEM_MESSAGE", "private result", 210)
    agy.hook("PostInvocation")
    assert "private result" not in agy.messages()


@pytest.mark.parametrize("rewind_to", [0, 1])
def test_409_rewind_after_two_off_on_cycles_replays_same_steps_and_skips_late_stop(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch, rewind_to: int
) -> None:
    """A 409 rewind replays pass 1's exact steps and keeps skipped late Stops out."""
    from ge_cli import _workflow_cli as registry

    accepted: list[dict[str, Any]] = []
    rewind_once = True

    def accept(request: httpx.Request) -> httpx.Response:
        """Accept batches until batch 3 triggers one 409 behind base_step."""
        nonlocal rewind_once
        body = json.loads(request.content)
        if rewind_once and body["batch"] == 3:
            rewind_once = False
            del accepted[rewind_to:]
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "step_gap",
                        "message": "rewound",
                        "last_batch": rewind_to,
                        "last_step_id": rewind_to,
                    }
                },
            )
        accepted.append(body)
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "session",
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": sum(len(b["steps"]) for b in accepted),
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    stop_event = {
        "hookEventName": "Stop",
        "conversationId": SESSION,
        "rootConversationId": SESSION,
        "transcriptPath": str(agy.path),
        "cwd": str(agy.project),
        "fullyIdle": True,
    }

    agy.write("USER_INPUT", "prompt 1", 50)
    agy.hook("Stop", fullyIdle=True)
    assert [(s["step_id"], s["message"]) for b in accepted for s in b["steps"]] == [
        (1, "prompt 1")
    ]

    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private 1", 150, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result 1", 210)
    late_stop = registry.ANTIGRAVITY.accept_hook(stop_event)
    assert late_stop is not None
    # A prompt arrives while still held, before the delayed Stop is delivered.
    agy.write("USER_INPUT", "dropped while held", 215)
    agy.hook("PostInvocation")
    _deliver_captured_stop(monkeypatch, late_stop, stop_event)
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "prompt 2", 220)
    agy.hook("PostInvocation")
    assert [(s["step_id"], s["message"]) for b in accepted for s in b["steps"]] == [
        (1, "prompt 1"),
        (2, "prompt 2"),
    ]

    agy.switches(100.0, 200.0, 300.0, 400.0)
    agy.write("GENERIC", "private 2", 350, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result 2", 410)
    agy.hook("PostInvocation")
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "prompt 3", 420)
    agy.hook("PostInvocation")
    assert [(s["step_id"], s["message"]) for b in accepted for s in b["steps"]] == [
        (1, "prompt 1"),
        (2, "prompt 2"),
        (3, "prompt 3"),
    ]
    assert "dropped while held" not in json.dumps(accepted)
    assert "private" not in json.dumps(accepted)


def test_restart_from_zero_via_reset_position_and_deleted_state(
    agy: FixtureSession,
) -> None:
    """Explicit rewind replays with retained stops; missing state keeps work private."""
    from ge_cli import _workflow_cli as registry
    from ge_cli._workflow_batches import Destination
    from ge_cli._workflow_upload import _session
    from ge_cli_core.scrubber import Scrubber

    agy.write("USER_INPUT", "prompt 1", 50)
    agy.hook("Stop", fullyIdle=True)
    agy.switches(100.0, 200.0)
    agy.write("GENERIC", "private 1", 150, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private result 1", 210)
    agy.hook("PostInvocation")
    agy.hook("Stop", fullyIdle=True)
    agy.write("USER_INPUT", "prompt 2", 220)
    agy.hook("PostInvocation")
    assert agy.messages() == ["prompt 1", "prompt 2"]

    session = _session(
        registry.ANTIGRAVITY,
        agy.path.parents[3],
        agy.path,
        agy.project,
        WORKFLOW,
        {"run": SESSION},
        SESSION,
    )
    target = Destination(
        _push.client(),
        "https://example.test/api/workflows/" + WORKFLOW,
        "made-up-workflow-key",
        Scrubber(()),
        agy.project,
        {"run": SESSION},
        state.off_periods(agy.project),
        registry.ANTIGRAVITY,
    )
    session.reset_position(target, rewind=True)
    assert session.row["offset"] == 0
    assert session.row["carried"] is None
    assert "privacy" not in session.row["saved"]
    project_stateful = registry.ANTIGRAVITY.project_stateful
    assert project_stateful is not None
    piece = project_stateful(
        session,
        session.read(),
        {"periods": target.periods, "next_step_id": 1},
    )
    assert [(s["step_id"], s["message"]) for s in piece.steps] == [
        (1, "prompt 1"),
        (2, "prompt 2"),
    ]

    # Deleting saved state loses known idle stops: privacy wins after the switch.
    session.path.unlink()
    agy.batches.clear()
    agy.hook("PostInvocation")
    assert agy.messages() == ["prompt 1"]


def _run_hook_through_entry(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    payload: bytes,
) -> tuple[list[str], bytes]:
    """Run `_entry.main()` with *payload* on stdin and return child `(argv, stdin)`."""
    import io
    import sys

    from ge_cli import _entry

    class _PipeBuffer(io.BytesIO):
        """Capture written bytes even after the parent closes its pipe end."""

        def __init__(self) -> None:
            """Start an empty buffer that retains bytes on close."""
            super().__init__()
            self.captured = b""

        def close(self) -> None:
            """Save written bytes before closing."""
            self.captured = self.getvalue()
            super().close()

    class _FakeProc:
        """Hold a writable pipe stand-in for `Popen(..., stdin=PIPE)`."""

        def __init__(self, args: list[str]) -> None:
            """Record *args* and expose a pipe buffer."""
            self.args = args
            self.stdin = _PipeBuffer()

    class _Stdin:
        """Provide raw bytes through `.buffer`, matching a real pipe."""

        def __init__(self, data: bytes) -> None:
            """Expose *data* via `buffer`."""
            self.buffer = io.BytesIO(data)

    procs: list[_FakeProc] = []
    real_popen = _entry.subprocess.Popen

    def fake_popen(args: list[str], **kw: Any) -> Any:
        """Record the detached worker launch without running it yet."""
        if not (isinstance(args, list) and "ge_cli._workflow_upload" in args):
            return real_popen(args, **kw)
        assert kw.get("start_new_session") is True
        proc = _FakeProc(args)
        if kw.get("stdin") is None:
            proc.stdin.captured = payload
        procs.append(proc)
        return proc

    monkeypatch.setattr(_entry.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sys, "argv", ["se", *argv])
    monkeypatch.setattr(sys, "stdin", _Stdin(payload))
    _entry.main()
    assert len(procs) == 1
    return procs[0].args, procs[0].stdin.captured


def _run_detached_worker(
    monkeypatch: pytest.MonkeyPatch, child_argv: list[str], child_stdin: bytes
) -> None:
    """Execute `ge_cli._workflow_upload` in-process from captured child argv/stdin."""
    import io
    import runpy
    import sys

    monkeypatch.setattr(sys, "argv", child_argv[3:])
    monkeypatch.setattr(sys, "stdin", io.StringIO(child_stdin.decode("utf-8")))
    runpy.run_module("ge_cli._workflow_upload", run_name="__main__")


def _stop_payload(
    path: Path, *, cwd: Path | str | None = None, fully_idle: Any = True
) -> bytes:
    """Encode an Antigravity Stop hook payload for *path* and optional *cwd*."""
    payload: dict[str, Any] = {
        "hookEventName": "Stop",
        "conversationId": SESSION,
        "rootConversationId": SESSION,
        "transcriptPath": str(path),
        "fullyIdle": fully_idle,
    }
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return json.dumps(payload).encode("utf-8")


def test_delayed_off_stop_worker_after_bg_turn_and_reconnect_hides_private_text(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-detach capture stops a late off-period Stop from leaking a bg turn."""
    agy.switches(100.0)
    agy.write("USER_INPUT", "private turn 1", 110)
    agy.write("PLANNER_RESPONSE", "private ans 1", 111)
    boundary_at_stop = agy.path.stat().st_size

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )

    agy.write("USER_INPUT", "private bg prompt", 150)
    agy.write("GENERIC", "private bg running", 151, status="RUNNING")
    agy.switches(100.0, 200.0)

    _run_detached_worker(monkeypatch, child_argv, child_stdin)
    agy.write("SYSTEM_MESSAGE", "PRIVATE_BG_RESULT", 210)
    agy.write("PLANNER_RESPONSE", "PRIVATE_REPLY_QUOTING_BG", 211)
    agy.hook("PostInvocation")

    assert agy.messages() == []
    assert "PRIVATE" not in json.dumps(agy.batches)
    assert child_argv[child_argv.index("--pos") + 1] == str(boundary_at_stop)
    assert child_argv[child_argv.index("--generation") + 1] == "1"


def test_delayed_idle_stop_worker_while_held_keeps_queued_visible_turn(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-detach capture keeps a queued visible turn after a held switch."""
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "private q", 150)
    agy.write("GENERIC", "private running", 151, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private res", 210)
    agy.write("PLANNER_RESPONSE", "private reply", 211)
    agy.hook("PostInvocation")
    assert agy.messages() == []
    boundary_at_stop = agy.path.stat().st_size

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )

    agy.write("USER_INPUT", "VISIBLE_QUEUED_U", 220)
    agy.write("PLANNER_RESPONSE", "VISIBLE_QUEUED_A", 221)

    _run_detached_worker(monkeypatch, child_argv, child_stdin)
    agy.hook("PostInvocation")

    assert agy.messages() == ["VISIBLE_QUEUED_U", "VISIBLE_QUEUED_A"]
    assert "private" not in json.dumps(agy.batches)
    assert child_argv[child_argv.index("--pos") + 1] == str(boundary_at_stop)
    assert child_argv[child_argv.index("--generation") + 1] == "2"


def test_delayed_on_stop_worker_after_off_switch_keeps_pre_off_generation(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An on-period Stop keeps gen 0 even if off, bg work and reconnect beat it."""
    agy.write("USER_INPUT", "visible 1", 50)
    agy.write("PLANNER_RESPONSE", "visible ans 1", 51)
    boundary_at_stop = agy.path.stat().st_size

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )

    agy.switches(100.0)
    agy.write("USER_INPUT", "private bg prompt", 150)
    agy.write("GENERIC", "private bg running", 151, status="RUNNING")
    agy.switches(100.0, 200.0)

    _run_detached_worker(monkeypatch, child_argv, child_stdin)
    agy.write("SYSTEM_MESSAGE", "PRIVATE_AFTER_ON_STOP", 210)
    agy.write("PLANNER_RESPONSE", "PRIVATE_REPLY_AFTER_ON_STOP", 211)
    agy.hook("PostInvocation")

    assert agy.messages() == ["visible 1", "visible ans 1"]
    assert "PRIVATE" not in json.dumps(agy.batches)
    assert child_argv[child_argv.index("--pos") + 1] == str(boundary_at_stop)
    assert child_argv[child_argv.index("--generation") + 1] == "0"


def test_capture_generation_in_subdir_and_symlink_cwd_matches_worker_project(
    agy: FixtureSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hook capture with a nested or symlinked event cwd resolves the same project."""
    (agy.project / ".git").mkdir()
    subdir = agy.project / "packages" / "sub"
    subdir.mkdir(parents=True)
    link_cwd = tmp_path / "cwd-link"
    link_cwd.symlink_to(subdir)
    config_dir = tmp_path / ".gemini" / "config"
    config_dir.mkdir(parents=True)
    agy.switches(100.0, 200.0, 300.0)
    agy.write("USER_INPUT", "sub prompt", 310)
    expected_pos = agy.path.stat().st_size

    monkeypatch.chdir(config_dir)
    child_argv, _ = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=link_cwd),
    )
    assert child_argv[child_argv.index("--pos") + 1] == str(expected_pos)
    assert child_argv[child_argv.index("--generation") + 1] == "3"
    resolved = state.connection(link_cwd).project
    assert resolved == agy.project.resolve()
    assert len(state.off_periods(resolved).boundaries) == 3


@pytest.mark.parametrize("fully_idle", [False, 1, "true", None])
def test_non_idle_stop_does_not_capture_pos_or_generation(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch, fully_idle: Any
) -> None:
    """Only `fullyIdle is True` captures pos/generation or accepts a pos override."""
    from ge_cli import _workflow_cli as registry

    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "in flight", 210)
    child_argv, _ = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project, fully_idle=fully_idle),
    )
    assert "--pos" not in child_argv
    assert "--generation" not in child_argv
    accepted = registry.ANTIGRAVITY.accept_hook(
        json.loads(_stop_payload(agy.path, cwd=agy.project, fully_idle=fully_idle))
    )
    assert accepted is not None
    assert "idle_boundary" not in accepted.wake


def test_capture_pos_refuses_symlink_and_missing_transcript_for_antigravity(
    agy: FixtureSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing or symlinked transcripts capture neither pos nor generation."""
    agy.switches(100.0, 200.0)
    child_argv, _ = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )
    assert "--pos" not in child_argv
    assert "--generation" not in child_argv

    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"type":"USER_INPUT"}\n')
    agy.path.symlink_to(outside)
    child_argv, _ = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )
    assert "--pos" not in child_argv
    assert "--generation" not in child_argv


def test_antigravity_capture_pos_imports_no_heavy_packages(
    agy: FixtureSession,
) -> None:
    """Idle Stop pre-detach capture avoids httpx, pydantic, typer and registry."""
    import os
    import subprocess
    import sys

    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "hello", 210)
    expected_pos = agy.path.stat().st_size
    probe = "\n".join(
        [
            "import io, json, sys",
            "import ge_cli._entry as e",
            "seen, real = [], e.subprocess.Popen",
            "class P:",
            "    def __init__(self, a):",
            "        self.a = a",
            "        self.stdin = io.BytesIO()",
            "def fake(a, **kw):",
            "    if isinstance(a, list) and 'ge_cli._workflow_upload' in a:",
            "        seen.append(a)",
            "        return P(a)",
            "    return real(a, **kw)",
            "e.subprocess.Popen = fake",
            "sys.argv = ['se', 'workflow', 'hook', 'antigravity', '--capture-pos']",
            "e.main()",
            "heavy = sorted(m for m in ('httpx', 'pydantic', 'typer', "
            "'ge_cli._workflow_cli', 'ge_cli._push') if m in sys.modules)",
            "print(json.dumps({'argv': seen[0], 'heavy': heavy}))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        input=_stop_payload(agy.path, cwd=agy.project),
        cwd=agy.project,
        env=dict(os.environ),
        capture_output=True,
        check=True,
    )
    report = json.loads(result.stdout.decode("utf-8"))
    assert report["heavy"] == []
    assert report["argv"][report["argv"].index("--pos") + 1] == str(expected_pos)
    assert report["argv"][report["argv"].index("--generation") + 1] == "2"


def test_antigravity_hook_in_config_dir_uploads_from_event_cwd(
    agy: FixtureSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hooks run from ~/.gemini/config still upload from the event's project cwd."""
    config_dir = tmp_path / ".gemini" / "config"
    config_dir.mkdir(parents=True)
    monkeypatch.chdir(config_dir)
    agy.write("USER_INPUT", "from config dir", 90)
    agy.write("PLANNER_RESPONSE", "answer from config dir", 91)
    expected_pos = agy.path.stat().st_size

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )
    _run_detached_worker(monkeypatch, child_argv, child_stdin)

    assert agy.messages() == ["from config dir", "answer from config dir"]
    assert child_argv[child_argv.index("--pos") + 1] == str(expected_pos)
    assert child_argv[child_argv.index("--generation") + 1] == "0"


def test_antigravity_hook_in_config_dir_with_se_workflow_id_honors_project_off(
    agy: FixtureSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With SE_WORKFLOW_ID set in config dir, an off project sends nothing."""
    config_dir = tmp_path / ".gemini" / "config"
    config_dir.mkdir(parents=True)
    monkeypatch.chdir(config_dir)
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    agy.switches(100.0)
    agy.write("USER_INPUT", "private while off", 150)
    agy.write("PLANNER_RESPONSE", "private reply", 151)

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )
    _run_detached_worker(monkeypatch, child_argv, child_stdin)
    agy.hook("PostInvocation")

    assert agy.messages() == []
    assert not agy.batches
    assert child_argv[child_argv.index("--generation") + 1] == "1"


@pytest.mark.parametrize("bad_cwd", [None, "", "relative/path", 42])
def test_antigravity_hook_without_usable_cwd_sends_nothing(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch, bad_cwd: Any
) -> None:
    """Missing or non-absolute cwd never falls back to Path.cwd() and sends nothing."""
    agy.write("USER_INPUT", "should not send", 90)
    event: dict[str, Any] = {
        "hookEventName": "Stop",
        "conversationId": SESSION,
        "rootConversationId": SESSION,
        "transcriptPath": str(agy.path),
        "fullyIdle": True,
    }
    if bad_cwd is not None:
        event["cwd"] = bad_cwd
    payload = json.dumps(event).encode("utf-8")

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        payload,
    )
    _run_detached_worker(monkeypatch, child_argv, child_stdin)

    assert agy.messages() == []
    assert not agy.batches
    assert "--pos" not in child_argv
    assert "--generation" not in child_argv


def test_antigravity_hook_with_subfolder_event_cwd_resolves_project(
    agy: FixtureSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event cwd inside a subfolder of the connected project finds that project."""
    (agy.project / ".git").mkdir()
    subdir = agy.project / "packages" / "nested"
    subdir.mkdir(parents=True)
    config_dir = tmp_path / ".gemini" / "config"
    config_dir.mkdir(parents=True)
    monkeypatch.chdir(config_dir)
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "from subfolder", 210)

    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=subdir),
    )
    _run_detached_worker(monkeypatch, child_argv, child_stdin)

    assert agy.messages() == ["from subfolder"]
    assert child_argv[child_argv.index("--generation") + 1] == "2"


def test_other_clis_use_process_cwd_not_event_cwd(
    agy: FixtureSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code, Codex, Pi and Grok keep using Path.cwd(), ignoring event cwd."""
    from ge_cli import _entry, _workflow_cli

    wrong = str(tmp_path / "unconnected-other")
    for name in ("claude-code", "codex", "pi", "grok"):
        row = _workflow_cli.WORKFLOW_CLIS[name]
        assert row.cwd_key is None
        assert _entry.hook_cwd({"cwd": wrong}, row.cwd_key) == Path.cwd()
    assert _workflow_cli.ANTIGRAVITY.cwd_key == "cwd"
    assert _entry.hook_cwd({"cwd": wrong}, "cwd") == Path(wrong)

    for env_name in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "PI_CODING_AGENT_DIR",
        "PI_CODING_AGENT_SESSION_DIR",
        "GROK_HOME",
    ):
        monkeypatch.delenv(env_name, raising=False)

    # Verify each of the four CLIs uploads from Path.cwd() despite an invalid event cwd.
    claude_dir = tmp_path / ".claude" / "projects" / "p"
    claude_dir.mkdir(parents=True)
    claude_log = claude_dir / "c1.jsonl"
    claude_log.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "u1",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": "claude ok"},
            }
        )
        + "\n"
    )
    upload(
        {
            "hook_event_name": "Stop",
            "session_id": "c1",
            "transcript_path": str(claude_log),
            "cwd": wrong,
        },
        cli="claude-code",
    )

    codex_dir = tmp_path / ".codex" / "sessions" / "2026"
    codex_dir.mkdir(parents=True)
    codex_log = codex_dir / "rollout-2026-01-01T00-00-00-x1.jsonl"
    codex_log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-01-01T00:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "x1", "session_id": "x1"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-01-01T00:00:01Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "output_text", "text": "codex ok"}],
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    upload(
        {
            "hook_event_name": "Stop",
            "session_id": "x1",
            "transcript_path": str(codex_log),
            "cwd": wrong,
        },
        cli="codex",
    )

    pi_dir = tmp_path / ".pi" / "agent" / "sessions" / "--proj--"
    pi_dir.mkdir(parents=True)
    pi_log = pi_dir / "2026_p1.jsonl"
    pi_log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session",
                        "version": 3,
                        "id": "p1",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "cwd": wrong,
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "id": "m1",
                        "parentId": None,
                        "timestamp": "2026-01-01T00:00:01Z",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "pi ok"}],
                            "timestamp": 1767225601000,
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    upload(
        {
            "event": "turn_end",
            "session_id": "p1",
            "session_file": str(pi_log),
            "cwd": wrong,
        },
        cli="pi",
    )

    grok_dir = (
        tmp_path
        / ".grok"
        / "agent-host"
        / "projects"
        / "p"
        / "agent-transcripts"
        / "g1"
    )
    grok_dir.mkdir(parents=True)
    grok_log = grok_dir / "g1.jsonl"
    grok_log.write_text(
        json.dumps(
            {
                "role": "user",
                "message": {"content": [{"type": "text", "text": "grok ok"}]},
            }
        )
        + "\n"
    )
    upload(
        {
            "hookEventName": "user_prompt_submit",
            "sessionId": "g1",
            "transcriptPath": str(grok_log),
            "cwd": wrong,
        },
        cli="grok",
    )
    upload(
        {
            "hookEventName": "stop",
            "sessionId": "g1",
            "transcriptPath": str(grok_log),
            "reason": "end_turn",
            "cwd": wrong,
        },
        cli="grok",
    )

    assert agy.messages() == ["claude ok", "codex ok", "pi ok", "grok ok"]


def test_antigravity_idle_stop_arriving_during_post_invocation_wait_keeps_queued_turn(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle Stop wake written during PostInvocation's wait unblocks a queued turn."""
    agy.switches(100.0, 200.0)
    agy.write("USER_INPUT", "private q", 150)
    agy.write("GENERIC", "private running", 151, status="RUNNING")
    agy.write("SYSTEM_MESSAGE", "private res", 210)
    agy.write("PLANNER_RESPONSE", "private reply", 211)
    boundary_at_stop = agy.path.stat().st_size

    child_argv, _ = _run_hook_through_entry(
        monkeypatch,
        ["workflow", "hook", "antigravity", "--capture-pos"],
        _stop_payload(agy.path, cwd=agy.project),
    )
    pos = int(child_argv[child_argv.index("--pos") + 1])
    generation = int(child_argv[child_argv.index("--generation") + 1])
    assert (pos, generation) == (boundary_at_stop, 2)

    identity = state.digest(WORKFLOW, "default", SESSION, "antigravity", SESSION)
    wake_dir = state.home() / "sessions" / identity
    injected = False

    def stop_and_queued_turn_arrive(_: float) -> None:
        """Simulate Stop wake and queued Turn 3 landing during PostInvocation's wait."""
        nonlocal injected
        if injected:
            return
        injected = True
        state.write_state(
            wake_dir / "9999999999999999999-stop.wake",
            {
                "kind": "AntigravityActivity",
                "resume": False,
                "agent": SESSION,
                "files": {
                    SESSION: (
                        f"brain/{SESSION}/.system_generated/logs/transcript_full.jsonl"
                    )
                },
                "idle": True,
                "idle_boundary": pos,
                "generation": generation,
                "local": False,
            },
        )
        agy.write("USER_INPUT", "VISIBLE_QUEUED_DURING_SLEEP_U", 220)
        agy.write("PLANNER_RESPONSE", "VISIBLE_QUEUED_DURING_SLEEP_A", 221)

    monkeypatch.setattr(time, "sleep", stop_and_queued_turn_arrive)
    agy.hook("PostInvocation")

    assert agy.messages() == [
        "VISIBLE_QUEUED_DURING_SLEEP_U",
        "VISIBLE_QUEUED_DURING_SLEEP_A",
    ]
    assert "private" not in json.dumps(agy.batches)


def test_live_hooks_hold_call_on_post_tool_use_and_attach_on_post_invocation(
    agy: FixtureSession,
) -> None:
    """PostToolUse holds a running call; PostInvocation sends it with its results."""
    from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY

    agy.write("USER_INPUT", "prompt", 90, step_index=0)
    agy.write(
        "PLANNER_RESPONSE",
        "",
        91,
        step_index=1,
        tool_calls=[
            {"name": "run_command", "args": {"CommandLine": "sleep 2 && echo SLOW"}},
            {"name": "run_command", "args": {"CommandLine": "exit 2"}},
        ],
    )
    agy.hook("PostToolUse")
    assert [step["source"] for b in agy.batches for step in b["steps"]] == ["user"]

    agy.write("GENERIC", "SLOW\n", 91, step_index=2, exit_code=0)
    agy.write("GENERIC", "BAD\n", 91, step_index=3, exit_code=2)
    agy.hook("PostInvocation")
    steps = [step for b in agy.batches for step in b["steps"]]
    assert [step["source"] for step in steps] == ["user", "agent"]
    results = steps[1]["observation"]["results"]
    assert [r["source_call_id"] for r in results] == ["1-0", "1-1"]
    assert results[0]["content"] == "SLOW\n"
    assert results[1]["content"].endswith("\n\n[error] tool reported failure")
    assert results[1]["extra"]["tool_result_is_error"] is True

    agy.write(
        "PLANNER_RESPONSE",
        "",
        95,
        step_index=4,
        tool_calls=[{"name": "run_command", "args": {"CommandLine": "sleep 30"}}],
    )
    agy.hook("Stop", fullyIdle=True)
    all_steps = [step for b in agy.batches for step in b["steps"]]
    assert [step["source"] for step in all_steps] == ["user", "agent", "agent"]
    assert all_steps[2]["observation"]["results"][0]["extra"] == {
        MISSING_RESULT_KEY: True
    }


def test_idle_stop_retries_transient_503_without_ending(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient 503 on an idle Stop retries the last turn without ending the run."""
    routes: list[str] = []
    sleeps: list[float] = []
    attempts = 0

    def accept(request: httpx.Request) -> httpx.Response:
        """Refuse the first batch with 503, then accept the retry."""
        nonlocal attempts
        route = request.url.path.split("/")[-1]
        routes.append(route)
        body = json.loads(request.content)
        if route == "end":
            return httpx.Response(200, json={"run_id": "run", "ended_at": "now"})
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="busy")
        agy.batches.append(body)
        count = sum(
            len(batch["steps"])
            for batch in agy.batches
            if batch["session"] == body["session"]
        )
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "session",
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": count,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    agy.write("USER_INPUT", "hello", 10)
    agy.hook("Stop", fullyIdle=True)
    assert routes == ["batches", "batches"]
    assert sleeps == [1, 1]
    assert agy.messages() == ["hello"]


def test_non_idle_stop_does_not_retry_503(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-idle Antigravity Stop makes one attempt and no retry sleep."""
    routes: list[str] = []
    sleeps: list[float] = []

    def accept(request: httpx.Request) -> httpx.Response:
        """Refuse the batch with 503."""
        route = request.url.path.split("/")[-1]
        routes.append(route)
        if route == "end":
            return httpx.Response(404)
        return httpx.Response(503, text="busy")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    agy.write("USER_INPUT", "hello", 10)
    agy.hook("Stop", fullyIdle=False)
    assert routes == ["batches"]
    assert sleeps == [1]


@pytest.mark.parametrize("flushed", [False, True])
def test_idle_retry_sends_only_a_subagents_unsent_batch(
    agy: FixtureSession, monkeypatch: pytest.MonkeyPatch, flushed: bool
) -> None:
    """An idle retry resends a subagent's failed batch, unless a later hook did."""
    child = (
        agy.path.parents[3]
        / "made-up-child/.system_generated/logs/transcript_full.jsonl"
    )
    child.parent.mkdir(parents=True)
    child.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "content": "child",
                "created_at": "1970-01-01T00:00:11Z",
                "source": "fixture",
                "status": "DONE",
                "step_index": 1,
            }
        )
        + "\n"
    )
    child_hook = {"conversationId": "made-up-child", "transcriptPath": str(child)}
    requests: list[tuple[str, int]] = []
    sleeps: list[float] = []

    def accept(request: httpx.Request) -> httpx.Response:
        """Refuse the subagent's first batch and store every other one."""
        body = json.loads(request.content)
        refused = body["session"] == "made-up-child" and not any(
            status == 503 for _, status in requests
        )
        requests.append((body["session"], 503 if refused else 200))
        if refused:
            return httpx.Response(503, text="busy")
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "session",
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": body["steps"][-1]["step_id"],
            },
        )

    def sleep(seconds: float) -> None:
        """Let another hook flush the group during the backoff when asked."""
        sleeps.append(seconds)
        if flushed and len(sleeps) == 2:
            agy.hook("PostInvocation")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    monkeypatch.setattr(time, "sleep", sleep)
    agy.write("USER_INPUT", "lead", 10)
    agy.hook("PostInvocation")
    sleeps.clear()
    agy.hook("Stop", fullyIdle=True, **child_hook)
    assert requests == [(SESSION, 200), ("made-up-child", 503), ("made-up-child", 200)]
    assert sleeps == ([1, 1, 1] if flushed else [1, 1])
