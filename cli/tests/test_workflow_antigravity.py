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
    assert hooks["Stop"][0]["command"] == command
    assert hooks["PostToolUse"][0]["hooks"][0]["command"] == command


def test_connect_updates_previous_installation_hook_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconnect updates existing commands while preserving the user's hooks."""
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
    hooks = json.loads(content)["standardenvs-workflow"]["Stop"]
    assert hooks == [
        {"command": "user-hook"},
        {"command": _workflow_cli.hook_command("antigravity")},
    ]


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
    piece = registry.ANTIGRAVITY.project_stateful(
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
