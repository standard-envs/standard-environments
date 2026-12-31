"""Run cutting via se workflow done, session selection, subagents, and recovery."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli.main import app
from ge_cli_core.claude_code_projection import SessionPiece, TracingPeriods
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
KEY = "mapped-workflow-fixture-key"
URL = "https://example.test/api"


def _now_iso() -> str:
    """Return the current UTC instant in ISO-8601 format, matching production logs."""
    return datetime.now(UTC).isoformat()


def _line(kind: str, content: Any, **extra: Any) -> str:
    """Encode a Claude Code JSONL record with a real UTC timestamp."""
    message = {"role": kind, "content": content}
    for key in ("id", "model", "stop_reason", "usage"):
        if key in extra:
            message[key] = extra.pop(key)
    timestamp = extra.pop("timestamp", _now_iso())
    return (
        json.dumps(
            {
                "type": kind,
                "timestamp": timestamp,
                "message": message,
                "version": "2.1.354",
                **extra,
            }
        )
        + "\n"
    )


def _assistant(
    msg_id: str,
    content: list[dict[str, Any]],
    *,
    input_tokens: int = 5,
    output_tokens: int = 3,
    stop_reason: str = "end_turn",
) -> str:
    """Build a Claude assistant JSONL record with countable usage."""
    return _line(
        "assistant",
        content,
        id=msg_id,
        model="claude-opus-5-6",
        stop_reason=stop_reason,
        usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
    )


def _event(path: Path, name: str, **extra: Any) -> dict[str, Any]:
    """Build a Claude Code hook payload."""
    return dict(
        session_id=path.stem,
        transcript_path=str(path),
        cwd=str(Path.cwd()),
        hook_event_name=name,
        **extra,
    )


def _codex_user(text: str, ts: str | None = None) -> str:
    """Build a Codex user message JSONL record."""
    return (
        json.dumps(
            {
                "timestamp": ts or _now_iso(),
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        + "\n"
    )


def _codex_assistant(
    text: str,
    *,
    input_tokens: int = 6,
    output_tokens: int = 4,
    total_tokens: int = 10,
    ts: str | None = None,
) -> str:
    """Build a Codex assistant reply plus its closing token_count record."""
    stamp = ts or _now_iso()
    reply = {
        "timestamp": stamp,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    }
    usage = {
        "timestamp": stamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {"total_tokens": total_tokens},
                "last_token_usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                },
            },
        },
    }
    return json.dumps(reply) + "\n" + json.dumps(usage) + "\n"


def _codex_event(
    path: Path, session_id: str, kind: str, **extra: Any
) -> dict[str, Any]:
    """Build a Codex hook payload."""
    return dict(
        session_id=session_id,
        transcript_path=str(path),
        cwd=str(Path.cwd()),
        hook_event_name=kind,
        **extra,
    )


def _codex_started() -> str:
    """Build the record Codex writes when a turn begins."""
    payload = {"type": "task_started"}
    record = {"timestamp": _now_iso(), "type": "event_msg", "payload": payload}
    return json.dumps(record) + "\n"


class _FakePlatform:
    """Minimal in-memory platform matching contract sections 4 and 5."""

    def __init__(self) -> None:
        """Initialize empty batch, end, run, and session trackers."""
        self.batches: list[dict[str, Any]] = []
        self.ends: list[dict[str, Any]] = []
        self.runs: dict[tuple[str, str], dict[str, Any]] = {}
        self.sessions: dict[tuple[str, str, str, str], tuple[int, int]] = {}
        self.next_batch_status: list[int | Exception] = []
        self.next_end_status: list[int] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Serve POST /batches and POST /end."""
        body = json.loads(request.content)
        lane = body.get("lane", "default")
        run = body["run"]
        if request.url.path.endswith("/end"):
            self.ends.append(body)
            if self.next_end_status:
                code = self.next_end_status.pop(0)
                if code != 200:
                    return httpx.Response(code, json={"detail": "refused"})
            key = (lane, run)
            if key not in self.runs:
                return httpx.Response(404, json={"detail": "not found"})
            if "session" not in body:
                self.runs[key]["ended"] = True
            return httpx.Response(
                200,
                json={
                    "run_id": self.runs[key]["id"],
                    "ended_at": "2026-12-22T14:00:00Z",
                },
            )

        self.batches.append(body)
        if self.next_batch_status:
            outcome = self.next_batch_status.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if outcome != 200:
                return httpx.Response(outcome, json={"detail": "refused"})

        skey = (lane, run, body["cli"], body["session"])
        last_batch, last_step = self.sessions.get(skey, (0, 0))
        if body["batch"] <= last_batch:
            return httpx.Response(
                200,
                json={
                    "run_id": self.runs[(lane, run)]["id"],
                    "session_id": str(uuid4()),
                    "stored": False,
                    "last_batch": last_batch,
                    "last_step_id": last_step,
                },
            )
        if body["batch"] != last_batch + 1:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "batch_gap",
                        "message": "gap",
                        "last_batch": last_batch,
                        "last_step_id": last_step,
                    }
                },
            )
        steps = body["steps"]
        if steps and steps[0]["step_id"] != last_step + 1:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "step_gap",
                        "message": "gap",
                        "last_batch": last_batch,
                        "last_step_id": last_step,
                    }
                },
            )
        rkey = (lane, run)
        if rkey not in self.runs:
            self.runs[rkey] = {"id": str(uuid4()), "ended": False}
        if body.get("reopen"):
            self.runs[rkey]["ended"] = False
        new_step = steps[-1]["step_id"] if steps else last_step
        self.sessions[skey] = (body["batch"], new_step)
        return httpx.Response(
            200,
            json={
                "run_id": self.runs[rkey]["id"],
                "session_id": str(uuid4()),
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": new_step,
            },
        )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _FakePlatform]:
    """Connect an isolated project wired to an in-memory platform."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    for name in (
        *PROVIDER_CREDENTIAL_ENV_NAMES,
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "GROK_HOME",
        "PI_CODING_AGENT_DIR",
        "PI_CODING_AGENT_SESSION_DIR",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url=URL, key="login-key-never-sent"))
    key = state.key_path(WORKFLOW)
    key.parent.mkdir(parents=True)
    key.write_text(KEY)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    platform = _FakePlatform()
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(transport=httpx.MockTransport(platform.handle)),
    )
    return tmp_path, platform


def _claude_log(root: Path, session_id: str | None = None) -> Path:
    """Create a Claude Code lead transcript path inside the isolated HOME."""
    sid = session_id or str(uuid4())
    path = root / ".claude" / "projects" / "-project" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _codex_log(root: Path, session_id: str | None = None) -> tuple[Path, str]:
    """Create a Codex lead transcript path inside the isolated HOME."""
    sid = session_id or str(uuid4())
    path = (
        root
        / ".codex"
        / "sessions"
        / "2026"
        / "12"
        / "22"
        / f"rollout-2026-12-22T01-00-00-{sid}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path, sid


def test_done_cuts_run_and_next_prompt_starts_fresh_run(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two jobs in one Claude session separated by done produce two distinct runs."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    # Job 1 starts and calls `se workflow done`.
    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [
                {
                    "type": "tool_use",
                    "id": "c1",
                    "name": "Bash",
                    "input": {"cmd": "done"},
                }
            ],
            input_tokens=10,
            output_tokens=5,
            stop_reason="tool_use",
        )
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))

    # Agent calls `se workflow done` inside the tool call.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert platform.runs[("default", path.stem)]["ended"] is True

    # Rest of Job 1's turn lands after done (tool result + closing message).
    with path.open("a") as handle:
        handle.write(
            _line(
                "user",
                [{"type": "tool_result", "tool_use_id": "c1", "content": "Ended"}],
            )
            + _assistant(
                "m2",
                [{"type": "text", "text": "Job one finished."}],
                input_tokens=4,
                output_tokens=2,
            )
        )
    upload(_event(path, "PostToolUse"))
    upload(_event(path, "Stop"))

    # Run 1 received the closing turn as late batches and stayed ended.
    run1_batches = [b for b in platform.batches if b["run"] == path.stem]
    assert run1_batches
    assert all(not b["reopen"] for b in run1_batches)
    assert platform.runs[("default", path.stem)]["ended"] is True
    run1_messages = [s["message"] for b in run1_batches for s in b["steps"]]
    assert "job one" in run1_messages
    assert "Job one finished." in run1_messages

    # Job 2 starts on the next UserPromptSubmit.
    with path.open("a") as handle:
        handle.write(
            _line("user", "job two")
            + _assistant(
                "m3",
                [{"type": "text", "text": "Job two answer."}],
                input_tokens=7,
                output_tokens=3,
            )
        )
    upload(_event(path, "UserPromptSubmit", prompt="job two"))
    upload(_event(path, "Stop"))

    run2_names = {b["run"] for b in platform.batches if b["run"] != path.stem}
    assert len(run2_names) == 1
    run2 = next(iter(run2_names))
    run2_batches = [b for b in platform.batches if b["run"] == run2]
    assert run2_batches[0]["batch"] == 1
    run2_steps = [s for b in run2_batches for s in b["steps"]]
    assert [s["step_id"] for s in run2_steps] == [1, 2]
    assert run2_steps[0]["message"] == "job two"
    assert run2_steps[1]["message"] == "Job two answer."
    # Tokens start from 0 for Run 2 (only Job 2's 7+3 = 10, nothing from Run 1).
    assert run2_batches[-1]["total_tokens"] == 10

    # Second `done` ends Run 2, not Run 1.
    result2 = runner.invoke(app, ["workflow", "done"])
    assert result2.exit_code == 0, result2.output
    assert platform.ends[-1]["run"] == run2
    assert platform.runs[("default", run2)]["ended"] is True


@pytest.mark.parametrize("interrupted", [False, True])
def test_codex_done_cuts_run_and_next_prompt_starts_fresh_run(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    """Codex keeps its model and running count across done but starts new run totals."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root)
    runner = CliRunner()

    meta = {"type": "session_meta", "payload": {"id": sid, "cli_version": "0.179.0"}}
    path.write_text(
        json.dumps(dict(meta, timestamp=_now_iso()))
        + "\n"
        + _codex_user("first codex job")
        + _codex_assistant("done call")
    )
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    assert platform.batches[-1]["total_tokens"] == 10

    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert platform.ends[-1]["run"] == sid

    with path.open("a") as handle:
        context = dict(type="turn_context", payload={"model": "made-up-model"})
        handle.write(json.dumps(dict(context, timestamp=_now_iso())) + "\n")
        handle.write(_codex_user("second codex job"))
        if interrupted:
            # Codex repeats the previous reply's counts when interrupted.
            handle.write(_codex_assistant("partial"))
            handle.write(_codex_user("<turn_aborted>Interrupted</turn_aborted>"))
        else:
            handle.write(
                _codex_assistant(
                    "second reply", input_tokens=11, output_tokens=4, total_tokens=25
                )
            )
    upload(
        _codex_event(path, sid, "UserPromptSubmit", prompt="second codex job"),
        cli="codex",
    )
    upload(_codex_event(path, sid, "Stop"), cli="codex")

    run2_batches = [b for b in platform.batches if b["run"] != sid]
    assert run2_batches
    assert run2_batches[0]["batch"] == 1
    # The turn's record stayed with the ended run; the new run still names its model.
    assert run2_batches[0].get("model_name") == "made-up-model"
    steps = [s for b in run2_batches for s in b["steps"]]
    assert steps[0]["message"] == "second codex job"
    assert (steps[1].get("model_name"), run2_batches[-1].get("total_tokens")) == (
        "made-up-model",
        0 if interrupted else 15,
    )
    if interrupted:
        assert steps[1]["message"] == "partial"
        assert steps[1]["metrics"]["prompt_tokens"] == 0
        assert steps[1]["metrics"]["completion_tokens"] == 0
    else:
        assert [s["step_id"] for s in steps] == [1, 2]


def test_done_and_next_prompt_in_one_burst(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing turn and next prompt arriving in one coalesced burst split cleanly."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [
                {
                    "type": "tool_use",
                    "id": "c1",
                    "name": "Bash",
                    "input": {"cmd": "done"},
                }
            ],
            stop_reason="tool_use",
        )
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Append closing turn AND Job 2 before any hook runs (single burst).
    with path.open("a") as handle:
        handle.write(
            _line(
                "user",
                [{"type": "tool_result", "tool_use_id": "c1", "content": "Ended"}],
            )
            + _assistant("m2", [{"type": "text", "text": "Closing note."}])
            + _line("user", "burst job two")
            + _assistant("m3", [{"type": "text", "text": "Burst answer."}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="burst job two"))
    upload(_event(path, "Stop"))

    run1_msgs = [
        s["message"]
        for b in platform.batches
        if b["run"] == path.stem
        for s in b["steps"]
    ]
    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    run2_msgs = [s["message"] for b in run2_batches for s in b["steps"]]
    assert "Closing note." in run1_msgs
    assert "burst job two" not in run1_msgs
    assert run2_batches[0]["batch"] == 1
    assert [s["step_id"] for b in run2_batches for s in b["steps"]] == [1, 2]
    assert run2_msgs == ["burst job two", "Burst answer."]


def test_non_prompt_user_records_between_done_and_next_prompt_do_not_cut(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Meta, compaction, command output, task notice, and tool_result do not cut."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [
                {
                    "type": "tool_use",
                    "id": "c1",
                    "name": "Bash",
                    "input": {"cmd": "done"},
                }
            ],
            stop_reason="tool_use",
        )
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Tool result, meta record, compaction summary, command output, task notification.
    with path.open("a") as handle:
        handle.write(
            _line(
                "user",
                [{"type": "tool_result", "tool_use_id": "c1", "content": "Ended"}],
            )
            + _line("user", "meta note", isMeta=True)
            + _line("user", "compaction summary", isCompactSummary=True)
            + _line("user", "<local-command-stdout>ok</local-command-stdout>")
            + _line("user", "<bash-stdout>Ended run</bash-stdout>")
            + _line("user", "[Request interrupted by user]")
            + _line("user", "[Request interrupted by user for tool use]")
            + _line("user", "<task-notification>subagent done</task-notification>")
            + _assistant("m2", [{"type": "text", "text": "All done."}])
        )
    upload(_event(path, "PostToolUse"))
    upload(_event(path, "Stop"))

    # Still only Run 1; none of those records started a second run.
    assert {b["run"] for b in platform.batches} == {path.stem}

    # Now a real prompt arrives with UserPromptSubmit -> cuts cleanly here.
    with path.open("a") as handle:
        handle.write(
            _line("user", "real job two")
            + _assistant("m3", [{"type": "text", "text": "Fresh answer."}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="real job two"))
    upload(_event(path, "Stop"))

    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    assert run2_batches
    run2_steps = [s for b in run2_batches for s in b["steps"]]
    assert [s["step_id"] for s in run2_steps] == [1, 2]
    assert run2_steps[0]["message"] == "real job two"
    assert run2_steps[1]["message"] == "Fresh answer."


def test_prompt_typed_during_closing_turn_neither_loses_nor_doubles_steps(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prompt typed while Run 1's closing turn still writes keeps both turns intact."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [
                {
                    "type": "tool_use",
                    "id": "c1",
                    "name": "Bash",
                    "input": {"cmd": "done"},
                }
            ],
            stop_reason="tool_use",
        )
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Tool result lands, user types Prompt 2 BEFORE the closing assistant message lands.
    with path.open("a") as handle:
        handle.write(
            _line(
                "user",
                [{"type": "tool_result", "tool_use_id": "c1", "content": "Ended"}],
            )
        )
    upload(_event(path, "UserPromptSubmit", prompt="early job two"))

    # Closing assistant reply lands next, followed by Stop.
    with path.open("a") as handle:
        handle.write(
            _assistant("m2", [{"type": "text", "text": "Closing turn reply."}])
        )
    upload(_event(path, "Stop"))

    # Closing turn must land in Run 1, never in Run 2.
    assert {b["run"] for b in platform.batches} == {path.stem}
    run1_msgs = [s["message"] for b in platform.batches for s in b["steps"]]
    assert "Closing turn reply." in run1_msgs

    # Now Prompt 2 and its reply are written to the transcript -> cut happens here.
    with path.open("a") as handle:
        handle.write(
            _line("user", "early job two")
            + _assistant("m3", [{"type": "text", "text": "Second job reply."}])
        )
    upload(_event(path, "Stop"))

    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    assert run2_batches
    run2_msgs = [s["message"] for b in run2_batches for s in b["steps"]]
    assert run2_msgs == ["early job two", "Second job reply."]
    # No step lost or doubled across both runs.
    all_msgs = [s["message"] for b in platform.batches for s in b["steps"]]
    assert all_msgs.count("Closing turn reply.") == 1
    assert all_msgs.count("early job two") == 1
    assert all_msgs.count("Second job reply.") == 1


def test_two_terminals_done_selection_and_ambiguous_listing(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session env ends its run; plain terminal ends 1 open or refuses >1 and lists."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    p1 = _claude_log(root, "session-one")
    p2 = _claude_log(root, "session-two")
    runner = CliRunner()

    p1.write_text(
        _line("user", "t1") + _assistant("m1", [{"type": "text", "text": "r1"}])
    )
    p2.write_text(
        _line("user", "t2") + _assistant("m2", [{"type": "text", "text": "r2"}])
    )
    upload(_event(p1, "Stop"))
    upload(_event(p2, "Stop"))

    # Plain terminal with 2 open runs refuses, ends none, and lists both.
    res_ambig = runner.invoke(app, ["workflow", "done"])
    assert res_ambig.exit_code == 1
    assert "session-one" in res_ambig.output
    assert "session-two" in res_ambig.output
    assert platform.ends == []

    # Terminal 1 with CLAUDE_CODE_SESSION_ID ends only session-one.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    res1 = runner.invoke(app, ["workflow", "done"])
    assert res1.exit_code == 0, res1.output
    assert [e["run"] for e in platform.ends] == ["session-one"]

    # Now only session-two is open: a plain terminal ends it cleanly.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    res2 = runner.invoke(app, ["workflow", "done"])
    assert res2.exit_code == 0, res2.output
    assert [e["run"] for e in platform.ends] == ["session-one", "session-two"]


def test_subagent_across_cut_stays_with_run1_and_new_subagent_joins_run2(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subagent still working at the cut stays in Run 1; a new one joins Run 2."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    sub_dir = path.with_suffix("") / "subagents"
    sub_dir.mkdir(parents=True)
    runner = CliRunner()

    # Run 1 spawns subagent a1 and calls done while a1 is still working.
    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [
                {"type": "tool_use", "id": "spawn-1", "name": "Agent", "input": {}},
                {"type": "tool_use", "id": "c-done", "name": "Bash", "input": {}},
            ],
            stop_reason="tool_use",
        )
    )
    a1 = sub_dir / "agent-a1.jsonl"
    (sub_dir / "agent-a1.meta.json").write_text(json.dumps({"toolUseId": "spawn-1"}))
    a1.write_text(
        _line("user", "sub1 start")
        + _assistant("sa1", [{"type": "text", "text": "sub1 part1"}])
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Job 2 starts and spawns a2 while a1 appends its final turn and stops.
    with path.open("a") as handle:
        handle.write(
            _line(
                "user",
                [
                    {"type": "tool_result", "tool_use_id": "spawn-1", "content": "ok"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "c-done",
                        "content": "Ended",
                    },
                ],
            )
            + _assistant("m2", [{"type": "text", "text": "done 1"}])
            + _line("user", "job two")
            + _assistant(
                "m3",
                [{"type": "tool_use", "id": "spawn-2", "name": "Agent", "input": {}}],
                stop_reason="tool_use",
            )
        )
    with a1.open("a") as handle:
        handle.write(_assistant("sa2", [{"type": "text", "text": "sub1 final"}]))
    a2 = sub_dir / "agent-a2.jsonl"
    (sub_dir / "agent-a2.meta.json").write_text(json.dumps({"toolUseId": "spawn-2"}))
    a2.write_text(
        _line("user", "sub2 start")
        + _assistant("sb1", [{"type": "text", "text": "sub2 reply"}])
    )

    upload(_event(path, "UserPromptSubmit", prompt="job two"))
    upload(_event(path, "SubagentStop", agent_id="a1"))
    upload(_event(path, "SubagentStop", agent_id="a2"))
    upload(_event(path, "Stop"))

    a1_batches = [b for b in platform.batches if b["session"] == "a1"]
    a2_batches = [b for b in platform.batches if b["session"] == "a2"]
    assert a1_batches and all(b["run"] == path.stem for b in a1_batches)
    assert "sub1 final" in [s["message"] for b in a1_batches for s in b["steps"]]
    assert a2_batches and all(b["run"] != path.stem for b in a2_batches)
    assert a2_batches[0]["batch"] == 1
    assert [s["step_id"] for b in a2_batches for s in b["steps"]] == [1, 2]
    assert any(
        e.get("session") == "a1" and e["run"] == path.stem for e in platform.ends
    )


def test_resume_after_plain_close_reopens_but_after_done_stays_closed(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain SessionEnd reopens on resume; done stays closed and next prompt cuts."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "part one") + _assistant("m1", [{"type": "text", "text": "r1"}])
    )
    upload(_event(path, "SessionEnd"))
    assert platform.runs[("default", path.stem)]["ended"] is True

    # Resume after plain close reopens Run 1.
    with path.open("a") as handle:
        handle.write(
            _line("user", "part two")
            + _assistant("m2", [{"type": "text", "text": "r2"}])
        )
    upload(_event(path, "SessionStart", source="resume"))
    upload(_event(path, "Stop"))
    assert platform.runs[("default", path.stem)]["ended"] is False

    # Now cut with done, then close and resume.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    upload(_event(path, "SessionEnd"))
    upload(_event(path, "SessionStart", source="resume"))
    assert platform.runs[("default", path.stem)]["ended"] is True
    assert all(
        not b["reopen"]
        for b in platform.batches[platform.batches.index(platform.batches[-1]) :]
    )

    # Next prompt after resumed done session starts Run 2.
    with path.open("a") as handle:
        handle.write(
            _line("user", "after resume")
            + _assistant("m3", [{"type": "text", "text": "r3"}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="after resume"))
    upload(_event(path, "Stop"))
    assert platform.runs[("default", path.stem)]["ended"] is True
    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    assert run2_batches and run2_batches[0]["batch"] == 1
    assert [s["message"] for b in run2_batches for s in b["steps"]] == [
        "after resume",
        "r3",
    ]

    # Ending an already closed second run must still cut on resume.
    upload(_event(path, "SessionEnd"))
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    upload(_event(path, "SessionStart", source="resume"))
    with path.open("a") as handle:
        handle.write(
            _line("user", "third job")
            + _assistant("m4", [{"type": "text", "text": "r4"}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="third job"))
    upload(_event(path, "Stop"))
    assert platform.batches[-1]["run"] == f"{path.stem}-3"


@pytest.mark.parametrize("stored", [False, True], ids=["before-store", "after-store"])
@pytest.mark.parametrize(
    "before_done", [False, True], ids=["after-done", "before-done"]
)
def test_pending_closing_batch_stops_before_next_prompt(
    env: tuple[Path, _FakePlatform],
    monkeypatch: pytest.MonkeyPatch,
    stored: bool,
    before_done: bool,
) -> None:
    """A lost closing reply must retry within Run 1 even if the prompt wake is late."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    monkeypatch.setattr(time, "time", lambda: 1_766_410_000.0)
    path.write_text(_line("user", "first"))
    upload(_event(path, "Stop"))
    closing = _assistant("m1", [{"type": "text", "text": "closing"}])
    with path.open("a") as handle:
        handle.write(closing)

    original = platform.handle
    attempted = []

    def disconnect(request: httpx.Request) -> httpx.Response:
        """Lose the reply at either side of the receiver's commit."""
        attempted.append(json.loads(request.content))
        if stored:
            original(request)
        raise httpx.ReadError("lost reply")

    if before_done:
        with monkeypatch.context() as patch:
            patch.setattr(platform, "handle", disconnect)
            upload(_event(path, "Stop"))
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as handle:
        handle.write(_line("user", "second", timestamp=_iso_at(time.time())))
    if not before_done:
        with monkeypatch.context() as patch:
            patch.setattr(platform, "handle", disconnect)
            upload(_event(path, "Stop"))

    _, row = state.sessions(root, WORKFLOW)[0]
    assert row["pending"]["length"] == len(closing.encode())
    assert [s["message"] for s in attempted[0]["steps"]] == ["closing"]
    upload(_event(path, "UserPromptSubmit", prompt="second"))
    upload(_event(path, "Stop"))
    retried = [b for b in platform.batches if b["run"] == path.stem and b["batch"] == 2]
    assert retried == [attempted[0]] * (2 if stored else 1)
    assert platform.runs[("default", path.stem)]["ended"]
    assert [
        (b["batch"], s["step_id"], s["message"])
        for b in platform.batches
        if b["run"] == f"{path.stem}-2"
        for s in b["steps"]
    ] == [(1, 1, "second")]


def test_prompt_appended_after_cut_scan_waits_for_the_next_read(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt appended between the scan and the group read cannot enter Run 1."""
    from ge_cli import _workflow_cli
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(_line("user", "first"))
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    scan = _workflow_cli.find_next_prompt

    def append_after_scan(*args: Any) -> Any:
        """Append the next prompt after the hook worker checked EOF."""
        split = scan(*args)
        with path.open("a") as handle:
            handle.write(_line("user", "second"))
        return split

    with monkeypatch.context() as patch:
        patch.setattr(_workflow_cli, "find_next_prompt", append_after_scan)
        upload(_event(path, "UserPromptSubmit", prompt="second"))
    upload(_event(path, "Stop"))
    assert [
        (b["run"], s["step_id"], s["message"])
        for b in platform.batches
        for s in b["steps"]
    ] == [(path.stem, 1, "first"), (f"{path.stem}-2", 1, "second")]


def test_lost_reply_at_cut_and_start_offset_rewind(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lost reply right before or after the cut recovers without replaying Run 1."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one") + _assistant("m1", [{"type": "text", "text": "r1"}])
    )
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with path.open("a") as handle:
        handle.write(
            _line("user", "job two")
            + _assistant("m2", [{"type": "text", "text": "r2"}])
        )
    # First batch of Run 2 loses its reply (network drop).
    platform.next_batch_status.append(httpx.ConnectError("dropped"))
    upload(_event(path, "UserPromptSubmit", prompt="job two"))

    # Next hook retries Run 2 batch 1 cleanly from start_offset, with zero Run 1 steps.
    upload(_event(path, "Stop"))
    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    assert run2_batches
    assert run2_batches[0]["batch"] == 1
    run2_ok = [b for b in run2_batches[1:]]
    steps = [s for b in run2_ok for s in b["steps"]]
    assert [s["step_id"] for s in steps] == [1, 2]
    assert [s["message"] for s in steps] == ["job two", "r2"]


def test_end_pending_flushes_after_404_and_clears_on_permanent_refusal(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """done before batch 1 ends once batch 1 lands, and stops on a 422 refusal."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    runner = CliRunner()

    # Case 1: done runs while batch 1 has not reached the server yet (404).
    p1 = _claude_log(root, "fast-session")
    p1.write_text(
        _line("user", "fast") + _assistant("m1", [{"type": "text", "text": "ok"}])
    )
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_event(p1, "UserPromptSubmit", prompt="fast"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "fast-session")
    res = runner.invoke(app, ["workflow", "done"])
    assert res.exit_code == 0, res.output
    # Next hook uploads batch 1 and then flushes the pending /end.
    upload(_event(p1, "Stop"))
    assert platform.runs[("default", "fast-session")]["ended"] is True

    # Case 2: batch 1 is permanently refused (422) -> end_pending clears, no loop.
    p2 = _claude_log(root, "refused-session")
    p2.write_text(
        _line("user", "bad") + _assistant("m2", [{"type": "text", "text": "no"}])
    )
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_event(p2, "UserPromptSubmit", prompt="bad"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "refused-session")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    platform.next_batch_status.append(422)
    ends_before = len(platform.ends)
    upload(_event(p2, "Stop"))
    # Subsequent hook does not keep retrying /end for the never-created run.
    upload(_event(p2, "Stop"))
    assert len(platform.ends) == ends_before


def test_done_sends_the_run_ended_event_also_when_it_is_sent_later(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`done` says that the run is over, also in the end the hooks send for it."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(
        _line("user", "work") + _assistant("m1", [{"type": "text", "text": "ok"}])
    )
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    platform.next_end_status.append(503)
    CliRunner().invoke(app, ["workflow", "done"])
    upload(_event(path, "Stop"))

    event = {"type": "workflow.run.ended", "version": 1, "run": path.stem}
    assert platform.ends == [event, event]


@pytest.mark.parametrize("retry", ["hook", "command", "named", "late", "changed"])
def test_done_preserves_run_outcomes(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, retry: str
) -> None:
    """A retry sends the saved report, and a closed named run can still receive one."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(
        _line("user", "work") + _assistant("m1", [{"type": "text", "text": "ok"}])
    )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    if retry == "named":
        monkeypatch.setenv("SE_WORKFLOW_RUN", "team")
    upload(_event(path, "Stop"))
    runner = CliRunner()
    done = ["workflow", "done"]
    counts = dict(
        outcome=2, round=3, finding=0, reopen=0, regression=0, mistake=0, wrong=0
    )
    report: dict[str, Any] = {"counts": counts, "seats": []}
    invalid = dict(report, counts=dict(counts, round=True))
    refused = runner.invoke(app, [*done, "--outcomes", json.dumps(invalid)])
    assert refused.exit_code != 0 and not platform.ends
    if retry in {"named", "late"}:
        assert runner.invoke(app, done).exit_code == 0
    if retry != "named":
        platform.next_end_status.append(503)
    supplied = report
    if retry == "hook":
        credential = "sk-ant-api03-" + "A1b2C3d4" * 11 + "-abcdefAA"
        seat = dict(counts, seat="[redacted:credential]", models=["model"], pr_rounds=3)
        report["seats"] = [seat]
        supplied = dict(report, seats=[dict(seat, seat=credential)])
    sent = runner.invoke(app, [*done, "--outcomes", json.dumps(supplied)])
    assert sent.exit_code == (0 if retry == "named" else 1), sent.output
    if retry == "hook":
        assert state.leads(root, WORKFLOW)[0][1]["end_outcomes"][path.stem] == report
    event = {
        "type": "workflow.run.ended",
        "version": 1,
        "run": "team" if retry == "named" else path.stem,
    }
    if retry == "changed":
        platform.next_end_status.append(503)
        changed = dict(report, counts=dict(counts, round=9))
        retried = runner.invoke(app, [*done, "--outcomes", json.dumps(changed)])
        assert retried.exit_code == 1, retried.output
    if retry in {"hook", "late", "changed"}:
        upload(_event(path, "Stop"))
    elif retry == "command":
        assert runner.invoke(app, done).exit_code == 0
    reported = dict(event, outcomes=report)
    if retry == "changed":
        assert platform.ends == [reported, reported, reported]
    elif retry == "late":
        assert platform.ends == [event, reported, reported]
    else:
        assert platform.ends == [event if retry == "named" else reported, reported]


def test_done_retries_the_saved_report_after_a_cut_and_late_child_batch(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry the old run's report without closing the lead's new run."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    monkeypatch.setattr(time, "time", lambda: 130.0)
    monkeypatch.setattr(
        state, "off_periods", lambda project: TracingPeriods((100.0, 110.0))
    )
    path.touch()
    upload(_event(path, "SessionStart"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    counts = dict(
        outcome=2, round=3, finding=0, reopen=0, regression=0, mistake=0, wrong=0
    )
    report = {"counts": counts, "seats": []}
    runner = CliRunner()
    done = ["workflow", "done", "--outcomes"]
    assert runner.invoke(app, [*done, json.dumps(report)]).exit_code == 0
    assert not platform.runs

    path.write_text(_line("user", "new work", timestamp=_iso_at(140)))
    upload(_event(path, "UserPromptSubmit", prompt="new work"))
    child = path.with_suffix("") / "subagents" / "agent-late.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text(
        json.dumps({"type": "progress", "timestamp": _iso_at(120)})
        + "\n"
        + _line("user", "late work", timestamp=_iso_at(141))
    )
    platform.next_end_status.extend([200, 503])
    upload(_event(path, "SubagentStop", agent_id="late"))
    assert not platform.runs[("default", path.stem)]["ended"]
    before = state.leads(root, WORKFLOW)
    assert before[0][1]["run"] == f"{path.stem}-2"
    assert before[0][1]["end_outcomes"][path.stem] == report

    changed = dict(report, counts=dict(counts, round=9))
    with monkeypatch.context() as retry:
        retry.setenv("SE_WORKFLOW_RUN", path.stem)
        retry.setenv("SE_WORKFLOW_LANE", "other")
        assert runner.invoke(app, [*done, json.dumps(changed)]).exit_code == 0
        assert platform.ends[-1]["lane"] == "other"
        assert platform.ends[-1]["outcomes"] == changed
        retry.setenv("SE_WORKFLOW_LANE", "default")
        result = runner.invoke(app, [*done, json.dumps(changed)])
        assert result.exit_code == 0, result.output
    assert platform.runs[("default", path.stem)]["ended"]
    assert platform.ends[-1]["outcomes"] == report
    assert state.leads(root, WORKFLOW) == before
    upload(_event(path, "Stop"))
    after = state.leads(root, WORKFLOW)[0][1]
    assert path.stem not in after["end_pending"]
    assert path.stem not in after["end_outcomes"]
    assert not platform.runs[("default", f"{path.stem}-2")]["ended"]


def test_named_run_stays_closed_after_done_and_status_reports_it(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Named run keeps sending late batches without reopen, and status says ended."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team-sprint")

    path.write_text(
        _line("user", "step one") + _assistant("m1", [{"type": "text", "text": "a1"}])
    )
    upload(_event(path, "Stop"))
    # SessionEnd only ends the session, not the named run.
    upload(_event(path, "SessionEnd"))
    assert platform.ends[-1].get("session") == path.stem
    assert platform.runs[("default", "team-sprint")]["ended"] is False

    # done ends the named run.
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert platform.runs[("default", "team-sprint")]["ended"] is True

    # Resume + new prompt still send as late batches without reopening.
    with path.open("a") as handle:
        handle.write(
            _line("user", "late work")
            + _assistant("m2", [{"type": "text", "text": "a2"}])
        )
    upload(_event(path, "SessionStart", source="resume"))
    upload(_event(path, "UserPromptSubmit", prompt="late work"))
    upload(_event(path, "Stop"))
    assert platform.runs[("default", "team-sprint")]["ended"] is True
    assert all(not b["reopen"] for b in platform.batches[-2:])
    assert "late work" in [s["message"] for b in platform.batches for s in b["steps"]]

    status = runner.invoke(app, ["workflow", "status"])
    assert status.exit_code == 0
    assert "ended" in status.output.lower()
    assert "SE_WORKFLOW_RUN" in status.output


def test_cli_row_without_prompt_event_cuts_on_prompt_record(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CLI row without a prompt-submit hook (Antigravity/Pi) cuts on prompt_time."""
    from ge_cli import _workflow_cli
    from ge_cli._workflow_upload import upload

    root, platform = env
    log_root = root / "noprompt"
    log_root.mkdir()
    log_file = log_root / "conv-1.jsonl"

    def accept(ev: dict[str, Any]) -> _workflow_cli.AcceptedHook | None:
        """Accept any synthetic event for conv-1."""
        return _workflow_cli.AcceptedHook(
            root=log_root,
            file=log_file,
            session_id="conv-1",
            wake={"kind": "Activity", "resume": False, "agent": None},
        )

    def read_group(lead: Any, _t: Any, _l: Any) -> list[tuple[Any, bytes]]:
        """Read only the synthetic lead transcript."""
        return [(lead, lead.read())]

    def project(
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
        """Project synthetic JSONL role/text lines into ATIF steps."""
        del subagent, final, final_before, force, periods, previous, carried
        steps, consumed, sid = [], 0, next_step_id
        for raw in data.splitlines(keepends=True):
            if not raw.endswith(b"\n"):
                break
            consumed += len(raw)
            rec = json.loads(raw)
            steps.append(
                {"step_id": sid, "source": rec["role"], "message": rec["text"]}
            )
            sid += 1
        return SessionPiece(steps, consumed, sid, len(steps), "m", "1", None)

    row = _workflow_cli.WorkflowCli(
        name="noprompt",
        home=lambda: log_root,
        accept_hook=accept,
        read_group=read_group,
        project_session=project,
        session_env_vars=("NOPROMPT_CONV_ID",),
        new_work_events=frozenset(),
        prompt_time=lambda rec, *_rest: (
            rec.get("ts") if rec.get("role") == "user" else None
        ),
    )
    monkeypatch.setitem(_workflow_cli.WORKFLOW_CLIS, "noprompt", row)
    runner = CliRunner()

    log_file.write_text(
        json.dumps({"role": "user", "text": "one", "ts": time.time()})
        + "\n"
        + json.dumps({"role": "agent", "text": "a1"})
        + "\n"
    )
    upload({}, cli="noprompt")
    monkeypatch.setenv("NOPROMPT_CONV_ID", "conv-1")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with log_file.open("a") as handle:
        handle.write(
            json.dumps({"role": "agent", "text": "closing"})
            + "\n"
            + json.dumps({"role": "user", "text": "two", "ts": time.time()})
            + "\n"
            + json.dumps({"role": "agent", "text": "a2"})
            + "\n"
        )
    upload({}, cli="noprompt")

    run1_msgs = [
        s["message"]
        for b in platform.batches
        if b["run"] == "conv-1"
        for s in b["steps"]
    ]
    run2_batches = [b for b in platform.batches if b["run"] != "conv-1"]
    assert run1_msgs == ["one", "a1", "closing"]
    assert run2_batches and run2_batches[0]["batch"] == 1
    assert [s["message"] for b in run2_batches for s in b["steps"]] == ["two", "a2"]


def test_slash_command_next_job_cuts_into_new_run(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A next job starting with a slash command cuts into a fresh run."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one") + _assistant("m1", [{"type": "text", "text": "done"}])
    )
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    slash = (
        "<command-message>review</command-message>\n"
        "<command-name>/review</command-name>"
    )
    with path.open("a") as handle:
        handle.write(
            _line("user", slash)
            + _assistant("m2", [{"type": "text", "text": "Reviewing."}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="/review"))
    upload(_event(path, "Stop"))

    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    assert run2_batches and run2_batches[0]["batch"] == 1
    assert [s["message"] for b in run2_batches for s in b["steps"]] == [
        slash,
        "Reviewing.",
    ]


def test_two_prompts_in_one_burst_after_done_cut_at_first_prompt(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two prompts arriving in one burst after done both land in Run 2 from prompt 1."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one") + _assistant("m1", [{"type": "text", "text": "done"}])
    )
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Queue two UserPromptSubmit wakes in the same burst before coalesce runs.
    with path.open("a") as handle:
        handle.write(
            _line("user", "first new prompt")
            + _assistant("m2", [{"type": "text", "text": "reply one"}])
            + _line("user", "second new prompt")
            + _assistant("m3", [{"type": "text", "text": "reply two"}])
        )
    meta_path = state.lead_path(WORKFLOW, "default", "claude-code", path.stem)
    folder = state.lead_folder(meta_path)
    state.write_state(
        folder / "0.wake",
        {
            "kind": "UserPromptSubmit",
            "resume": False,
            "agent": None,
            "local": False,
            "at": time.time(),
            "file": str(path),
            "root": str(path.parents[2]),
        },
    )
    upload(_event(path, "UserPromptSubmit", prompt="second new prompt"))
    upload(_event(path, "Stop"))

    run1_msgs = [
        s["message"]
        for b in platform.batches
        if b["run"] == path.stem
        for s in b["steps"]
    ]
    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    run2_msgs = [s["message"] for b in run2_batches for s in b["steps"]]
    assert "first new prompt" not in run1_msgs
    assert run2_msgs == [
        "first new prompt",
        "reply one",
        "second new prompt",
        "reply two",
    ]


def test_late_child_file_appearing_after_cut_is_sent_once(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child file created only after the cut is not dropped forever; it sends once."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    sub_dir = path.with_suffix("") / "subagents"
    sub_dir.mkdir(parents=True)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [{"type": "tool_use", "id": "spawn-late", "name": "Agent", "input": {}}],
            stop_reason="tool_use",
        )
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    started = _now_iso()
    # Cut happens before the child file exists on disk.
    with path.open("a") as handle:
        handle.write(
            _line("user", "job two")
            + _assistant("m2", [{"type": "text", "text": "r2"}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="job two"))
    upload(_event(path, "Stop"))

    # Child file appears only after the cut, then finishes with SessionEnd.
    late = sub_dir / "agent-late1.jsonl"
    (sub_dir / "agent-late1.meta.json").write_text(
        json.dumps({"toolUseId": "spawn-late"})
    )
    late.write_text(
        _line("user", "late child work", timestamp=started)
        + _assistant("sl1", [{"type": "text", "text": "late child result"}])
    )
    upload(_event(path, "SessionEnd"))

    late_batches = [b for b in platform.batches if b["session"] == "late1"]
    late_msgs = [s["message"] for b in late_batches for s in b["steps"]]
    assert late_msgs == ["late child work", "late child result"]
    assert {b["run"] for b in late_batches} == {path.stem}
    assert [e["run"] for e in platform.ends if e.get("session") == "late1"] == [
        path.stem
    ]


def _codex_child_log(root: Path, parent_id: str, child_id: str) -> Path:
    """Create a Codex subagent transcript path under the isolated Codex home."""
    path = (
        root
        / ".codex"
        / "sessions"
        / "2026"
        / "12"
        / "22"
        / f"rollout-2026-12-22T01-00-05-{child_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {
        "timestamp": _now_iso(),
        "type": "session_meta",
        "payload": {
            "id": child_id,
            "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent_id}}},
        },
    }
    path.write_text(json.dumps(header) + "\n")
    return path


@pytest.mark.parametrize("finish_before_cut", [False, True])
def test_claude_ended_child_not_resent_into_run2_at_session_end(
    env: tuple[Path, _FakePlatform],
    monkeypatch: pytest.MonkeyPatch,
    finish_before_cut: bool,
) -> None:
    """A Claude subagent ended before or after the cut is never sent into Run 2."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    sub_dir = path.with_suffix("") / "subagents"
    sub_dir.mkdir(parents=True)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one")
        + _assistant(
            "m1",
            [{"type": "tool_use", "id": "spawn-1", "name": "Agent", "input": {}}],
            stop_reason="tool_use",
        )
    )
    a1 = sub_dir / "agent-a1.jsonl"
    (sub_dir / "agent-a1.meta.json").write_text(json.dumps({"toolUseId": "spawn-1"}))
    a1.write_text(
        _line("user", "sub1") + _assistant("sa1", [{"type": "text", "text": "sub1 ok"}])
    )
    upload(_event(path, "UserPromptSubmit", prompt="job one"))
    if finish_before_cut:
        upload(_event(path, "SubagentStop", agent_id="a1"))

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with path.open("a") as handle:
        handle.write(
            _line("user", "job two")
            + _assistant("m2", [{"type": "text", "text": "r2"}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="job two"))
    if not finish_before_cut:
        upload(_event(path, "SubagentStop", agent_id="a1"))
    upload(_event(path, "Stop"))
    upload(_event(path, "SessionEnd"))

    a1_batches = [b for b in platform.batches if b["session"] == "a1"]
    assert a1_batches
    assert {b["run"] for b in a1_batches} == {path.stem}


@pytest.mark.parametrize("finish_before_cut", [False, True])
def test_codex_ended_child_not_resent_into_run2_at_session_end(
    env: tuple[Path, _FakePlatform],
    monkeypatch: pytest.MonkeyPatch,
    finish_before_cut: bool,
) -> None:
    """A Codex subagent ended before or after the cut never leaks into Run 2."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root)
    child_id = str(uuid4())
    child_path = _codex_child_log(root, sid, child_id)
    runner = CliRunner()

    path.write_text(_codex_user("job one") + _codex_assistant("calling child"))
    with child_path.open("a") as handle:
        handle.write(_codex_user("sub prompt") + _codex_assistant("sub answer"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    upload(
        _codex_event(
            child_path,
            sid,
            "SubagentStop" if finish_before_cut else "SubagentStart",
            agent_id=child_id,
            agent_transcript_path=str(child_path),
        ),
        cli="codex",
    )

    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with path.open("a") as handle:
        handle.write(_codex_user("job two") + _codex_assistant("second reply"))
    upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    if not finish_before_cut:
        upload(
            _codex_event(
                child_path,
                sid,
                "SubagentStop",
                agent_id=child_id,
                agent_transcript_path=str(child_path),
            ),
            cli="codex",
        )
    # A late Codex hook naming the ended child must not add it to Run 2 either.
    upload(_codex_event(child_path, sid, "PostToolUse", agent_id=child_id), cli="codex")
    upload(_codex_event(path, sid, "SessionEnd"), cli="codex")

    child_batches = [b for b in platform.batches if b["session"] == child_id]
    assert child_batches
    assert {b["run"] for b in child_batches} == {sid}


@pytest.mark.parametrize("schedule", ["prompt", "late-log", "first-batch"])
def test_hook_during_end(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, schedule: str
) -> None:
    """Enqueue a real wake while /end is in flight, including after an early 404."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root, "first")
    path.write_text(
        _line("user", "job one") + _assistant("m1", [{"type": "text", "text": "r1"}])
    )
    first = schedule == "first-batch"
    if first:
        platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    second = _line("user", "raced job two") + _assistant(
        "m2", [{"type": "text", "text": "raced answer"}]
    )
    queued = Event()
    write, serve = state.write_state, platform.handle
    pending: list[list[str] | None] = []
    workers = []

    def signal(file: Path, row: dict[str, Any]) -> None:
        """Signal once the waiting sender has published its wake."""
        write(file, row)
        if file.suffix == ".wake":
            queued.set()

    def race(request: httpx.Request) -> httpx.Response:
        """Start the sender between the server's reply and the client's receipt."""
        response = serve(request)
        if request.url.path.endswith("/end") and not pending:
            pending.append(state.leads(root, WORKFLOW)[0][1].get("end_pending"))
            if schedule == "prompt":
                with path.open("a") as handle:
                    handle.write(second)
            event = (
                _event(path, "Stop")
                if first
                else _event(path, "UserPromptSubmit", prompt="raced job two")
            )
            workers.append(pool.submit(upload, event))
            assert queued.wait(1)
        return response

    monkeypatch.setattr(state, "write_state", signal)
    monkeypatch.setattr(platform, "handle", race)
    with ThreadPoolExecutor(1) as pool:
        result = CliRunner().invoke(app, ["workflow", "done"])
        assert result.exit_code == 0, result.output
        workers[0].result()
    if schedule == "late-log":
        with path.open("a") as handle:
            handle.write(second)
    if not first:
        upload(_event(path, "Stop"))
    assert pending == [["first"]]
    assert platform.runs["default", path.stem]["ended"]
    assert platform.ends == [{**state.RUN_ENDED, "run": path.stem}] * (
        2 if first else 1
    )
    if not first:
        run2_batches = [b for b in platform.batches if b["run"] == "first-2"]
        assert run2_batches and run2_batches[0]["batch"] == 1
        assert [s["message"] for b in run2_batches for s in b["steps"]] == [
            "raced job two",
            "raced answer",
        ]


@pytest.mark.parametrize("outcome", [200, 401, 403, 500, "offline", "killed"])
def test_done_recovers_once(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, outcome: int | str
) -> None:
    """Retry uncertain ends on wake and deduplicate success."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(_line("user", "first"))
    upload(_event(path, "Stop"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    serve = platform.handle

    def interrupt(request: httpx.Request) -> httpx.Response:
        """Interrupt a send before it reaches the server."""
        if outcome == "offline":
            raise httpx.ConnectError("offline")
        if outcome == "killed":
            raise KeyboardInterrupt
        return serve(request)

    if isinstance(outcome, int):
        platform.next_end_status.append(outcome)
    with monkeypatch.context() as patch:
        patch.setattr(platform, "handle", interrupt)
        res = CliRunner().invoke(app, ["workflow", "done"])
    assert res.exit_code == ({200: 0, "killed": 130}.get(outcome, 1))
    if outcome in (401, 403):
        assert not state.leads(root, WORKFLOW)[0][1].get("done")
        upload(_event(path, "Stop"))
        assert not platform.runs["default", path.stem]["ended"]
        return
    if outcome in ("offline", 500):
        assert "saved" in res.output and "next update" in res.output
    upload(_event(path, "Stop"))
    assert platform.runs["default", path.stem]["ended"]
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    assert len(platform.ends) == (2 if outcome == 500 else 1)


def test_codex_injected_notifications_after_done_do_not_cut_early(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex <subagent_notification> and <turn_aborted> user blocks do not cut early."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root)
    runner = CliRunner()

    path.write_text(_codex_user("job one") + _codex_assistant("done"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with path.open("a") as handle:
        handle.write(
            _codex_user("<subagent_notification>done</subagent_notification>")
            + _codex_user("<turn_aborted>stopped</turn_aborted>")
            + _codex_user("real second codex prompt")
            + _codex_assistant("real second answer")
        )
    upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    upload(_codex_event(path, sid, "Stop"), cli="codex")

    run2_batches = [b for b in platform.batches if b["run"] != sid]
    assert run2_batches
    run2_msgs = [s["message"] for b in run2_batches for s in b["steps"]]
    assert run2_msgs == ["real second codex prompt", "real second answer"]


def test_named_run_404_on_done_does_not_mark_lead_ended(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 on done for a named run leaves the lead open and status clear."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()
    monkeypatch.setenv("SE_WORKFLOW_RUN", "unflushed-team")

    path.write_text(_line("user", "queued"))
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_event(path, "UserPromptSubmit"))

    # Server has never seen the named run -> 404 -> prints No run to end, stays open.
    res = runner.invoke(app, ["workflow", "done"])
    assert res.exit_code == 0
    assert "No run to end" in res.output
    status = runner.invoke(app, ["workflow", "status"])
    assert "ended" not in status.output.lower()


def test_undated_trailing_lines_under_off_periods_do_not_block_cut(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undated lines between Run 1's last step and Prompt 2 still cut to Run 2."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    runner = CliRunner()

    path.write_text(
        _line("user", "job one") + _assistant("m1", [{"type": "text", "text": "r1"}])
    )
    upload(_event(path, "Stop"))
    # Toggle off/connect so periods.boundaries is non-empty while interval is None.
    with state.tracing_switch(root, off=True):
        pass
    with state.tracing_switch(root, off=False):
        pass
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with path.open("a") as handle:
        handle.write(
            json.dumps({"type": "queue-operation"})
            + "\n"
            + json.dumps({"type": "last-prompt"})
            + "\n"
            + _line("user", "job two after undated")
            + _assistant("m2", [{"type": "text", "text": "r2"}])
        )
    upload(_event(path, "UserPromptSubmit"))
    upload(_event(path, "Stop"))

    run2_batches = [b for b in platform.batches if b["run"] != path.stem]
    assert run2_batches and run2_batches[0]["batch"] == 1
    assert [s["message"] for b in run2_batches for s in b["steps"]] == [
        "job two after undated",
        "r2",
    ]


def _iso_at(epoch: float) -> str:
    """Format a UTC epoch float as fractional ISO-8601."""
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _ag_log(root: Path, conv_id: str) -> Path:
    """Create a made-up Antigravity transcript path under isolated HOME."""
    path = (
        root
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conv_id
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _ag_rec(kind: str, content: str, ts: float, **extra: Any) -> str:
    """Encode one made-up Antigravity JSONL record."""
    return (
        json.dumps(
            {
                "type": kind,
                "content": content,
                "created_at": _iso_at(ts),
                "status": "DONE",
                "source": "fixture",
                "step_index": 1,
                **extra,
            }
        )
        + "\n"
    )


def _ag_event(
    path: Path, conv_id: str, kind: str, *, root_id: str | None = None, **extra: Any
) -> dict[str, Any]:
    """Build a made-up Antigravity hook payload."""
    return {
        "hookEventName": kind,
        "conversationId": conv_id,
        "rootConversationId": root_id or conv_id,
        "transcriptPath": str(path),
        "cwd": str(Path.cwd()),
        **extra,
    }


def _pi_log(root: Path, session_id: str) -> Path:
    """Create a made-up Pi session path under isolated HOME."""
    path = (
        root
        / ".pi"
        / "agent"
        / "sessions"
        / "--project--"
        / f"2026-12-22T10-00-00-000Z_{session_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _pi_rec(kind: str, ts: float, **fields: Any) -> str:
    """Encode one made-up Pi JSONL record."""
    return json.dumps({"type": kind, "timestamp": _iso_at(ts), **fields}) + "\n"


def _pi_msg(role: str, text: str, ts: float, **extra: Any) -> str:
    """Encode one made-up Pi user or assistant message line."""
    content: Any = text if role == "user" else [{"type": "text", "text": text}]
    return _pi_rec("message", ts, message={"role": role, "content": content, **extra})


def _pi_event(
    path: Path, session_id: str, event: str, reason: str | None = None
) -> dict[str, Any]:
    """Build a made-up Pi extension payload."""
    body: dict[str, Any] = {
        "event": event,
        "session_id": session_id,
        "session_file": str(path),
    }
    if reason is not None:
        body["reason"] = reason
    return body


def _grok_log(root: Path, session_id: str) -> Path:
    """Create a made-up Grok transcript path under isolated HOME."""
    path = (
        root
        / ".grok"
        / "agent-host"
        / "projects"
        / "proj"
        / "agent-transcripts"
        / session_id
        / f"{session_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _grok_rec(role: str, blocks: list[dict[str, Any]]) -> str:
    """Encode one made-up Grok JSONL record (no timestamps)."""
    return json.dumps({"role": role, "message": {"content": blocks}}) + "\n"


def _grok_event(
    kind: str, sid: str, ts: float, path: Path | None = None, **extra: Any
) -> dict[str, Any]:
    """Build a made-up Grok 2.0.25 hook payload."""
    body: dict[str, Any] = {
        "hookEventName": kind,
        "sessionId": sid,
        "timestamp": _iso_at(ts),
        "cwd": str(Path.cwd()),
        **extra,
    }
    if path is not None:
        body["transcriptPath"] = str(path)
    return body


def test_antigravity_done_cuts_run_and_selects_by_env_var(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity picks the calling session, finishes Run 1, and opens <session>-2."""
    from ge_cli._workflow_cli import ANTIGRAVITY
    from ge_cli._workflow_upload import upload

    assert ANTIGRAVITY.session_env_vars == (
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    )
    assert ANTIGRAVITY.new_work_events == frozenset()
    assert ANTIGRAVITY.prompt_time is not None

    root, platform = env
    now = [1_766_410_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    p1, p2 = _ag_log(root, "ag-1"), _ag_log(root, "ag-2")
    p1.write_text(
        _ag_rec("USER_INPUT", "ag job 1", now[0] - 5)
        + _ag_rec(
            "PLANNER_RESPONSE", "ag ans 1", now[0] - 4, input_tokens=5, output_tokens=3
        )
    )
    p2.write_text(_ag_rec("USER_INPUT", "other job", now[0] - 3))
    upload(_ag_event(p1, "ag-1", "Stop", fullyIdle=True), cli="antigravity")
    upload(_ag_event(p2, "ag-2", "Stop", fullyIdle=True), cli="antigravity")

    runner = CliRunner()
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "ag-1")
    res = runner.invoke(app, ["workflow", "done"])
    assert res.exit_code == 0, res.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "ag-1"}]

    with p1.open("a") as handle:
        handle.write(
            _ag_rec("PLANNER_RESPONSE", "ag closing", now[0] - 1)
            + _ag_rec("USER_INPUT", "ag job 2", now[0] + 2)
            + _ag_rec(
                "PLANNER_RESPONSE",
                "ag ans 2",
                now[0] + 3,
                input_tokens=4,
                output_tokens=2,
            )
        )
    now[0] += 4
    upload(_ag_event(p1, "ag-1", "Stop", fullyIdle=True), cli="antigravity")

    run1 = [b for b in platform.batches if b["run"] == "ag-1"]
    run2 = [b for b in platform.batches if b["run"] == "ag-1-2"]
    assert [s["message"] for b in run1 for s in b["steps"]] == [
        "ag job 1",
        "ag ans 1",
        "ag closing",
    ]
    assert run2 and run2[0]["batch"] == 1
    assert run2[0]["steps"][0]["step_id"] == 1
    assert run2[0]["total_tokens"] == 6
    assert [s["message"] for b in run2 for s in b["steps"]] == ["ag job 2", "ag ans 2"]

    monkeypatch.delenv("ANTIGRAVITY_ROOT_CONVERSATION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "ag-2")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert platform.ends[-1] == {**state.RUN_ENDED, "run": "ag-2"}


def test_antigravity_cut_preserves_privacy_state_across_off_on_switch(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity held, idle boundary, and switches survive a run cut."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = [1_766_420_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    runner = CliRunner()

    # Case A: open turn crosses off/on with no idle Stop -> Run 2 stays held.
    p_held = _ag_log(root, "ag-held")
    p_held.write_text(
        _ag_rec("USER_INPUT", "r1 prompt", now[0])
        + _ag_rec("PLANNER_RESPONSE", "r1 running", now[0] + 1)
    )
    upload(_ag_event(p_held, "ag-held", "PostInvocation"), cli="antigravity")

    now[0] += 5
    with state.tracing_switch(root, off=True):
        pass
    now[0] += 1
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "ag-held")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with p_held.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "secret while off", now[0] + 1))
    now[0] += 5
    with state.tracing_switch(root, off=False):
        pass
    with p_held.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "still held after on", now[0] + 1))
    upload(_ag_event(p_held, "ag-held", "PostInvocation"), cli="antigravity")
    assert not [b for b in platform.batches if b["run"] == "ag-held-2"]
    assert "secret while off" not in json.dumps(platform.batches)
    assert "still held after on" not in json.dumps(platform.batches)

    # Idle Stop clears the session-level hold; the next prompt sends into ag-held-2.
    upload(_ag_event(p_held, "ag-held", "Stop", fullyIdle=True), cli="antigravity")
    with p_held.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "after idle in run 2", now[0] + 5))
    upload(_ag_event(p_held, "ag-held", "PostInvocation"), cli="antigravity")
    r2_held = [b for b in platform.batches if b["run"] == "ag-held-2"]
    assert [s["message"] for b in r2_held for s in b["steps"]] == [
        "after idle in run 2"
    ]

    # Case B: idle Stop while off unholds Run 2, and a second off/on works too.
    now[0] += 20
    p_idle = _ag_log(root, "ag-idle")
    p_idle.write_text(
        _ag_rec("USER_INPUT", "b r1", now[0])
        + _ag_rec("PLANNER_RESPONSE", "b a1", now[0] + 1)
    )
    upload(_ag_event(p_idle, "ag-idle", "PostInvocation"), cli="antigravity")
    now[0] += 2
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "ag-idle")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    now[0] += 2
    with state.tracing_switch(root, off=True):
        pass
    with p_idle.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "b private off", now[0] + 1))
    upload(_ag_event(p_idle, "ag-idle", "Stop", fullyIdle=True), cli="antigravity")
    now[0] += 5
    with state.tracing_switch(root, off=False):
        pass
    with p_idle.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "b run2 public", now[0] + 1))
    upload(_ag_event(p_idle, "ag-idle", "PostInvocation"), cli="antigravity")
    r2_idle = [b for b in platform.batches if b["run"] == "ag-idle-2"]
    assert [s["message"] for b in r2_idle for s in b["steps"]] == ["b run2 public"]
    assert "b private off" not in json.dumps(platform.batches)

    # Off + idle Stop during Run 2 uses the shared lead wake folder and unholds Run 2.
    now[0] += 5
    with state.tracing_switch(root, off=True):
        pass
    with p_idle.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "b run2 private", now[0] + 1))
    upload(_ag_event(p_idle, "ag-idle", "Stop", fullyIdle=True), cli="antigravity")
    now[0] += 5
    with state.tracing_switch(root, off=False):
        pass
    with p_idle.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "b run2 public 2", now[0] + 1))
    upload(_ag_event(p_idle, "ag-idle", "PostInvocation"), cli="antigravity")
    r2_idle = [b for b in platform.batches if b["run"] == "ag-idle-2"]
    assert [s["message"] for b in r2_idle for s in b["steps"]] == [
        "b run2 public",
        "b run2 public 2",
    ]
    assert "b run2 private" not in json.dumps(platform.batches)


@pytest.mark.parametrize("cli", ["claude-code", "codex", "pi"])
def test_image_only_prompt_after_done(
    env: tuple[Path, _FakePlatform], cli: str
) -> None:
    """A Claude stream, Codex file or Pi extension image starts Run 2."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    sid = "lead"
    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    if cli == "claude-code":
        path = _claude_log(root, sid)
        first = _line("user", "first")
        source = {"type": "base64", "media_type": "image/png", "data": png}
        image = _line("user", [{"type": "image", "source": source}])
        reply = _assistant("m2", [{"type": "text", "text": "answer"}])
        submit, stop = _event(path, "UserPromptSubmit", prompt=""), _event(path, "Stop")
    elif cli == "codex":
        path, _ = _codex_log(root, sid)
        first = _codex_user("first")
        record = json.loads(_codex_user(""))
        record["payload"]["content"] = [
            {"type": "input_image", "file_id": "file_123", "detail": "high"}
        ]
        image = json.dumps(record) + "\n"
        reply = _codex_assistant("answer")
        submit = _codex_event(path, sid, "UserPromptSubmit", prompt="")
        stop = _codex_event(path, sid, "Stop")
    else:
        path = _pi_log(root, sid)
        first = _pi_rec("session", 100, id=sid) + _pi_msg("user", "first", 101)
        blocks = [
            {"type": "text", "text": ""},
            {"type": "image", "data": png, "mimeType": "image/png"},
        ]
        image = _pi_rec(
            "message",
            200,
            message={"role": "user", "content": blocks, "timestamp": 200000},
        )
        reply = _pi_msg("assistant", "answer", 201)
        submit, stop = None, _pi_event(path, sid, "turn_end")

    path.write_text(first)
    upload(stop, cli=cli)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as f:
        f.write(image + reply)
    if submit:
        upload(submit, cli=cli)
    upload(stop, cli=cli)
    assert [
        b["run"]
        for b in platform.batches
        for s in b["steps"]
        if s["message"] == "answer"
    ] == ["lead-2"]
    second = [b for b in platform.batches if b["run"] == "lead-2"]
    assert second[0]["batch"] == 1
    assert [s for b in second for s in b["steps"]][0]["step_id"] == 1
    assert platform.runs["default", sid]["ended"]


def test_image_in_non_prompt_does_not_cut() -> None:
    """Ignore nested tool images, synthetic messages and empty text without an image."""
    from ge_cli._workflow_cli import CLAUDE_CODE, CODEX, PI

    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AA=="},
    }
    result = {"type": "tool_result", "tool_use_id": "c1", "content": [image]}
    notice = json.loads(
        _codex_user("<subagent_notification>done</subagent_notification>")
    )
    notice["payload"]["content"].append({"type": "input_image", "file_id": "file_123"})
    for adapter, event in (
        (CLAUDE_CODE, json.loads(_line("user", [result]))),
        (CLAUDE_CODE, json.loads(_line("user", [image], isMeta=True))),
        (CODEX, notice),
        (PI, json.loads(_pi_msg("user", "", 100))),
    ):
        assert adapter.prompt_time is not None
        assert adapter.prompt_time(event, {}, 0, 1) is None


def test_pi_done_cuts_run_and_selects_by_env_var(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi picks the calling PI_SESSION_ID, ends Run 1, and starts <session>-2."""
    from ge_cli._workflow_cli import PI
    from ge_cli._workflow_upload import upload

    assert PI.session_env_vars == ("PI_SESSION_ID",)
    assert PI.new_work_events == frozenset()
    assert PI.prompt_time is not None

    root, platform = env
    now = [1_766_430_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    p1, p2 = _pi_log(root, "pi-1"), _pi_log(root, "pi-2")
    p1.write_text(
        _pi_rec("session", now[0] - 10, id="pi-1")
        + _pi_msg("user", "pi job 1", now[0] - 5)
        + _pi_msg(
            "assistant",
            "pi ans 1",
            now[0] - 4,
            usage={"input": 10, "output": 5},
        )
    )
    p2.write_text(
        _pi_rec("session", now[0] - 9, id="pi-2")
        + _pi_msg("user", "pi other", now[0] - 3)
        + _pi_msg("assistant", "pi other ans", now[0] - 2)
    )
    upload(_pi_event(p1, "pi-1", "turn_end"), cli="pi")
    upload(_pi_event(p2, "pi-2", "turn_end"), cli="pi")

    runner = CliRunner()
    monkeypatch.setenv("PI_SESSION_ID", "pi-1")
    res = runner.invoke(app, ["workflow", "done"])
    assert res.exit_code == 0, res.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "pi-1"}]

    with p1.open("a") as handle:
        handle.write(
            _pi_msg("user", "pi job 2", now[0] + 2)
            + _pi_msg(
                "assistant",
                "pi ans 2",
                now[0] + 3,
                usage={"input": 4, "output": 2},
            )
        )
    now[0] += 4
    upload(_pi_event(p1, "pi-1", "turn_end"), cli="pi")

    run1 = [b for b in platform.batches if b["run"] == "pi-1"]
    run2 = [b for b in platform.batches if b["run"] == "pi-1-2"]
    assert [s["message"] for b in run1 for s in b["steps"]] == ["pi job 1", "pi ans 1"]
    assert run2 and run2[0]["batch"] == 1
    assert run2[0]["steps"][0]["step_id"] == 1
    assert run2[0]["total_tokens"] == 6
    assert [s["message"] for b in run2 for s in b["steps"]] == ["pi job 2", "pi ans 2"]


def test_pi_resumed_and_forked_sessions_keep_skipped_history_out_of_run_2(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi forked parent history and resumed Run 1 history never leak into Run 2."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = [1_766_440_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    runner = CliRunner()

    # Forked session with copied parent history before header, cut after Run 1.
    pf = _pi_log(root, "pi-fork")
    pf.write_text(
        _pi_rec(
            "session", now[0] - 20, id="pi-fork", parentSession="/orig/parent.jsonl"
        )
        + _pi_msg("user", "copied parent ask", now[0] - 50)
        + _pi_msg("assistant", "copied parent ans", now[0] - 49)
        + _pi_msg("user", "fork job 1", now[0] - 5)
        + _pi_msg("assistant", "fork ans 1", now[0] - 4)
    )
    upload(_pi_event(pf, "pi-fork", "turn_end"), cli="pi")
    monkeypatch.setenv("PI_SESSION_ID", "pi-fork")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    with pf.open("a") as handle:
        handle.write(
            _pi_msg("user", "fork job 2", now[0] + 2)
            + _pi_msg("assistant", "fork ans 2", now[0] + 3)
        )
    upload(_pi_event(pf, "pi-fork", "turn_end"), cli="pi")
    assert [
        s["message"]
        for b in platform.batches
        if b["run"] == "pi-fork"
        for s in b["steps"]
    ] == ["fork job 1", "fork ans 1"]
    assert [
        s["message"]
        for b in platform.batches
        if b["run"] == "pi-fork-2"
        for s in b["steps"]
    ] == ["fork job 2", "fork ans 2"]
    assert "copied parent" not in json.dumps(platform.batches)

    # Forked session cut before first flush (offset 0, done_at before copied record):
    # copied parent prompt must not trigger the cut or enter Run 2.
    pf0 = _pi_log(root, "pi-fork0")
    pf0.write_text(
        _pi_rec(
            "session", now[0] + 100, id="pi-fork0", parentSession="/orig/parent.jsonl"
        )
        + _pi_msg("user", "copied old prompt", now[0] + 50)
        + _pi_msg("assistant", "copied old ans", now[0] + 51)
    )
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_pi_event(pf0, "pi-fork0", "session_start", "fork"), cli="pi")
    monkeypatch.setenv("PI_SESSION_ID", "pi-fork0")
    now[0] += 40
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    with pf0.open("a") as handle:
        handle.write(
            _pi_msg("user", "real fork prompt", now[0] + 70)
            + _pi_msg("assistant", "real fork ans", now[0] + 71)
        )
    upload(_pi_event(pf0, "pi-fork0", "turn_end"), cli="pi")
    assert [
        s["message"]
        for b in platform.batches
        if b["run"] == "pi-fork0-2"
        for s in b["steps"]
    ] == ["real fork prompt", "real fork ans"]
    assert "copied old" not in json.dumps(platform.batches)

    # Resumed session after done + shutdown stays closed; prompt opens -2.
    pr = _pi_log(root, "pi-res")
    now[0] += 200
    pr.write_text(
        _pi_rec("session", now[0] - 10, id="pi-res")
        + _pi_msg("user", "res job 1", now[0] - 5)
        + _pi_msg("assistant", "res ans 1", now[0] - 4)
    )
    upload(_pi_event(pr, "pi-res", "turn_end"), cli="pi")
    monkeypatch.setenv("PI_SESSION_ID", "pi-res")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    upload(_pi_event(pr, "pi-res", "session_shutdown", "quit"), cli="pi")
    upload(_pi_event(pr, "pi-res", "session_start", "resume"), cli="pi")
    assert all(not b.get("reopen") for b in platform.batches if b["run"] == "pi-res")
    with pr.open("a") as handle:
        handle.write(
            _pi_msg("user", "res job 2", now[0] + 2)
            + _pi_msg("assistant", "res ans 2", now[0] + 3)
        )
    upload(_pi_event(pr, "pi-res", "turn_end"), cli="pi")
    assert [
        s["message"]
        for b in platform.batches
        if b["run"] == "pi-res-2"
        for s in b["steps"]
    ] == ["res job 2", "res ans 2"]


def test_grok_waits_for_next_prompt_timestamp_after_done(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous Stop can see an undated Grok prompt before its hook arrives."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = 1_766_450_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    path = _grok_log(root, "delayed")
    upload(_grok_event("user_prompt_submit", "delayed", now - 5), cli="grok")
    path.write_text(_grok_rec("user", [{"type": "text", "text": "first"}]))
    upload(_grok_event("pre_tool_use", "delayed", now - 3, path), cli="grok")
    monkeypatch.setenv("GROK_SESSION_ID", "delayed")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as handle:
        handle.write(_grok_rec("assistant", [{"type": "text", "text": "closing"}]))
        handle.write(_grok_rec("user", [{"type": "text", "text": "second"}]))
    upload(_grok_event("stop", "delayed", now + 1, path, reason="end_turn"), cli="grok")
    upload(_grok_event("user_prompt_submit", "delayed", now + 2, path), cli="grok")
    assert [
        (b["run"], s["step_id"], s["message"])
        for b in platform.batches
        for s in b["steps"]
    ] == [
        ("delayed", 1, "first"),
        ("delayed", 2, "closing"),
        ("delayed-2", 1, "second"),
    ]


def test_grok_lost_prompt_hook_after_done_uses_next_prompt_time(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A third prompt releases the second even if its hook never arrived."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = 1_766_450_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    path = _grok_log(root, "lost")
    upload(_grok_event("user_prompt_submit", "lost", now - 5), cli="grok")
    path.write_text(_grok_rec("user", [{"type": "text", "text": "first"}]))
    upload(_grok_event("pre_tool_use", "lost", now - 3, path), cli="grok")
    monkeypatch.setenv("GROK_SESSION_ID", "lost")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as handle:
        handle.write(_grok_rec("assistant", [{"type": "text", "text": "closing"}]))
        handle.write(_grok_rec("user", [{"type": "text", "text": "second"}]))
        handle.write(_grok_rec("assistant", [{"type": "text", "text": "reply two"}]))
    upload(_grok_event("stop", "lost", now + 1, path, reason="end_turn"), cli="grok")
    upload(_grok_event("user_prompt_submit", "lost", now + 2, path), cli="grok")
    with path.open("a") as handle:
        handle.write(_grok_rec("user", [{"type": "text", "text": "third"}]))
        handle.write(_grok_rec("assistant", [{"type": "text", "text": "reply three"}]))
    upload(_grok_event("stop", "lost", now + 3, path, reason="end_turn"), cli="grok")
    assert [
        (b["run"], s["step_id"], s["message"])
        for b in platform.batches
        for s in b["steps"]
    ] == [
        ("lost", 1, "first"),
        ("lost", 2, "closing"),
        ("lost-2", 1, "second"),
        ("lost-2", 2, "reply two"),
        ("lost-2", 3, "third"),
        ("lost-2", 4, "reply three"),
    ]


def test_grok_done_cuts_run_using_hook_prompt_time_and_selects_run(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grok cuts using saved UserPromptSubmit time and supports env or open-run done."""
    from ge_cli._workflow_cli import GROK
    from ge_cli._workflow_upload import upload

    assert GROK.session_env_vars == ("GROK_SESSION_ID",)
    assert GROK.new_work_events == frozenset({"UserPromptSubmit"})
    assert GROK.prompt_time is not None

    root, platform = env
    now = [1_766_450_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    p1, p2 = _grok_log(root, "grok-1"), _grok_log(root, "grok-2")

    # Turn 1 on grok-1 and grok-2 (grok 2.0.25 shape: prompt hook has no path).
    upload(_grok_event("user_prompt_submit", "grok-1", now[0] - 10), cli="grok")
    p1.write_text(
        _grok_rec("user", [{"type": "text", "text": "grok job 1"}])
        + _grok_rec("assistant", [{"type": "text", "text": "grok ans 1"}])
    )
    upload(_grok_event("stop", "grok-1", now[0] - 8, p1, reason="end_turn"), cli="grok")

    upload(_grok_event("user_prompt_submit", "grok-2", now[0] - 6), cli="grok")
    p2.write_text(
        _grok_rec("user", [{"type": "text", "text": "other grok"}])
        + _grok_rec("assistant", [{"type": "text", "text": "other ans"}])
    )
    upload(_grok_event("stop", "grok-2", now[0] - 4, p2, reason="end_turn"), cli="grok")

    runner = CliRunner()
    # Without GROK_SESSION_ID and 2 open runs, done refuses and lists both.
    refused = runner.invoke(app, ["workflow", "done"])
    assert refused.exit_code == 1
    assert "grok-1" in refused.output and "grok-2" in refused.output

    # With GROK_SESSION_ID set, done ends grok-1 only.
    monkeypatch.setenv("GROK_SESSION_ID", "grok-1")
    res = runner.invoke(app, ["workflow", "done"])
    assert res.exit_code == 0, res.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "grok-1"}]

    # Prompt 2 arrives with no transcriptPath on user_prompt_submit, plus a tool call.
    now[0] += 5
    upload(_grok_event("user_prompt_submit", "grok-1", now[0]), cli="grok")
    with p1.open("a") as handle:
        handle.write(
            _grok_rec("user", [{"type": "text", "text": "grok job 2"}])
            + _grok_rec(
                "assistant",
                [
                    {"type": "text", "text": "running tool"},
                    {"type": "tool_use", "id": "gc2", "name": "Shell", "input": {}},
                ],
            )
        )
    upload(
        _grok_event(
            "post_tool_use",
            "grok-1",
            now[0] + 1,
            p1,
            toolUseId="gc2",
            toolResult="tool-ok",
        ),
        cli="grok",
    )
    upload(_grok_event("stop", "grok-1", now[0] + 2, p1, reason="end_turn"), cli="grok")

    run1 = [b for b in platform.batches if b["run"] == "grok-1"]
    run2 = [b for b in platform.batches if b["run"] == "grok-1-2"]
    assert [s["message"] for b in run1 for s in b["steps"]] == [
        "grok job 1",
        "grok ans 1",
    ]
    assert run2 and run2[0]["batch"] == 1
    assert run2[0]["steps"][0]["step_id"] == 1
    assert [s["message"] for b in run2 for s in b["steps"]] == [
        "grok job 2",
        "running tool",
    ]
    assert run2[-1]["steps"][-1]["observation"]["results"][0]["content"] == "tool-ok"

    # End grok-2 via env, then with GROK_SESSION_ID unset done finds sole open grok-1-2.
    monkeypatch.setenv("GROK_SESSION_ID", "grok-2")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    monkeypatch.delenv("GROK_SESSION_ID")
    res_sole = runner.invoke(app, ["workflow", "done"])
    assert res_sole.exit_code == 0, res_sole.output
    assert platform.ends[-1] == {**state.RUN_ENDED, "run": "grok-1-2"}


def test_antigravity_prior_child_receives_idle_stop_after_cut(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier Antigravity subagent receives its idle stop after a cut."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = [1_766_460_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    runner = CliRunner()

    lead_path = _ag_log(root, "ag-lead")
    child_path = _ag_log(root, "ag-child")
    lead_path.write_text(_ag_rec("USER_INPUT", "lead job 1", now[0]))
    child_path.write_text(_ag_rec("USER_INPUT", "child step 1", now[0] + 1))
    upload(_ag_event(lead_path, "ag-lead", "PostInvocation"), cli="antigravity")
    upload(
        _ag_event(child_path, "ag-child", "PostInvocation", root_id="ag-lead"),
        cli="antigravity",
    )

    now[0] += 5
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "ag-lead")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Cut to ag-lead-2 while ag-child is still active in ag-lead.
    with lead_path.open("a") as handle:
        handle.write(_ag_rec("USER_INPUT", "lead job 2", now[0] + 2))
    now[0] += 3
    upload(_ag_event(lead_path, "ag-lead", "Stop", fullyIdle=True), cli="antigravity")

    # Switch off, child writes private work + idle Stop, switch on, child continues.
    now[0] += 5
    with state.tracing_switch(root, off=True):
        pass
    with child_path.open("a") as handle:
        handle.write(_ag_rec("PLANNER_RESPONSE", "child private", now[0] + 1))
    upload(
        _ag_event(child_path, "ag-child", "Stop", root_id="ag-lead", fullyIdle=True),
        cli="antigravity",
    )
    now[0] += 5
    with state.tracing_switch(root, off=False):
        pass
    with child_path.open("a") as handle:
        handle.write(_ag_rec("PLANNER_RESPONSE", "child after idle", now[0] + 1))
    upload(
        _ag_event(child_path, "ag-child", "PostInvocation", root_id="ag-lead"),
        cli="antigravity",
    )

    child_run1 = [
        s["message"]
        for b in platform.batches
        if b["run"] == "ag-lead" and b["session"] == "ag-child"
        for s in b["steps"]
    ]
    child_run2 = [
        b
        for b in platform.batches
        if b["run"] == "ag-lead-2" and b["session"] == "ag-child"
    ]
    assert child_run1 == ["child step 1", "child after idle"]
    assert child_run2 == []
    assert "child private" not in json.dumps(platform.batches)


def test_grok_run2_off_hook_uses_shared_send_lock(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In Run 2, Grok off-period hook locking uses the lead's shared send lock."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = [1_766_470_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    runner = CliRunner()
    path = _grok_log(root, "grok-lock")

    upload(
        _grok_event("user_prompt_submit", "grok-lock", now[0], path, prompt="r1"),
        cli="grok",
    )
    path.write_text(
        _grok_rec("user", [{"type": "text", "text": "r1"}])
        + _grok_rec("assistant", [{"type": "text", "text": "a1"}])
    )
    upload(
        _grok_event("stop", "grok-lock", now[0] + 1, path, reason="end_turn"),
        cli="grok",
    )
    now[0] += 2
    monkeypatch.setenv("GROK_SESSION_ID", "grok-lock")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    now[0] += 2
    upload(
        _grok_event("user_prompt_submit", "grok-lock", now[0], path, prompt="r2 pub"),
        cli="grok",
    )
    with path.open("a") as handle:
        handle.write(
            _grok_rec("user", [{"type": "text", "text": "r2 pub"}])
            + _grok_rec("assistant", [{"type": "text", "text": "a2 pub"}])
        )
    upload(
        _grok_event("stop", "grok-lock", now[0] + 1, path, reason="end_turn"),
        cli="grok",
    )

    # Switch off in Run 2: off hook must use Run 1's shared lead lock folder.
    now[0] += 2
    with state.tracing_switch(root, off=True):
        pass
    upload(
        _grok_event(
            "user_prompt_submit", "grok-lock", now[0] + 1, path, prompt="r2 secret"
        ),
        cli="grok",
    )
    with path.open("a") as handle:
        handle.write(
            _grok_rec("user", [{"type": "text", "text": "r2 secret"}])
            + _grok_rec("assistant", [{"type": "text", "text": "a2 secret"}])
        )
    upload(
        _grok_event("stop", "grok-lock", now[0] + 2, path, reason="end_turn"),
        cli="grok",
    )

    [(meta_path, _)] = state.leads(root, WORKFLOW)
    shared = state.lead_folder(meta_path)
    run2_dirs = [
        p for p in (state.home() / "sessions").iterdir() if p.is_dir() and p != shared
    ]
    assert run2_dirs == []
    assert (shared / "send").is_file()

    now[0] += 5
    with state.tracing_switch(root, off=False):
        pass
    upload(
        _grok_event(
            "user_prompt_submit", "grok-lock", now[0] + 1, path, prompt="r2 after"
        ),
        cli="grok",
    )
    with path.open("a") as handle:
        handle.write(
            _grok_rec("user", [{"type": "text", "text": "r2 after"}])
            + _grok_rec("assistant", [{"type": "text", "text": "a2 after"}])
        )
    upload(
        _grok_event("stop", "grok-lock", now[0] + 2, path, reason="end_turn"),
        cli="grok",
    )
    run2_msgs = [
        s["message"]
        for b in platform.batches
        if b["run"] == "grok-lock-2"
        for s in b["steps"]
    ]
    assert run2_msgs == ["r2 pub", "a2 pub", "r2 after", "a2 after"]
    assert "r2 secret" not in json.dumps(platform.batches)


def test_grok_end_pending_does_not_delete_run2_tool_result(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferred done end on Run 1 must not delete Run 2 tool results before send."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    now = [1_766_480_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    runner = CliRunner()
    path = _grok_log(root, "grok-ep")

    # Turn 1 fails to send (offline), so done gets 404 and saves the run ID for retry.
    upload(_grok_event("user_prompt_submit", "grok-ep", now[0]), cli="grok")
    path.write_text(
        _grok_rec("user", [{"type": "text", "text": "ep job 1"}])
        + _grok_rec("assistant", [{"type": "text", "text": "ep ans 1"}])
    )
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(
        _grok_event("stop", "grok-ep", now[0] + 1, path, reason="end_turn"),
        cli="grok",
    )
    now[0] += 2
    monkeypatch.setenv("GROK_SESSION_ID", "grok-ep")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0

    # Prompt 2 + tool call arrive while still offline, saving Run 2's tool result.
    now[0] += 2
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_grok_event("user_prompt_submit", "grok-ep", now[0]), cli="grok")
    with path.open("a") as handle:
        handle.write(
            _grok_rec("user", [{"type": "text", "text": "ep job 2"}])
            + _grok_rec(
                "assistant",
                [
                    {"type": "text", "text": "ep tool"},
                    {"type": "tool_use", "id": "ep-c2", "name": "Shell", "input": {}},
                ],
            )
        )
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(
        _grok_event(
            "post_tool_use",
            "grok-ep",
            now[0] + 1,
            path,
            toolUseId="ep-c2",
            toolResult="kept-across-end-pending",
        ),
        cli="grok",
    )

    # Server recovers on Stop: Run 1 flushes and sends deferred /end, then Run 2 sends.
    upload(
        _grok_event("stop", "grok-ep", now[0] + 2, path, reason="end_turn"),
        cli="grok",
    )
    run2 = [b for b in platform.batches if b["run"] == "grok-ep-2"]
    assert run2 and run2[0]["batch"] == 1
    assert (
        run2[-1]["steps"][-1]["observation"]["results"][0]["content"]
        == "kept-across-end-pending"
    )
    # Leftover unjoined results are still cleaned up when the CLI session ends.
    upload(
        _grok_event(
            "post_tool_use",
            "grok-ep",
            now[0] + 3,
            path,
            toolUseId="ep-orphan",
            toolResult="stray",
        ),
        cli="grok",
    )
    [(meta_path, _)] = state.leads(root, WORKFLOW)
    results_dir = state.lead_folder(meta_path) / "results"
    assert list(results_dir.glob("*.json"))
    upload(
        _grok_event("session_end", "grok-ep", now[0] + 4, path, reason="shutdown"),
        cli="grok",
    )
    assert not list(results_dir.glob("*.json")) if results_dir.exists() else True


def test_after_done_truncated(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new prompt in the same second carries no fractional time."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    lead = _ag_log(root, "parent")
    monkeypatch.setattr(time, "time", lambda: 300.75)
    lead.write_text(_ag_rec("USER_INPUT", "one", 290))
    upload(_ag_event(lead, "parent", "Stop", fullyIdle=True), cli="antigravity")
    with lead.open("a") as f:
        f.write(_ag_rec("USER_INPUT", "unread", 300))
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "parent")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with lead.open("a") as f:
        f.write(
            _ag_rec("USER_INPUT", "two", 300)
            + _ag_rec("PLANNER_RESPONSE", "answer", 301)
        )
    monkeypatch.setattr(time, "time", lambda: 302.0)
    upload(_ag_event(lead, "parent", "Stop", fullyIdle=True), cli="antigravity")
    assert [(b["run"], s["message"]) for b in platform.batches for s in b["steps"]] == [
        ("parent", "one"),
        ("parent", "unread"),
        ("parent-2", "two"),
        ("parent-2", "answer"),
    ]


def test_end_waits_for_sending_first_batch(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier sender must finish batch one before done contacts the server."""
    import fcntl

    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(_line("user", "first"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    sending, waiting = Event(), Event()
    serve, lock = platform.handle, fcntl.flock
    statuses = []

    def record_lock(fd: Any, operation: int) -> None:
        """Signal when done attempts to take the sender's lock."""
        if sending.is_set():
            waiting.set()
        lock(fd, operation)

    def pause(request: httpx.Request) -> httpx.Response:
        """Allow the first batch to finish once done competes for send."""
        if request.url.path.endswith("/batches"):
            sending.set()
            assert waiting.wait(1)
        response = serve(request)
        if request.url.path.endswith("/end"):
            statuses.append(response.status_code)
        return response

    monkeypatch.setattr(fcntl, "flock", record_lock)
    monkeypatch.setattr(platform, "handle", pause)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(upload, _event(path, "Stop"))
        try:
            assert sending.wait(1)
            result = CliRunner().invoke(app, ["workflow", "done"])
        finally:
            waiting.set()
        worker.result()
    assert result.exit_code == 0, result.output
    assert statuses == [200]
    assert platform.runs["default", path.stem]["ended"]


def test_missing_previously_sent_run_does_not_retry(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 after acknowledged uploads never needs the first-batch retry."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(_line("user", "first"))
    upload(_event(path, "Stop"))
    platform.runs.clear()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    upload(_event(path, "Stop"))
    assert platform.ends == [{**state.RUN_ENDED, "run": path.stem}]


@pytest.mark.parametrize("partial", [True, False])
def test_codex_missing_child(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """A named child may have a partial header or no transcript at the cut."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root, "parent")
    child = _codex_child_log(root, sid, "child")
    header = child.read_text()
    if partial:
        child.write_text(header[:-1])
    else:
        child.unlink()
    path.write_text(_codex_user("first") + _codex_assistant("spawn"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    upload(_codex_event(child, sid, "SubagentStart", agent_id="child"), cli="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as f:
        f.write(_codex_user("second") + _codex_assistant("new reply"))
    upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    child.write_text(
        header + _codex_user("child question") + _codex_assistant("child answer")
    )
    upload(
        _codex_event(
            path,
            sid,
            "SubagentStop",
            agent_id="child",
            agent_transcript_path=str(child),
        ),
        cli="codex",
    )
    assert {b["run"] for b in platform.batches if b["session"] == "child"} == {sid}


def test_codex_grandchild_follows_parent_across_two_cuts(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child started by an older child stays with it, unlike a new sibling."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root, "lead")
    path.write_text(_codex_user("one"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    parent = _codex_child_log(root, sid, "parent")
    with parent.open("a") as f:
        f.write(_codex_user("first child"))
    upload(_codex_event(parent, sid, "SubagentStart", agent_id="parent"), cli="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    for prompt in ("two", "three"):
        assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
        with path.open("a") as f:
            f.write(_codex_user(prompt))
        upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    for owner, name in (("parent", "grand"), (sid, "sibling")):
        child = _codex_child_log(root, owner, name)
        with child.open("a") as f:
            f.write(_codex_user(name))
        upload(_codex_event(child, sid, "SubagentStart", agent_id=name), cli="codex")
    upload(_codex_event(path, sid, "SessionEnd"), cli="codex")
    assert [
        (b["run"], b["session"], b["parent_session"])
        for b in platform.batches
        if b["session"] != sid
    ] == [(sid, "parent", sid), (sid, "grand", "parent"), ("lead-3", "sibling", sid)]
    closed = state.leads(root, WORKFLOW)[0][1]["closed"]
    assert [run for run, _ in closed] == [sid, "lead-2"]


def test_antigravity_first_seen_breaks_timestamp_tie(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two child logs share the next prompt's second but appeared on opposite sides."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    lead, early, late = (_ag_log(root, n) for n in ("lead", "early", "late"))
    monkeypatch.setattr(time, "time", lambda: 300.75)
    lead.write_text(_ag_rec("USER_INPUT", "one", 299))
    upload(_ag_event(lead, "lead", "PostInvocation"), cli="antigravity")
    upload(
        _ag_event(early, "early", "PostInvocation", root_id="lead"), cli="antigravity"
    )
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with lead.open("a") as f:
        f.write(_ag_rec("USER_INPUT", "two", 300))
    upload(_ag_event(lead, "lead", "PostInvocation"), cli="antigravity")
    for path, name in ((early, "early"), (late, "late")):
        path.write_text(_ag_rec("USER_INPUT", name, 300))
        upload(
            _ag_event(path, name, "Stop", root_id="lead", fullyIdle=True),
            cli="antigravity",
        )
    assert [
        (b["run"], b["session"]) for b in platform.batches if b["session"] != "lead"
    ] == [("lead", "early"), ("lead-2", "late")]


def test_new_codex_child_wake_before_prompt_wake(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child from the next job can wake the sender before its lead's prompt hook."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root)
    path.write_text(_codex_user("one"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as f:
        f.write(_codex_user("two"))
    child = _codex_child_log(root, sid, "child")
    with child.open("a") as f:
        f.write(_codex_user("next child"))
    upload(_codex_event(child, sid, "SubagentStart", agent_id="child"), cli="codex")
    upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    assert [b["run"] for b in platform.batches if b["session"] == "child"] == [
        sid + "-2"
    ]


def test_current_child_resolves_root(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity may give done only the child conversation ID."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    lead, child = _ag_log(root, "parent"), _ag_log(root, "child")
    lead.write_text(_ag_rec("USER_INPUT", "one", 290))
    child.write_text(_ag_rec("USER_INPUT", "subtask", 291))
    upload(_ag_event(lead, "parent", "PostInvocation"), cli="antigravity")
    upload(
        _ag_event(child, "child", "PostInvocation", root_id="parent"), cli="antigravity"
    )
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "child")
    res = CliRunner().invoke(app, ["workflow", "done", "--cli", "antigravity"])
    assert res.exit_code == 0, res.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "parent"}]
    with lead.open("a") as f:
        f.write(_ag_rec("USER_INPUT", "two", 301))
    upload(_ag_event(lead, "parent", "PostInvocation"), cli="antigravity")
    retry = CliRunner().invoke(app, ["workflow", "done", "--cli", "antigravity"])
    assert retry.exit_code == 1
    assert "parent-2" in retry.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "parent"}]


def _legacy_session(
    env: tuple[Path, _FakePlatform], sid: str = "old"
) -> tuple[Path, dict[str, Any]]:
    """Create an uploaded checkpoint from before lead routing records existed."""
    root, platform = env
    key = state.digest(WORKFLOW, "builder", "old", "claude-code", sid)
    path = state.home() / "sessions" / (key + ".json")
    record: dict[str, Any] = dict(
        workflow_id=WORKFLOW,
        project=str(root),
        lane="builder",
        run="old",
        cli="claude-code",
        session=sid,
        seat=None,
        last_batch=1,
        last_step_id=1,
        offset=140,
        base_step=1,
        base_tokens=0,
        last_sent_at="2026-12-22T12:00:00Z",
        pending=None,
        stopped={},
    )
    state.write_state(path, record)
    platform.runs["builder", "old"] = dict(id=str(uuid4()), ended=False)
    return path, record


@pytest.mark.parametrize("caller", [False, True])
def test_legacy_cut_follows_same_session(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, caller: bool
) -> None:
    """A legacy cut keeps closing bytes and starts fresh on the next prompt."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root, "old")
    path.write_text(_line("user", "first", timestamp=_iso_at(90)))
    legacy, record = _legacy_session(env)
    state.write_state(legacy, dict(record, offset=path.stat().st_size))
    platform.sessions["builder", "old", "claude-code", "old"] = (1, 1)
    now = [100.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    if caller:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "old")
    runner = CliRunner()
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "old", "lane": "builder"}]
    monkeypatch.setenv("SE_WORKFLOW_LANE", "builder")
    with path.open("a") as stream:
        stream.write(_assistant("answer", [{"type": "text", "text": "closing"}]))
    upload(_event(path, "SessionStart", source="resume"))
    upload(_event(path, "Stop"))
    assert platform.runs["builder", "old"]["ended"]
    for index in (2, 3):
        now[0] += 10
        with path.open("a") as stream:
            stream.write(_line("user", f"job {index}", timestamp=_iso_at(now[0])))
        upload(_event(path, "UserPromptSubmit", prompt=f"job {index}"))
        upload(_event(path, "Stop"))
        batch = platform.batches[-1]
        assert (batch["run"], batch["batch"], batch["steps"][0]["step_id"]) == (
            f"old-{index}",
            1,
            1,
        )
        assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert [
        (b["run"], step["message"]) for b in platform.batches for step in b["steps"]
    ] == [("old", "closing"), ("old-2", "job 2"), ("old-3", "job 3")]
    assert not any(b["reopen"] for b in platform.batches)


def test_legacy_ordinary_close_reopens(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older SessionEnd alone never implies an explicit cut."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root, "old")
    path.write_text(_line("user", "first"))
    legacy, record = _legacy_session(env)
    state.write_state(legacy, dict(record, offset=path.stat().st_size, ended=True))
    platform.sessions["builder", "old", "claude-code", "old"] = (1, 1)
    platform.runs["builder", "old"]["ended"] = True
    monkeypatch.setenv("SE_WORKFLOW_LANE", "builder")
    upload(_event(path, "SessionStart", source="resume"))
    assert platform.batches[-1]["reopen"]
    assert not platform.runs["builder", "old"]["ended"]


@pytest.mark.parametrize("selection", ["named", "caller", "sole"])
@pytest.mark.parametrize("resume", [True, False])
def test_shared_end_marks_other_cli(
    env: tuple[Path, _FakePlatform],
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
    resume: bool,
) -> None:
    """CLI choice selects the run, and its whole local team observes the same end."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    claude = _claude_log(root, "alpha")
    codex, sid = _codex_log(root, "beta")
    claude.write_text(_line("user", "start"))
    codex.write_text(_codex_user("peer"))
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team")
    with monkeypatch.context() as other:
        other.setenv("SE_WORKFLOW_LANE", "other")
        upload(_codex_event(codex, sid, "Stop"), cli="codex")
    upload(_event(claude, "Stop"))
    upload(_codex_event(codex, sid, "Stop"), cli="codex")
    if not resume:
        upload(_codex_event(codex, sid, "SessionEnd"), cli="codex")
    runner = CliRunner()
    args = ["workflow", "done", "--cli", "claude-code"]
    if selection != "named":
        monkeypatch.delenv("SE_WORKFLOW_RUN")
    if selection == "caller":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "alpha")
    platform.next_end_status.append(403)
    assert runner.invoke(app, args).exit_code == 1
    assert not any(row.get("done") for _, row in state.leads(root, WORKFLOW))
    assert runner.invoke(app, args).exit_code == 0
    assert platform.ends[-1] == {**state.RUN_ENDED, "run": "team"}
    assert platform.runs["default", "team"]["ended"]
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team")
    before = len(platform.batches)
    if resume:
        upload(_codex_event(codex, sid, "SessionStart", source="resume"), cli="codex")
    with codex.open("a") as stream:
        stream.write(_codex_user("late"))
    upload(_codex_event(codex, sid, "UserPromptSubmit", prompt="late"), cli="codex")
    upload(_codex_event(codex, sid, "Stop"), cli="codex")
    assert not any(b["reopen"] for b in platform.batches[before:])
    assert platform.runs["default", "team"]["ended"]
    assert [s["message"] for b in platform.batches[before:] for s in b["steps"]] == [
        "late"
    ]
    assert {
        (row["lane"], row["cli"]): bool(row.get("done"))
        for _, row in state.leads(root, WORKFLOW)
    } == {
        ("default", "claude-code"): True,
        ("default", "codex"): True,
        ("other", "codex"): False,
    }
    ends = len(platform.ends)
    assert runner.invoke(app, args).exit_code == 0
    assert len(platform.ends) == ends


def test_plain_done_after_upgrade(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ending the only old run leaves the next job as the sole open run."""
    monkeypatch.setattr(time, "time", lambda: 100.0)
    from ge_cli._workflow_upload import upload

    root, platform = env
    legacy, record = _legacy_session(env)
    runner = CliRunner()
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert platform.ends == [{**state.RUN_ENDED, "run": "old", "lane": "builder"}]
    path = _claude_log(root, "new")
    path.write_text(_line("user", "next job"))
    upload(_event(path, "Stop"))
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert platform.ends == [
        {**state.RUN_ENDED, "run": "old", "lane": "builder"},
        {**state.RUN_ENDED, "run": "new"},
    ]
    assert json.loads(legacy.read_text()) == dict(record, ended=True, done_at=100.0)


@pytest.mark.parametrize("status", [200, 403, 404, 500, None])
def test_legacy_end_holds_send_lock(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    """Hold the old sender lock through the request and change the row on 200 only."""
    monkeypatch.setattr(time, "time", lambda: 100.0)
    import fcntl

    _, platform = env
    path, record = _legacy_session(env)
    folder = path.with_suffix("")
    folder.mkdir()
    serve = platform.handle
    observed = []

    def during_end(request: httpx.Request) -> httpx.Response:
        """Observe the checkpoint as another sender while the end is in flight."""
        with (folder / "send").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                observed.append(json.loads(path.read_text()))
        if status is None:
            raise httpx.ReadError("lost response")
        platform.next_end_status.append(status)
        monkeypatch.setattr(time, "time", lambda: 105.0)
        return serve(request)

    monkeypatch.setattr(platform, "handle", during_end)
    result = CliRunner().invoke(app, ["workflow", "done"])
    assert result.exit_code == (0 if status in (200, 404) else 1), result.output
    assert observed == [record]
    assert json.loads(path.read_text()) == (
        dict(record, ended=True, done_at=100.0) if status == 200 else record
    )
    with (folder / "send").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_before_lead_files(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore closed, child and unsent rows when listing old open sessions."""
    monkeypatch.setattr(time, "time", lambda: 100.0)
    root, platform = env
    path, record = _legacy_session(env)
    sid = record["session"]
    excluded: list[tuple[str, dict[str, Any]]] = [
        ("finished", {"ended": True}),
        ("child", {"parent_session": sid}),
        ("unsent", {"last_sent_at": None, "last_batch": 0}),
    ]
    for name, overrides in excluded:
        other = state.digest(WORKFLOW, "builder", name, "claude-code", name)
        state.write_state(
            path.with_name(other + ".json"),
            dict(record, run=name, session=name, **overrides),
        )
    res = CliRunner().invoke(app, ["workflow", "done"])
    assert res.exit_code == 0, res.output
    assert platform.ends == [{**state.RUN_ENDED, "run": sid, "lane": "builder"}]
    assert not state.leads(root, WORKFLOW)
    assert json.loads(path.read_text()) == dict(record, ended=True, done_at=100.0)
    for name in ("another", "third"):
        other = state.digest(WORKFLOW, "builder", name, "claude-code", name)
        state.write_state(
            path.with_name(other + ".json"), dict(record, run=name, session=name)
        )
    res = CliRunner().invoke(app, ["workflow", "done"])
    assert res.exit_code == 1
    assert "another" in res.output and "third" in res.output and "old" not in res.output
    assert len(platform.ends) == 1


def test_unknown_conversation_lists_leads(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A current conversation without a known root cannot select a run by itself."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    lead = _ag_log(root, "parent")
    lead.write_text(_ag_rec("USER_INPUT", "one", 290))
    upload(_ag_event(lead, "parent", "PostInvocation"), cli="antigravity")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "unknown")
    result = CliRunner().invoke(app, ["workflow", "done", "--cli", "antigravity"])
    assert result.exit_code == 1
    assert "parent" in result.output
    assert not platform.ends
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "parent")
    assert (
        CliRunner().invoke(app, ["workflow", "done", "--cli", "antigravity"]).exit_code
        == 0
    )
    assert platform.ends == [{**state.RUN_ENDED, "run": "parent"}]


def test_previous_antigravity_child_discovered_late(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child discovered after its run closes cannot end the new job."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    lead, child = _ag_log(root, "lead"), _ag_log(root, "child")
    lead.write_text(_ag_rec("USER_INPUT", "first", 290))
    upload(_ag_event(lead, "lead", "PostInvocation"), cli="antigravity")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with lead.open("a") as f:
        f.write(_ag_rec("USER_INPUT", "two", 300))
    upload(_ag_event(lead, "lead", "PostInvocation"), cli="antigravity")
    child.write_text(_ag_rec("USER_INPUT", "late", 295))
    upload(
        _ag_event(child, "child", "Stop", root_id="lead", fullyIdle=True),
        cli="antigravity",
    )
    assert [b["run"] for b in platform.batches if b["session"] == "child"] == ["lead"]
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "child")
    assert (
        CliRunner().invoke(app, ["workflow", "done", "--cli", "antigravity"]).exit_code
        == 1
    )
    assert platform.ends == [{**state.RUN_ENDED, "run": "lead"}]


@pytest.mark.parametrize("seen_before_cut", [False, True])
def test_first_child_upload_after_lead_end(
    env: tuple[Path, _FakePlatform], seen_before_cut: bool
) -> None:
    """A delayed child log uses its start time, with first sighting breaking a tie."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root, "lead")
    path.write_text(_codex_user("first", _iso_at(100)))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    child = _codex_child_log(root, sid, "child")
    header = json.loads(child.read_text())
    header["timestamp"] = _iso_at(300 if seen_before_cut else 200)
    child.unlink()
    if seen_before_cut:
        upload(_codex_event(child, sid, "SubagentStart", agent_id="child"), cli="codex")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as f:
        f.write(_codex_user("second", _iso_at(300)))
    upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    upload(_codex_event(path, sid, "SessionEnd"), cli="codex")
    child.write_text(json.dumps(header) + "\n" + _codex_user("late", _iso_at(301)))
    stop = _codex_event(
        path, sid, "SubagentStop", agent_id="child", agent_transcript_path=str(child)
    )
    upload(stop, cli="codex")
    upload(stop, cli="codex")
    assert [
        (b["run"], b["reopen"], s["message"])
        for b in platform.batches
        if b["session"] == "child"
        for s in b["steps"]
    ] == [("lead", False, "late")]
    assert platform.runs["default", sid]["ended"]
    assert platform.runs["default", sid + "-2"]["ended"]


def test_late_bytes_after_lead_end(env: tuple[Path, _FakePlatform]) -> None:
    """A child of Run 1 can finish after Run 2's lead closes."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root, "lead")
    path.write_text(_codex_user("first"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")
    child = _codex_child_log(root, sid, "child")
    with child.open("a") as f:
        f.write(_codex_user("request"))
    upload(_codex_event(child, sid, "SubagentStart", agent_id="child"), cli="codex")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as f:
        f.write(_codex_user("second"))
    upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
    upload(_codex_event(path, sid, "SessionEnd"), cli="codex")
    with child.open("a") as f:
        f.write(_codex_assistant("late answer"))
    stop = _codex_event(
        path, sid, "SubagentStop", agent_id="child", agent_transcript_path=str(child)
    )
    upload(stop, cli="codex")
    upload(stop, cli="codex")
    assert [
        (b["run"], s["message"], b["reopen"])
        for b in platform.batches
        if b["session"] == "child"
        for s in b["steps"]
    ] == [(sid, "request", False), (sid, "late answer", False)]
    assert platform.runs["default", sid]["ended"]
    assert platform.runs["default", sid + "-2"]["ended"]


@pytest.mark.parametrize("rotate, retry", [(False, False), (True, False), (True, True)])
def test_child_first_batch_finishes_saved_end(
    env: tuple[Path, _FakePlatform],
    monkeypatch: pytest.MonkeyPatch,
    rotate: bool,
    retry: bool,
) -> None:
    """A child alone can create the run before or after the lead changes jobs."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path, sid = _codex_log(root, "lead")
    monkeypatch.setattr(time, "time", lambda: 130.0)
    monkeypatch.setattr(
        state, "off_periods", lambda project: TracingPeriods((100.0, 110.0))
    )

    def started(at: int) -> str:
        """Give Codex a dated turn opening after the tracing switch."""
        return (
            json.dumps(
                dict(
                    type="event_msg",
                    timestamp=_iso_at(at),
                    payload={"type": "task_started"},
                )
            )
            + "\n"
        )

    path.write_text(started(115))
    opening = _codex_event(path, sid, "UserPromptSubmit")
    child = _codex_child_log(root, sid, "child")
    with child.open("a") as f:
        f.write(
            started(119)
            + _codex_user("request", _iso_at(120))
            + _codex_assistant("reply", ts=_iso_at(121))
        )
    event = _codex_event(child, sid, "PostToolUse", agent_id="child")
    with monkeypatch.context() as lane:
        lane.setenv("SE_WORKFLOW_LANE", "other")
        upload(opening, cli="codex")
        upload(event, cli="codex")
    assert platform.runs["other", sid]["ended"] is False
    upload(opening, cli="codex")
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(event, cli="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    monkeypatch.setenv("SE_WORKFLOW_LANE", "default")
    result = CliRunner().invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert ("default", sid) not in platform.runs
    if retry:
        platform.next_end_status.append(500)
    if rotate:
        path.write_text(started(115) + started(139) + _codex_user("next", _iso_at(140)))
        upload(_codex_event(path, sid, "UserPromptSubmit"), cli="codex")
        assert ("default", sid + "-2") in platform.runs
    else:
        upload(event, cli="codex")
    assert {b["session"] for b in platform.batches if b["run"] == sid} == {"child"}
    if retry:
        leads = {
            row["run"]: row
            for _, row in state.sessions(root, WORKFLOW)
            if row["session"] == sid and not row.get("lane")
        }
        assert not leads[sid + "-2"].get("last_error")
        assert leads[sid].get("last_error", {}).get("status") == 500
        assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
        assert platform.runs["default", sid + "-2"]["ended"]
        assert not platform.runs["default", sid]["ended"]
        upload(event, cli="codex")
    assert platform.runs["default", sid]["ended"]
    upload(event, cli="codex")
    assert [e["run"] for e in platform.ends if "session" not in e] == (
        [sid, sid, sid + "-2", sid] if retry else [sid, sid]
    )
    assert not platform.runs["other", sid]["ended"]


def test_undated_sidecar_seen_before_cut(env: tuple[Path, _FakePlatform]) -> None:
    """Unlinked Claude files keep the run of first discovery without any hook."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root, "lead")
    folder = path.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    path.write_text(_line("user", "first"))
    (folder / "agent-early.jsonl").write_text(_line("user", "early", timestamp=None))
    upload(_event(path, "Stop"))
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as f:
        f.write(_line("user", "second"))
    upload(_event(path, "UserPromptSubmit"))
    (folder / "agent-late.jsonl").write_text(_line("user", "late", timestamp=None))
    upload(_event(path, "SessionEnd"))
    assert {
        b["session"]: b["run"] for b in platform.batches if b["session"] != "lead"
    } == {"early": "lead", "late": "lead-2"}


def test_missing_mixed_run_keeps_legacy_checkpoint(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lead with stored batches can finish on 404 without marking an old peer."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    legacy, record = _legacy_session(env, sid="peer")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "builder")
    path = _claude_log(root, "old")
    path.write_text(_line("user", "first"))
    upload(_event(path, "Stop"))
    platform.next_end_status.append(404)
    result = CliRunner().invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "old", "lane": "builder"}]
    assert state.leads(root, WORKFLOW)[0][1]["done"]
    assert json.loads(legacy.read_text()) == record


def test_mixed_upgrade_candidates(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old open session participates in ambiguity even beside a new lead."""
    monkeypatch.setattr(time, "time", lambda: 100.0)
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root, "new")
    path.write_text(_line("user", "first"))
    upload(_event(path, "Stop"))
    legacy, record = _legacy_session(env)
    runner = CliRunner()
    res = runner.invoke(app, ["workflow", "done"])
    assert res.exit_code == 1 and "old" in res.output and "new" in res.output
    assert not platform.ends
    monkeypatch.setenv("SE_WORKFLOW_LANE", "builder")
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert platform.ends == [{**state.RUN_ENDED, "run": "old", "lane": "builder"}]
    assert json.loads(legacy.read_text()) == dict(record, ended=True, done_at=100.0)
    monkeypatch.delenv("SE_WORKFLOW_LANE")
    peer = legacy.with_name(
        state.digest(WORKFLOW, "default", "new", "claude-code", "peer") + ".json"
    )
    shared = dict(record, run="new", lane="default", session="peer")
    state.write_state(peer, shared)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert platform.ends[-1] == {**state.RUN_ENDED, "run": "new"}
    assert json.loads(peer.read_text()) == dict(shared, ended=True, done_at=100.0)
    with path.open("a") as f:
        f.write(_line("user", "second"))
    upload(_event(path, "UserPromptSubmit"))
    current = (
        state.home()
        / "sessions"
        / (state.digest(WORKFLOW, "default", "new", "claude-code", "new") + ".json")
    )
    row = json.loads(current.read_text())
    row.pop("start_offset")
    state.write_state(current, row)
    assert runner.invoke(app, ["workflow", "done"]).exit_code == 0
    assert platform.ends[-1] == {**state.RUN_ENDED, "run": "new-2"}


def test_child_first_batch_before_later_failure(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later failed child cannot prevent the recovered child from ending the run."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    sid = "lead"
    first = _codex_child_log(root, sid, "first")
    second = _codex_child_log(root, sid, "second")
    for child in (first, second):
        with child.open("a") as f:
            f.write(_codex_user("question") + _codex_assistant("answer"))
    platform.next_batch_status.append(httpx.ConnectError("offline"))
    upload(_codex_event(first, sid, "PostToolUse", agent_id="first"), cli="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    platform.next_batch_status.extend([200, httpx.ConnectError("offline")])
    upload(_codex_event(second, sid, "PostToolUse", agent_id="second"), cli="codex")
    assert platform.runs["default", sid]["ended"]
    assert platform.ends == [
        {**state.RUN_ENDED, "run": sid},
        {**state.RUN_ENDED, "run": sid},
    ]


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "open"])
@pytest.mark.parametrize("cli", ["claude-code", "codex", "pi"])
def test_late_session_keeps_an_ended_named_run_closed(
    env: tuple[Path, _FakePlatform],
    monkeypatch: pytest.MonkeyPatch,
    cli: str,
    ended: bool,
) -> None:
    """A session first seen after `done` adds all its turns without reopening."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team")
    first = _claude_log(root)
    first.write_text(
        _line("user", "one") + _assistant("m1", [{"type": "text", "text": "a1"}])
    )
    upload(_event(first, "Stop"))
    if ended:
        assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0

    def turn(n: int) -> str:
        """One prompt and its reply in the late session's own log shape."""
        ask, answer = f"ask {n}", f"answer {n}"
        if cli == "codex":
            return _codex_user(ask) + _codex_assistant(answer)
        if cli == "pi":
            now = time.time()
            return _pi_msg("user", ask, now) + _pi_msg("assistant", answer, now)
        text = [{"type": "text", "text": answer}]
        return _line("user", ask) + _assistant(f"late-{n}", text)

    if cli == "pi":
        path, sid = _pi_log(root, "late"), "late"
        path.write_text(_pi_rec("session", time.time(), id=sid) + turn(1))
        # Pi's startup counts as a resume when its file already exists.
        hooks = [("session_start", "startup"), ("turn_end", None)]
        for kind, reason in hooks:
            upload(_pi_event(path, sid, kind, reason), cli=cli)
        later = [_pi_event(path, sid, "turn_end")]
    else:
        path, sid = _codex_log(root) if cli == "codex" else (_claude_log(root), "")
        sid = sid or path.stem
        path.write_text(turn(1))
        for kind in ("Stop", "SessionEnd"):
            upload(_codex_event(path, sid, kind), cli=cli)
        upload(_codex_event(path, sid, "SessionStart", source="resume"), cli=cli)
        later = [_codex_event(path, sid, k) for k in ("UserPromptSubmit", "Stop")]
    with path.open("a") as log:
        log.write(turn(2))
    for event in later:
        upload(event, cli=cli)

    late = [b for b in platform.batches if b["session"] == sid]
    assert [s["message"] for b in late for s in b["steps"]] == [
        "ask 1",
        "answer 1",
        "ask 2",
        "answer 2",
    ]
    assert list(platform.runs) == [("default", "team")]
    assert platform.runs[("default", "team")]["ended"] is ended
    # Until `done`, a resumed session still reopens the run as before.
    assert any(b["reopen"] for b in late) is not ended


def test_ended_codex_parent_still_vouches_for_a_later_grandchild(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its saved turns show the grandchild is public, and it sends nothing more."""
    from ge_cli._workflow_upload import upload
    from ge_cli_core.claude_code_projection import TracingPeriods

    root, platform = env
    switched = time.time() - 60
    periods = TracingPeriods((switched, switched + 5))
    monkeypatch.setattr(state, "off_periods", lambda _project: periods)
    path, sid = _codex_log(root, "lead")
    path.write_text(_codex_started() + _codex_user("ask") + _codex_assistant("spawn"))
    upload(_codex_event(path, sid, "Stop"), cli="codex")

    parent = _codex_child_log(root, sid, "parent")
    grand = _codex_child_log(root, "parent", "grand")
    for log, name in ((parent, "child"), (grand, "grand")):
        with log.open("a") as handle:
            handle.write(
                _codex_started()
                + _codex_user(f"{name} ask")
                + _codex_assistant(f"{name} answer")
            )
    stop = _codex_event(
        path,
        sid,
        "SubagentStop",
        agent_id="parent",
        agent_transcript_path=str(parent),
    )
    upload(stop, cli="codex")
    assert [e.get("session") for e in platform.ends] == ["parent"]
    before = [b for b in platform.batches if b["session"] == "parent"]
    assert before

    upload(_codex_event(grand, sid, "SubagentStart", agent_id="grand"), cli="codex")
    assert [
        s["message"]
        for b in platform.batches
        if b["session"] == "grand"
        for s in b["steps"]
    ] == ["grand ask", "grand answer"]
    assert [b for b in platform.batches if b["session"] == "parent"] == before
    assert [e.get("session") for e in platform.ends] == ["parent"]


def test_session_end_retries_an_earlier_runs_saved_end(
    env: tuple[Path, _FakePlatform], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 503 on run 1's saved end is retried though run 2 ended in the same send."""
    from ge_cli._workflow_upload import upload

    root, platform = env
    path = _claude_log(root)
    path.write_text(
        _line("user", "one") + _assistant("m1", [{"type": "text", "text": "a"}])
    )
    upload(_event(path, "UserPromptSubmit", prompt="one"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", path.stem)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    with path.open("a") as handle:
        handle.write(
            _line("user", "two") + _assistant("m2", [{"type": "text", "text": "b"}])
        )
    upload(_event(path, "UserPromptSubmit", prompt="two"))

    # The record `done` leaves when run 1 has no batch until after the cut.
    [(meta_path, meta)] = state.leads(root, WORKFLOW)
    state.write_state(meta_path, {**meta, "end_pending": [path.stem]})
    platform.ends.clear()
    platform.next_end_status = [503]
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    upload(_event(path, "SessionEnd"))
    assert [end["run"] for end in platform.ends] == [
        path.stem,
        f"{path.stem}-2",
        path.stem,
    ]
    assert sleeps == [1, 1]
    assert state.leads(root, WORKFLOW)[0][1]["end_pending"] == []
