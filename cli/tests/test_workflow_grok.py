"""Grok terminal sessions reach their workflow live, from made-up logs and hooks."""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _entry, _push
from ge_cli import _workflow_state as state
from ge_cli.main import app
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
OTHER = "87654321-4321-4321-8321-cba987654321"
KEY = "mapped-workflow-fixture-key"
SID = "66749dd3-84e3-4016-aa8f-c48cfe8ab500"
OTHER_SID = "bb5c187c-ca0b-482f-8144-6909d0e43ad1"


class Grok:
    """A scratch Grok home whose transcripts and hooks match grok 2.0.25 shapes."""

    def __init__(self, home: Path) -> None:
        """Use *home* as GROK_HOME."""
        self.home = home
        self.lines: dict[Path, list[bytes]] = {}
        self.now = 1_766_400_000.0

    def file(self, sid: str = SID, slug: str = "scratch-proj") -> Path:
        """The transcript path grok 2.0.25 uses for *sid*."""
        return (
            self.home
            / "agent-host"
            / "projects"
            / slug
            / "agent-transcripts"
            / sid
            / f"{sid}.jsonl"
        )

    def _flush_file(self, path: Path) -> None:
        """Write the current record list to *path*."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"".join(self.lines[path]))

    def user(self, path: Path, text: str) -> None:
        """Append one user record."""
        rec = {"role": "user", "message": {"content": [{"type": "text", "text": text}]}}
        self.lines.setdefault(path, []).append(json.dumps(rec).encode() + b"\n")
        self._flush_file(path)

    def assistant(self, path: Path, *blocks: dict[str, Any]) -> None:
        """Append one assistant record."""
        rec = {"role": "assistant", "message": {"content": list(blocks)}}
        self.lines.setdefault(path, []).append(json.dumps(rec).encode() + b"\n")
        self._flush_file(path)

    def rewrite_last(self, path: Path, *blocks: dict[str, Any]) -> None:
        """Rewrite the last assistant record in place, as grok 2.0.25 does."""
        rec = {"role": "assistant", "message": {"content": list(blocks)}}
        self.lines[path][-1] = json.dumps(rec).encode() + b"\n"
        self._flush_file(path)

    def hook(
        self,
        event_name: str,
        path: Path | None,
        *,
        sid: str = SID,
        ts: float | None = None,
        pos: int | None = None,
        **extra: Any,
    ) -> None:
        """Deliver one Grok hook payload with both camelCase and snake_case keys."""
        from ge_cli._workflow_upload import upload

        if ts is None:
            self.now += 1.0
            ts = self.now
        stamp = datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")
        pascal = "".join(part.capitalize() for part in event_name.split("_"))
        event: dict[str, Any] = {
            "hookEventName": event_name,
            "hook_event_name": pascal,
            "sessionId": sid,
            "session_id": sid,
            "timestamp": stamp,
            "cwd": str(Path.cwd()),
            "workspaceRoot": str(Path.cwd()),
            "permissionMode": "bypassPermissions",
            "permission_mode": "bypassPermissions",
            **extra,
        }
        if path is not None:
            event["transcriptPath"] = str(path)
            event["transcript_path"] = str(path)
        upload(event, cli="grok", pos=pos)


def _text(value: str) -> dict[str, Any]:
    """One text block."""
    return {"type": "text", "text": value}


def _call(call_id: str, name: str, **args: Any) -> dict[str, Any]:
    """One tool_use block."""
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def _result_files(
    project: Path, workflow: str = WORKFLOW, kind: str = "results"
) -> list[Path]:
    """Every pending Grok *kind* file on disk for *project* and *workflow*."""
    found: list[Path] = []
    for session_path, _ in state.sessions(project, workflow):
        folder = session_path.with_suffix("") / kind
        if folder.is_dir():
            found.extend(sorted(folder.glob("*.json")))
    return found


def _answer_check(
    monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, Any]
) -> None:
    """Stand in for the server that `connect` asks about the workflow and its key."""

    def answer(request: httpx.Request) -> httpx.Response:
        """Reply to the workflow verification check."""
        assert (request.method, request.url.path) == (
            "GET",
            f"/api/workflows/{WORKFLOW}",
        )
        return httpx.Response(status, json=body)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )


@pytest.fixture
def grok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Grok:
    """Connect a scratch project and give it an isolated GROK_HOME."""
    project = tmp_path / "project"
    (project / ".se").mkdir(parents=True)
    (project / ".se" / "workflow.json").write_text(
        json.dumps({"workflow_id": WORKFLOW})
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    for name in (
        *PROVIDER_CREDENTIAL_ENV_NAMES,
        "SE_WORKFLOW_ID",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
    for workflow in (WORKFLOW, OTHER):
        key = state.key_path(workflow)
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text(KEY)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    _answer_check(monkeypatch, 200, {"workflow_id": WORKFLOW, "name": "Research"})
    return Grok(tmp_path / "grok")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture requests behind a stand-in server enforcing contiguous step ids."""
    requests: list[tuple[str, dict[str, Any]]] = []
    counts: dict[tuple[str, str], int] = {}

    def accept(request: httpx.Request) -> httpx.Response:
        """Accept batches and ends as the platform does."""
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        requests.append((route, body))
        if route == "end":
            return httpx.Response(200, json={"run_id": str(uuid4()), "ended_at": "now"})
        session = (body["run"], body["session"])
        for step in body["steps"]:
            assert step["step_id"] == counts.get(session, 0) + 1
            counts[session] = step["step_id"]
        return httpx.Response(
            200,
            json=dict(
                stored=True,
                last_batch=body["batch"],
                last_step_id=counts.get(session, 0),
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    return requests


def _steps(sent: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Every step sent across all batches."""
    return [
        step for route, body in sent if route == "batches" for step in body["steps"]
    ]


def test_live_turn_rewrites_masks_results_on_disk_and_deletes_after_confirm(
    grok: Grok, sent: list[Any]
) -> None:
    """Earlier rounds send mid-turn once followed and answered; results stay masked
    and private until server-confirmed, then are deleted."""
    path = grok.file()
    grok.hook("session_start", None, source="new")
    grok.hook("user_prompt_submit", None, prompt="check repo")

    grok.user(path, "check repo")
    grok.assistant(path, _call("c1", "Read", path="a.txt"))
    grok.hook("pre_tool_use", path, toolName="read_file", toolUseId="c1")
    # Prompt goes out right away; assistant line 2 stays held.
    assert [s["message"] for s in _steps(sent)] == ["check repo"]
    assert "total_tokens" not in sent[0][1]

    # c2's PostToolUse arrives BEFORE c2 appears in the rewritten transcript.
    grok.hook(
        "post_tool_use",
        path,
        toolName="run_terminal_command",
        toolUseId="c2",
        toolResult={
            "type": "Bash",
            "output": list(f"secret {KEY}\n".encode()),
            "output_for_prompt": f'{{"output":"secret {KEY}\\n","exitCode":0}}',
            "exit_code": 0,
        },
        toolResultTruncated=False,
    )
    saved_results = _result_files(Path.cwd())
    assert len(saved_results) == 1
    assert saved_results[0].stat().st_mode & 0o777 == 0o600
    assert KEY not in saved_results[0].read_text()

    # Transcript rewrites line 2 in place with text + c1 + c2; c1 finishes.
    grok.rewrite_last(
        path,
        _text("round 1"),
        _call("c1", "Read", path="a.txt"),
        _call("c2", "Shell", command="echo hi"),
    )
    grok.hook(
        "post_tool_use",
        path,
        toolName="read_file",
        toolUseId="c1",
        toolResult={"type": "ReadFile", "FileContent": {"content": "1\u2192hello\n"}},
        toolResultTruncated=False,
    )
    assert len(_steps(sent)) == 1
    assert len(_result_files(Path.cwd())) == 2

    # Round 2 starts (line 3 appended): line 2 is now frozen and both calls answered,
    # so round 1 sends live mid-turn and its two result files are deleted.
    grok.assistant(path, _call("c3", "Shell", command="big"))
    grok.hook("pre_tool_use", path, toolName="run_terminal_command", toolUseId="c3")
    assert [s["message"] for s in _steps(sent)] == ["check repo", "round 1"]
    assert _steps(sent)[1]["observation"]["results"][0] == {
        "source_call_id": "c1",
        "content": "1\u2192hello\n",
    }
    assert _steps(sent)[1]["observation"]["results"][1]["source_call_id"] == "c2"
    assert KEY not in _steps(sent)[1]["observation"]["results"][1]["content"]
    assert _result_files(Path.cwd()) == []

    # Large 50,000-char string with toolResultTruncated=True stays whole, no cut label.
    big = "STARTMARK" + ("Q" * 50_000) + "ENDMARK"
    grok.rewrite_last(path, _text("round 2"), _call("c3", "Shell", command="big"))
    grok.hook(
        "post_tool_use",
        path,
        toolName="run_terminal_command",
        toolUseId="c3",
        toolResult=big,
        toolResultTruncated=True,
    )
    assert len(_result_files(Path.cwd())) == 1

    # Turn ends on stop(end_turn); round 2 + final text go out, c3 result deleted.
    grok.assistant(path, _text("done"))
    grok.hook("stop", path, reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == [
        "check repo",
        "round 1",
        "round 2",
        "done",
    ]
    obs_c3 = _steps(sent)[2]["observation"]["results"][0]
    assert obs_c3 == {"source_call_id": "c3", "content": big}
    assert _result_files(Path.cwd()) == []

    # Normal exit fires session_end and stop(shutdown); run ends once.
    grok.hook("session_end", path, reason="shutdown")
    grok.hook("stop", path, reason="shutdown")
    assert [body for route, body in sent if route == "end"] == [{"run": SID}]


def test_post_tool_use_failure_joins_error_flag_and_leftover_results_delete_on_end(
    grok: Grok, sent: list[Any]
) -> None:
    """Failed tool hooks record error text; any unjoined result is deleted on end."""
    path = grok.file()
    grok.user(path, "try mcp")
    grok.assistant(path, _text("calling"), _call("c1", "mcp_tool"))
    grok.hook(
        "post_tool_use_failure",
        path,
        toolName="mcp_tool",
        toolUseId="c1",
        error=f"mcp failed with {KEY}",
    )
    # An orphan result whose call never appeared in the transcript.
    grok.hook(
        "post_tool_use",
        path,
        toolName="Shell",
        toolUseId="orphan-call",
        toolResult="stray output",
    )
    grok.hook("stop", path, reason="end_turn")
    obs = _steps(sent)[1]["observation"]["results"][0]
    assert obs["source_call_id"] == "c1"
    assert obs["extra"] == {"tool_result_is_error": True}
    assert KEY not in obs["content"]
    # Orphan stays until session end is confirmed; a failed end keeps it on disk.
    assert len(_result_files(Path.cwd())) == 1
    grok.hook("session_end", path, reason="shutdown")
    assert _result_files(Path.cwd()) == []


def test_failed_session_end_keeps_leftover_results_until_confirmed(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 503 on end keeps leftover result files until a later end succeeds."""
    path = grok.file()
    grok.user(path, "hi")
    grok.assistant(path, _text("ok"))
    end_status = 503

    def handler(request: httpx.Request) -> httpx.Response:
        """Accept batches; answer end with *end_status*."""
        body = json.loads(request.content)
        if request.url.path.split("/")[-1] == "end":
            return httpx.Response(
                end_status, json={"run_id": str(uuid4()), "ended_at": "now"}
            )
        return httpx.Response(
            200,
            json=dict(
                stored=True,
                last_batch=body["batch"],
                last_step_id=body["steps"][-1]["step_id"],
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    grok.hook(
        "post_tool_use", path, toolName="Shell", toolUseId="orphan", toolResult="x"
    )
    grok.hook("stop", path, reason="end_turn")
    assert len(_result_files(Path.cwd())) == 1
    grok.hook("session_end", path, reason="shutdown")
    assert len(_result_files(Path.cwd())) == 1
    end_status = 200
    grok.hook("session_end", path, reason="shutdown")
    assert _result_files(Path.cwd()) == []


def test_lost_reply_and_413_split_keep_unconfirmed_results_until_confirmed(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lost replies and 413 splits retain unconfirmed result files until accepted."""
    path = grok.file()
    grok.user(path, "two calls")
    grok.assistant(path, _text("step a"), _call("ca", "Shell"))
    grok.assistant(path, _text("step b"), _call("cb", "Shell"))

    mode = "down"
    accepted_batches: list[dict[str, Any]] = []
    mid_split_counts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail down, split batches >1 with 413, and record mid-split disk state."""
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        if route == "end":
            return httpx.Response(200, json={"run_id": str(uuid4()), "ended_at": "now"})
        if mode == "down":
            return httpx.Response(503)
        if len(body["steps"]) > 1:
            return httpx.Response(413)
        mid_split_counts.append(len(_result_files(Path.cwd())))
        accepted_batches.append(body)
        return httpx.Response(
            200,
            json=dict(
                stored=True,
                last_batch=body["batch"],
                last_step_id=body["steps"][-1]["step_id"],
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    grok.hook("post_tool_use", path, toolName="Shell", toolUseId="ca", toolResult="ra")
    grok.hook("post_tool_use", path, toolName="Shell", toolUseId="cb", toolResult="rb")
    # While server returns 503, both result files must stay on disk.
    grok.hook("stop", path, reason="end_turn")
    assert not accepted_batches
    assert len(_result_files(Path.cwd())) == 2

    # Once the server recovers, the three steps split into individual requests.
    mode = "split"
    grok.hook("stop", path, reason="end_turn")
    assert [b["steps"][0]["message"] for b in accepted_batches] == [
        "two calls",
        "step a",
        "step b",
    ]
    # Results stay on disk across split halves until the piece's byte cursor advances.
    assert mid_split_counts == [2, 2, 2]
    assert (
        accepted_batches[1]["steps"][0]["observation"]["results"][0]["content"] == "ra"
    )
    assert (
        accepted_batches[2]["steps"][0]["observation"]["results"][0]["content"] == "rb"
    )
    assert _result_files(Path.cwd()) == []


def test_resume_after_kill_mid_tool_flushes_once_at_next_stop(
    grok: Grok, sent: list[Any]
) -> None:
    """A killed session has no result or Stop until another turn after resume."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="first")
    grok.user(path, "first")
    grok.assistant(path, _text("reading"), _call("c1", "Read", path="a.txt"))
    grok.hook("pre_tool_use", path, toolName="read_file", toolUseId="c1")

    grok.hook("session_start", path, source="load")
    grok.hook("user_prompt_submit", path, prompt="second")
    grok.user(path, "second")
    grok.assistant(path, _text("retry"), _call("c2", "Read", path="a.txt"))
    grok.hook("pre_tool_use", path, toolName="read_file", toolUseId="c2")
    grok.hook(
        "post_tool_use", path, toolName="read_file", toolUseId="c2", toolResult="ok"
    )
    assert [step["message"] for step in _steps(sent)] == ["first"]
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    steps = _steps(sent)
    assert [(step["step_id"], step["message"]) for step in steps] == [
        (1, "first"),
        (2, "reading"),
        (3, "second"),
        (4, "retry"),
        (5, "reply"),
    ]
    assert steps[1]["observation"]["results"][0]["content"] == "[no output recorded]"
    assert steps[3]["observation"]["results"] == [
        {"source_call_id": "c2", "content": "ok"}
    ]


def test_resume_reopens_and_terminal_settings_apply(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """--continue (source=load) reopens; SE_WORKFLOW_* overrides apply on Grok."""
    monkeypatch.setenv("SE_WORKFLOW_ID", OTHER)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team-run")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "mac")
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "agent9")
    path = grok.file()
    grok.user(path, "first")
    grok.assistant(path, _text("one"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    assert sent[-1] == (
        "end",
        {"run": "team-run", "lane": "mac", "cli": "grok", "session": SID},
    )
    assert sent[0][1]["seat"] == "agent9"

    grok.hook("session_start", path, source="load")
    assert sent[-1][0] == "batches" and sent[-1][1]["reopen"] is True
    grok.user(path, "second")
    grok.assistant(path, _text("two"))
    grok.hook("stop", path, reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == ["first", "one", "second", "two"]
    assert sent[-1][1]["reopen"] is False


def test_off_period_saves_no_results_and_drops_private_turns(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Work done while off writes no result files and is dropped after reconnect."""
    path = grok.file()
    t = 1_766_400_000.0
    monkeypatch.setattr(time, "time", lambda: t)

    # Turn 1 while on.
    grok.hook("user_prompt_submit", None, prompt="public 1", ts=t)
    grok.user(path, "public 1")
    grok.assistant(path, _text("reply 1"))
    grok.hook("stop", path, reason="end_turn", ts=t + 1)
    assert [s["message"] for s in _steps(sent)] == ["public 1", "reply 1"]

    # Switch off at t+2; turn 2 runs while off with many tool hooks (still 1 entry).
    t = 1_766_400_002.0
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    grok.hook("user_prompt_submit", path, prompt="private prompt", ts=t + 1)
    grok.user(path, "private prompt")
    grok.assistant(path, _text("private call"), _call("cp", "Shell"))
    for i in range(10):
        grok.hook(
            "post_tool_use",
            path,
            toolName="Shell",
            toolUseId=f"cp-{i}",
            toolResult="private secret output",
            ts=t + 2 + i * 0.01,
        )
    assert _result_files(Path.cwd()) == []
    [(_, saved_off)] = state.sessions(Path.cwd(), WORKFLOW)
    assert len(saved_off["turns"]) == 2  # turn 1 anchor + 1 entry for turn 2
    grok.assistant(path, _text("private answer"))
    grok.hook("stop", path, reason="end_turn", ts=t + 3)
    assert len(_steps(sent)) == 2

    # Switch back on at t+5; turn 3 runs while on.
    t = 1_766_400_007.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass
    grok.hook("user_prompt_submit", path, prompt="public 2", ts=t + 1)
    grok.user(path, "public 2")
    grok.assistant(path, _text("reply 2"))
    grok.hook("stop", path, reason="end_turn", ts=t + 2)
    assert [s["message"] for s in _steps(sent)] == [
        "public 1",
        "reply 1",
        "public 2",
        "reply 2",
    ]
    assert "private" not in json.dumps(sent)


def test_session_end_wait_delivers_end_even_when_next_lock_is_held(
    grok: Grok, sent: list[Any]
) -> None:
    """SessionEnd with wait=True waits on send lock even when next is held."""
    import fcntl

    from ge_cli._workflow_upload import upload

    path = grok.file()
    grok.user(path, "hello")
    grok.assistant(path, _text("hi"))
    grok.hook("stop", path, reason="end_turn")
    [(session_path, _)] = state.sessions(Path.cwd(), WORKFLOW)
    next_lock = session_path.with_suffix("") / "next"
    with next_lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Simulates concurrent Stop(shutdown) holding `next` while SessionEnd runs.
        upload(
            {
                "hookEventName": "session_end",
                "hook_event_name": "SessionEnd",
                "sessionId": SID,
                "session_id": SID,
                "transcriptPath": str(path),
                "reason": "shutdown",
            },
            cli="grok",
            wait=True,
        )
    assert sent[-1] == ("end", {"run": SID})


def test_first_prompt_without_path_coalesced_with_tool_hook_after_switch(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turn 1 prompt (no path) coalesced with PreToolUse sends after a switch."""
    import fcntl

    t = 1_766_400_000.0
    monkeypatch.setattr(time, "time", lambda: t)
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    t = 1_766_400_002.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    path = grok.file()
    # Coalesce Turn 1 UserPromptSubmit (no path) and PreToolUse (with path + lines):
    # hold `next` around the nested hook so it queues its wake and returns.
    injected = False

    def burst_sleep(_seconds: float) -> None:
        """During UserPromptSubmit's wait, Grok writes lines and fires PreToolUse."""
        nonlocal injected
        if injected:
            return
        injected = True
        grok.user(path, "first ask")
        grok.assistant(path, _call("c1", "Shell", command="echo hi"))
        sessions_dir = state.home() / "sessions"
        [folder] = [p for p in sessions_dir.iterdir() if p.is_dir()]
        with (folder / "next").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            grok.hook(
                "pre_tool_use",
                path,
                toolName="Shell",
                toolUseId="c1",
                ts=t + 2,
            )

    monkeypatch.setattr(time, "sleep", burst_sleep)
    grok.hook("user_prompt_submit", None, prompt="first ask", ts=t + 1)
    grok.assistant(path, _text("done"))
    grok.hook("stop", path, reason="end_turn", ts=t + 3)
    assert [s["message"] for s in _steps(sent)] == ["first ask", "", "done"]


def test_case1_queued_prompt_wake_before_stop_never_sends_after_off(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop closes only an open turn strictly earlier than its timestamp."""
    t = 1_766_400_000.0
    monkeypatch.setattr(time, "time", lambda: t)
    path = grok.file()
    grok.user(path, "one")
    grok.assistant(path, _text("ans one"))
    grok.hook("user_prompt_submit", None, prompt="one", ts=t + 10.0)
    grok.user(path, "two")
    # Deliver Turn 2 prompt (t+20.002) and Turn 1 Stop (t+20.0) out of order.
    grok.hook("user_prompt_submit", path, prompt="two", ts=t + 20.002)
    grok.hook("stop", path, reason="end_turn", ts=t + 20.0)
    t = 1_766_400_030.0
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    grok.assistant(path, _text("written after off"))
    t = 1_766_400_040.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass
    grok.hook("stop", path, reason="end_turn", ts=t + 5.0)
    assert "written after off" not in json.dumps(sent)
    assert "one" in json.dumps(sent)


def test_case2_queued_prompt_before_its_wake_is_held_then_sent(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With past switches, an unmarked queued user record waits until its wake."""
    t = 1_766_400_001.0
    monkeypatch.setattr(time, "time", lambda: t)
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    t = 1_766_400_002.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="one", ts=t + 8.0)
    grok.user(path, "one")
    grok.assistant(path, _text("ans one"))
    # Queued prompt u2 is already on disk when Turn 1 Stop flushes, before u2's hook.
    grok.user(path, "two")
    grok.hook("stop", path, reason="end_turn", ts=t + 18.0)
    assert [s["message"] for s in _steps(sent)] == ["one", "ans one"]

    # Now u2's prompt hook arrives and Turn 2 completes: u2 and its reply are sent.
    grok.hook("user_prompt_submit", path, prompt="two", ts=t + 19.0)
    grok.assistant(path, _text("ans two"))
    grok.hook("stop", path, reason="end_turn", ts=t + 20.0)
    assert [s["message"] for s in _steps(sent)] == [
        "one",
        "ans one",
        "two",
        "ans two",
    ]


def test_case3_split_batch_keeps_results_so_mid_turn_round2_still_sends_live(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a 413 split confirms r1 mid-turn, c1 stays so r2 still sends live."""
    path = grok.file()
    grok.user(path, "one")
    grok.assistant(path, _text("r1"), _call("c1", "Shell"))
    grok.assistant(path, _text("r2"), _call("c2", "Shell"))
    grok.assistant(path, _text("tail"))

    batches: list[dict[str, Any]] = []
    down = True

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail first hook so c1+c2 land together, then split 3 steps into 2 + 1."""
        body = json.loads(request.content)
        if down:
            return httpx.Response(503)
        if len(body["steps"]) > 2:
            return httpx.Response(413)
        batches.append(body)
        return httpx.Response(
            200,
            json=dict(
                stored=True,
                last_batch=body["batch"],
                last_step_id=body["steps"][-1]["step_id"],
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    grok.hook("post_tool_use", path, toolName="Shell", toolUseId="c1", toolResult="x")
    down = False
    # Retry with c1+c2 on disk (3 steps -> 413 splits u1+r1 then r2).
    grok.hook("post_tool_use", path, toolName="Shell", toolUseId="c2", toolResult="y")
    msgs = [s["message"] for b in batches for s in b["steps"]]
    assert msgs == ["one", "r1", "r2"]
    assert _result_files(Path.cwd()) == []


def test_case4_lost_reply_then_off_on_rebuilds_same_steps_and_sends_turn2(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost reply then off/on rebuilds Turn 1 identically and sends all of Turn 2."""
    t = 1_766_400_000.0
    monkeypatch.setattr(time, "time", lambda: t)
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="one", ts=t + 10.0)
    grok.user(path, "one")
    grok.assistant(path, _text("r1"), _call("c1", "Shell"))
    grok.assistant(path, _text("tail"))

    requests: list[dict[str, Any]] = []
    counts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Drop the first reply after recording it, then accept retries and Turn 2."""
        nonlocal counts
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            counts = body["steps"][-1]["step_id"]
            raise httpx.ReadError("lost")
        if body["batch"] == 1:
            return httpx.Response(
                200, json=dict(stored=False, last_batch=1, last_step_id=counts)
            )
        for st in body["steps"]:
            assert st["step_id"] == counts + 1
            counts = st["step_id"]
        return httpx.Response(
            200, json=dict(stored=True, last_batch=body["batch"], last_step_id=counts)
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    # Turn 1 is still open: PostToolUse sends u1 + r1, reply is lost.
    grok.hook(
        "post_tool_use",
        path,
        toolName="Shell",
        toolUseId="c1",
        toolResult="x",
        ts=t + 20.0,
    )
    assert len(requests) == 1
    assert [s["message"] for s in requests[0]["steps"]] == ["one", "r1"]
    # Off at t+30, Turn 1 Stop while off at t+35, on at t+40.
    t = 1_766_400_030.0
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    grok.hook("stop", path, reason="end_turn", ts=t + 5.0)
    t = 1_766_400_040.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    # Turn 2 runs while on: retry rebuilds Turn 1 identically, then sends Turn 2.
    grok.hook("user_prompt_submit", path, prompt="two", ts=t + 10.0)
    grok.user(path, "two")
    grok.assistant(path, _text("ans two"))
    grok.hook("stop", path, reason="end_turn", ts=t + 12.0)
    assert requests[0] == requests[1]
    turn2_msgs = [s["message"] for b in requests[2:] for s in b["steps"]]
    assert turn2_msgs == ["two", "ans two"]


def test_case5_rest_of_unmarked_turn_does_not_borrow_prior_turns_entry(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Turn 2 has no prompt entry, neither its user nor its later reply sends."""
    t = 1_766_400_001.0
    monkeypatch.setattr(time, "time", lambda: t)
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    t = 1_766_400_002.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="one", ts=t + 8.0)
    grok.user(path, "one")
    grok.assistant(path, _text("ans one"))
    grok.hook("stop", path, reason="end_turn", ts=t + 18.0)

    # Turn 2 has NO prompt hook: force consumes u2 privately; later a2 arrives.
    grok.user(path, "hidden prompt")
    grok.hook("session_end", path, reason="shutdown", ts=t + 25.0)
    grok.assistant(path, _text("hidden reply"))
    grok.hook("stop", path, reason="end_turn", ts=t + 26.0)
    assert [s["message"] for s in _steps(sent)] == ["one", "ans one"]
    assert "hidden" not in json.dumps(sent)


def test_non_tool_hook_does_not_build_scrubber_eagerly(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """UserPromptSubmit skips scrubber construction (no login read in record_hook)."""
    calls = 0
    real_load = _push.load_login

    def spy_load() -> _push.Login:
        """Count login reads."""
        nonlocal calls
        calls += 1
        return real_load()

    monkeypatch.setattr(_push, "load_login", spy_load)
    path = grok.file()
    grok.user(path, "hello")
    grok.assistant(path, _text("hi"))
    grok.hook("stop", path, reason="end_turn")
    # Only _enqueue loads the login once; record_hook does not load it for Stop.
    assert calls == 1


@pytest.mark.parametrize(
    "case", ["other home", "link", "wrong session", "parent folder"]
)
def test_only_confined_grok_transcript_is_read(
    grok: Grok, sent: list[Any], tmp_path: Path, case: str
) -> None:
    """Paths outside GROK_HOME, links, traversal, or other session ids send nothing."""
    real = grok.file(SID)
    other_file = Grok(tmp_path / "second").file(SID)
    if case == "other home":
        grok.user(other_file, "private")
        path = other_file
    elif case == "link":
        grok.user(other_file, "private")
        real.parent.mkdir(parents=True, exist_ok=True)
        real.symlink_to(other_file)
        path = real
    elif case == "wrong session":
        wrong = grok.file(OTHER_SID)
        grok.user(wrong, "private")
        path = wrong
    else:
        grok.user(real, "private")
        path = Path(
            f"{grok.home}/agent-host/projects/a/../scratch-proj/agent-transcripts/{SID}/{SID}.jsonl"
        )
    grok.hook("stop", path, reason="end_turn")
    assert not sent


def test_hook_detaches_in_own_session_from_both_start_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-turn hooks detach without waiting; --wait waits for the detached child."""
    calls: list[tuple[list[str], bool, bool]] = []

    class _FakeProc:
        """Record whether the launcher waited for the detached child."""

        def __init__(self, idx: int) -> None:
            """Bind to entry *idx* in *calls*."""
            self.idx = idx

        def wait(self) -> int:
            """Mark that wait() was called."""
            args, new_sess, _ = calls[self.idx]
            calls[self.idx] = (args, new_sess, True)
            return 0

    def fake_popen(args: list[str], **kw: Any) -> _FakeProc:
        """Capture argv and start_new_session."""
        calls.append((args, bool(kw.get("start_new_session")), False))
        return _FakeProc(len(calls) - 1)

    monkeypatch.setattr(_entry.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(_entry.time, "time", lambda: 7.5)
    for argv, waited in (
        (["workflow", "hook", "grok"], False),
        (["workflow", "hook", "grok", "--wait"], True),
        (["workflow", "hook", "grok", "--capture-pos"], False),
    ):
        calls.clear()
        monkeypatch.setattr(sys, "argv", ["se", *argv])
        _entry.main()
        assert CliRunner().invoke(app, argv).exit_code == 0
        expected = (
            [
                sys.executable,
                "-PE",
                "-m",
                "ge_cli._workflow_upload",
                "grok",
                *(["--wait"] if waited else []),
                "--at=7.5",
            ],
            True,
            waited,
        )
        assert calls == [expected, expected]


def _connect(*options: str) -> Any:
    """Connect the current project, supplying the key."""
    return CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW, *options], input=f"{KEY}\n"
    )


def test_connect_leaves_grok_alone_without_cli(grok: Grok) -> None:
    """Connecting without --cli changes nothing under GROK_HOME."""
    assert _connect().exit_code == 0
    assert not grok.home.exists()


def test_connect_writes_standardenvs_hooks_preserving_other_files_and_entries(
    grok: Grok, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--cli grok installs 9 hooks idempotently, preserves user hooks and symlinks."""
    install = tmp_path / "tools"
    _install(monkeypatch, install)
    hooks_dir = grok.home / "hooks"
    hooks_dir.mkdir(parents=True)
    other_file = hooks_dir / "user-guard.json"
    other_file.write_text('{"hooks":{"PreToolUse":[]}}\n')

    real = tmp_path / "dotfiles-se.json"
    theirs = {"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}
    real.write_text(json.dumps({"description": "keep", "hooks": {"Stop": [theirs]}}))
    real.chmod(0o640)
    target = hooks_dir / "standardenvs.json"
    target.symlink_to(real)

    res = _connect("--cli", "grok")
    assert res.exit_code == 0, res.output
    from ge_cli._workflow_cli import run_end_instruction

    assert "/hooks-trust" in res.output and "--trust" in res.output
    assert "AGENTS.md" in res.output
    assert "`se workflow done --cli grok`" in res.output
    assert run_end_instruction("grok") in res.output
    assert other_file.read_text() == '{"hooks":{"PreToolUse":[]}}\n'
    assert target.is_symlink()
    assert real.stat().st_mode & 0o777 == 0o640

    saved = json.loads(real.read_text())
    assert saved["description"] == "keep"
    assert saved["hooks"]["Stop"][0] == theirs
    expected_events = {
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Stop",
        "StopCancelled",
        "StopFailure",
        "SessionEnd",
    }
    assert set(saved["hooks"]) == expected_events
    from ge_cli import _workflow_cli

    ours = {ev: saved["hooks"][ev][-1]["hooks"][0] for ev in expected_events}
    command = _workflow_cli.hook_command("grok")
    captured = {"UserPromptSubmit", "Stop", "StopFailure", "StopCancelled"}
    plain_events = expected_events - {"SessionEnd"} - captured
    assert {ours[ev]["command"] for ev in plain_events} == {command}
    assert {ours[ev]["command"] for ev in captured} == {f"{command} --capture-pos"}
    assert ours["SessionEnd"]["command"] == f"{command} --wait"
    assert ours["SessionEnd"]["timeout"] == 10

    before = real.read_bytes()
    assert _connect("--cli", "grok").exit_code == 0
    assert real.read_bytes() == before


@pytest.mark.parametrize(
    "raw", ["{bad", "[]", '{"hooks": []}', '{"hooks": {"Stop": 1}}']
)
def test_connect_refuses_corrupt_grok_hooks_without_mutating_project(
    grok: Grok, raw: str
) -> None:
    """Corrupt standardenvs.json fails before changing workflow.json or key."""
    hooks_dir = grok.home / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "standardenvs.json").write_text(raw)
    key, project = state.key_path(WORKFLOW), Path(".se/workflow.json")
    key.write_text("old-key")
    project.write_text(json.dumps({"workflow_id": OTHER}))
    res = _connect("--cli", "grok")
    assert res.exit_code == 1
    assert "standardenvs.json" in res.output
    assert key.read_text() == "old-key"
    assert json.loads(project.read_text()) == {"workflow_id": OTHER}


def _install(monkeypatch: pytest.MonkeyPatch, folder: Path, *, se: bool = True) -> None:
    """Run as an installation in *folder*, pinning both sys.argv and sys.executable."""
    folder.mkdir(parents=True)
    (folder / "python").touch()
    if se:
        (folder / "se").touch()
    monkeypatch.setattr(sys, "executable", str(folder / "python"))
    monkeypatch.setattr(sys, "argv", [str(folder / "se"), "workflow", "connect"])


def test_hooks_name_the_full_path_of_the_se_that_connected(
    grok: Grok, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grok hooks run through a shell, so each entry uses `hook_command("grok")`."""
    from ge_cli import _workflow_cli

    install = tmp_path / "my tools"
    _install(monkeypatch, install)
    res = _connect("--cli", "grok")
    assert res.exit_code == 0, res.output
    saved = json.loads((grok.home / "hooks" / "standardenvs.json").read_text())
    expected = _workflow_cli.hook_command("grok")
    assert str(install) in expected and expected.endswith("workflow hook grok")
    assert saved["hooks"]["Stop"] == [
        {"hooks": [{"type": "command", "command": f"{expected} --capture-pos"}]}
    ]
    assert saved["hooks"]["SessionEnd"] == [
        {"hooks": [{"type": "command", "command": f"{expected} --wait", "timeout": 10}]}
    ]


@pytest.mark.parametrize(
    "earlier",
    [
        ["PYTHONUSERBASE= /old/python -PE -m ge_cli workflow hook grok"],
        ["PYTHONUSERBASE='/a b' '/old tools/python' -PE -m ge_cli workflow hook grok"],
        [
            "PYTHONUSERBASE= /old/python -PE -m ge_cli workflow hook grok",
            "PYTHONUSERBASE=/b /b/python -PE -m ge_cli workflow hook grok",
        ],
    ],
    ids=["plain", "quoted", "two"],
)
def test_connecting_again_replaces_our_own_entry_in_its_place(
    grok: Grok, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: list[str]
) -> None:
    """Reconnecting updates our entry in place (including SessionEnd --wait)."""
    from ge_cli import _workflow_cli

    install = tmp_path / "new tools"
    _install(monkeypatch, install)
    before = {"hooks": [{"type": "command", "command": "se workflow hook grok"}]}
    after = {"hooks": [{"type": "command", "command": "/old/se workflow hook grok"}]}
    hooks_dir = grok.home / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "standardenvs.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        before,
                        *[
                            {"hooks": [{"type": "command", "command": cmd}]}
                            for cmd in earlier
                        ],
                        after,
                    ],
                    "UserPromptSubmit": [
                        before,
                        *[
                            {"hooks": [{"type": "command", "command": cmd}]}
                            for cmd in earlier
                        ],
                        after,
                    ],
                    "SessionEnd": [
                        before,
                        *[
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": f"{cmd} --wait",
                                        "timeout": 5,
                                    }
                                ]
                            }
                            for cmd in earlier
                        ],
                        after,
                    ],
                }
            }
        )
    )
    res = _connect("--cli", "grok")
    assert res.exit_code == 0, res.output
    saved = json.loads((hooks_dir / "standardenvs.json").read_text())
    expected = _workflow_cli.hook_command("grok")
    stop_hooks = [hook for group in saved["hooks"]["Stop"] for hook in group["hooks"]]
    assert stop_hooks == [
        {"type": "command", "command": "se workflow hook grok"},
        {"type": "command", "command": f"{expected} --capture-pos"},
        {"type": "command", "command": "/old/se workflow hook grok"},
    ]
    end_hooks = [
        hook for group in saved["hooks"]["SessionEnd"] for hook in group["hooks"]
    ]
    assert end_hooks == [
        {"type": "command", "command": "se workflow hook grok"},
        {"type": "command", "command": f"{expected} --wait", "timeout": 5},
        {"type": "command", "command": "/old/se workflow hook grok"},
    ]
    prompt_hooks = [
        hook for group in saved["hooks"]["UserPromptSubmit"] for hook in group["hooks"]
    ]
    assert prompt_hooks == [
        {"type": "command", "command": "se workflow hook grok"},
        {"type": "command", "command": f"{expected} --capture-pos"},
        {"type": "command", "command": "/old/se workflow hook grok"},
    ]


def test_connect_write_failure_and_damaged_history(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Damaged history fails before writing hooks; a hooks write error says so."""
    marker = state.marker(Path.cwd())
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{damaged")
    bad = _connect("--cli", "grok")
    assert bad.exit_code == 1
    assert not (grok.home / "hooks" / "standardenvs.json").exists()

    marker.unlink()

    def refuse(path: Path, content: str, *, mode: int = 0o600) -> None:
        """Fail as an unwritable hooks folder does."""
        raise PermissionError(13, "Permission denied", str(path))

    with monkeypatch.context() as locked:
        locked.setattr("ge_cli._workflow.state.replace_file", refuse)
        res = _connect("--cli", "grok")
    assert res.exit_code == 1
    assert "the project is connected, but the grok hooks were not added" in res.output


@pytest.mark.parametrize("status", [413, 422])
def test_end_after_413_or_422_keeps_pending_results_for_retry(
    grok: Grok, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A 413/422 refusal on the last batch keeps its tool results across end."""
    refuse_once = True
    accepted: list[tuple[str, dict[str, Any]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Refuse the first batch with 413/422, accept end, then accept retry."""
        nonlocal refuse_once
        route = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        if (
            route == "batches"
            and refuse_once
            and any(s["message"] == "calling" for s in body["steps"])
        ):
            refuse_once = False
            return httpx.Response(status, json={"detail": "refused"})
        accepted.append((route, body))
        if route == "end":
            return httpx.Response(200, json={"run_id": "run", "ended_at": "now"})
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "srv",
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": sum(
                    len(b["steps"]) for r, b in accepted if r == "batches"
                ),
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="check")
    grok.user(path, "check")
    grok.assistant(path, _text("calling"), _call("c1", "Read", path="a.txt"))
    grok.hook(
        "post_tool_use",
        path,
        toolName="read_file",
        toolUseId="c1",
        toolResult={"type": "ReadFile", "FileContent": {"content": "real output"}},
    )
    grok.hook("session_end", path, reason="shutdown", wait=True)
    # The final batch was refused while end succeeded; result file must remain.
    assert accepted[-1][0] == "end"
    assert len(_result_files(Path.cwd())) == 1
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row.get("pending") is not None
    assert row["last_error"]["status"] == status

    # Retrying later still joins the real tool output, then cleans up on end.
    grok.hook("session_end", path, reason="shutdown", wait=True)
    steps = [s for r, b in accepted if r == "batches" for s in b["steps"]]
    assert [s["message"] for s in steps] == ["check", "calling"]
    assert steps[1]["observation"]["results"] == [
        {"source_call_id": "c1", "content": "real output"}
    ]
    assert _result_files(Path.cwd()) == []


@pytest.mark.parametrize("stored_before_kill", [False, True])
def test_session_end_ten_second_timeout_and_kill_recovery(
    grok: Grok, monkeypatch: pytest.MonkeyPatch, stored_before_kill: bool
) -> None:
    """SessionEnd uses a 10s hook timeout and loses nothing if killed mid-POST."""
    from ge_cli import _workflow_cli

    assert _workflow_cli._GROK_HOOKS["SessionEnd"] == 10
    kill_once = True
    batches: dict[int, dict[str, Any]] = {}
    ends: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Simulate SIGKILL after pending is saved, before reply returns."""
        nonlocal kill_once
        route = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        if route == "end":
            ends.append(body)
            return httpx.Response(200, json={"run_id": "run", "ended_at": "now"})
        num = body["batch"]
        fresh = num not in batches
        if kill_once and any(s["message"] == "working" for s in body["steps"]):
            kill_once = False
            if stored_before_kill:
                batches[num] = body
            raise SystemExit(137)
        batches.setdefault(num, body)
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "srv",
                "stored": fresh,
                "last_batch": num,
                "last_step_id": sum(len(b["steps"]) for b in batches.values()),
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="final")
    grok.user(path, "final")
    grok.assistant(path, _text("working"), _call("c1", "Read", path="a.txt"))
    grok.hook(
        "post_tool_use",
        path,
        toolName="read_file",
        toolUseId="c1",
        toolResult={"type": "ReadFile", "FileContent": {"content": "saved output"}},
    )
    with pytest.raises(SystemExit):
        grok.hook("session_end", path, reason="shutdown", wait=True)
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row.get("ending") is True
    assert row.get("pending") is not None
    assert len(_result_files(Path.cwd())) == 1
    assert ends == []

    # A subsequent hook sends the pending batch once and ends the session.
    grok.hook("stop", path, reason="end_turn")
    steps = [s for _, b in sorted(batches.items()) for s in b["steps"]]
    assert [(s["step_id"], s["message"]) for s in steps] == [
        (1, "final"),
        (2, "working"),
    ]
    assert steps[1]["observation"]["results"] == [
        {"source_call_id": "c1", "content": "saved output"}
    ]
    assert ends == [{"run": SID}]
    assert _result_files(Path.cwd()) == []


def test_409_rewind_keeps_turns_replays_visible_and_hides_private(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keeping turn boundaries lets a 409 rewind replay visible turns and hide off."""
    t = 1_766_400_001.0
    monkeypatch.setattr(time, "time", lambda: t)
    rewind_once = True
    accepted: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Accept batches until Turn 3 triggers one 409 rewind to step 0."""
        nonlocal rewind_once
        route = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        if route == "end":
            return httpx.Response(200, json={"run_id": "run", "ended_at": "now"})
        if rewind_once and any(s["message"] == "public 3" for s in body["steps"]):
            rewind_once = False
            accepted.clear()
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "step_gap",
                        "message": "restored",
                        "last_batch": 0,
                        "last_step_id": 0,
                    }
                },
            )
        accepted.append(body)
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "session_id": "srv",
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": sum(len(b["steps"]) for b in accepted),
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="public 1", ts=t + 8.0)
    grok.user(path, "public 1")
    grok.assistant(path, _text("call 1"), _call("c1", "Read", path="a.txt"))
    grok.hook(
        "post_tool_use",
        path,
        toolName="read_file",
        toolUseId="c1",
        toolResult={"type": "ReadFile", "FileContent": {"content": "orig out"}},
        ts=t + 9.0,
    )
    grok.assistant(path, _text("ans 1"))
    grok.hook("stop", path, reason="end_turn", ts=t + 12.0)
    assert [(s["step_id"], s["message"]) for b in accepted for s in b["steps"]] == [
        (1, "public 1"),
        (2, "call 1"),
        (3, "ans 1"),
    ]
    assert _result_files(Path.cwd()) == []

    # Turn 2 runs while tracing is off.
    t = 1_766_400_016.0
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    grok.hook("user_prompt_submit", path, prompt="private 2", ts=t + 2.0)
    grok.user(path, "private 2")
    grok.assistant(path, _text("private ans 2"))
    grok.hook("stop", path, reason="end_turn", ts=t + 4.0)
    t = 1_766_400_026.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    # Turn 3 triggers a 409 rewind to 0; kept turns preserve privacy and replay once.
    grok.hook("user_prompt_submit", path, prompt="public 3", ts=t + 4.0)
    grok.user(path, "public 3")
    grok.assistant(path, _text("ans 3"))
    grok.hook("stop", path, reason="end_turn", ts=t + 8.0)
    steps = [s for b in accepted for s in b["steps"]]
    assert [(s["step_id"], s["message"]) for s in steps] == [
        (1, "public 1"),
        (2, "call 1"),
        (3, "ans 1"),
        (4, "public 3"),
        (5, "ans 3"),
    ]
    assert "private" not in json.dumps(accepted)
    assert steps[1]["observation"]["results"][0]["content"] == "[no output recorded]"


def test_queued_turn_tool_call_before_prior_stop_flushes_keeps_turn_open_for_result(
    grok: Grok, sent: list[Any]
) -> None:
    """Turn 1's Stop cannot finalize a queued Turn 2 tool call appended before flush."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, ts=10.0)
    grok.user(path, "first")
    grok.assistant(path, _text("done 1"))

    # Turn 2's prompt hook arrives while Turn 1's Stop is still delayed; c2 starts.
    grok.hook("user_prompt_submit", path, ts=21.0)
    grok.user(path, "second")
    grok.assistant(path, _text("calling c2"), _call("c2", "Read", path="a.txt"))
    # Turn 1's Stop now arrives: closes Turn 1 (ts=20 > 10), leaves Turn 2 open.
    grok.hook("stop", path, reason="end_turn", ts=20.0)
    assert [s["message"] for s in _steps(sent)] == ["first", "done 1", "second"]
    assert "[no output recorded]" not in json.dumps(sent)

    # Now c2 finishes and Turn 2 stops: real tool output joins c2.
    grok.hook(
        "post_tool_use",
        path,
        toolName="read_file",
        toolUseId="c2",
        toolResult={"type": "ReadFile", "FileContent": {"content": "real c2 output"}},
        ts=25.0,
    )
    grok.assistant(path, _text("done 2"))
    grok.hook("stop", path, reason="end_turn", ts=30.0)
    steps = _steps(sent)
    assert [(s["step_id"], s["message"]) for s in steps] == [
        (1, "first"),
        (2, "done 1"),
        (3, "second"),
        (4, "calling c2"),
        (5, "done 2"),
    ]
    assert steps[3]["observation"]["results"] == [
        {"source_call_id": "c2", "content": "real c2 output"}
    ]
    assert "[no output recorded]" not in json.dumps(sent)


def _run_hook_through_entry(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    payload: bytes,
) -> tuple[list[str], bytes]:
    """Run `_entry.main()` with *payload* on stdin and return child `(argv, stdin)`."""
    import io

    launched: list[tuple[list[str], bytes]] = []

    class _PipeBuffer(io.BytesIO):
        """Capture written bytes even after the parent closes its pipe end."""

        def __init__(self) -> None:
            """Start an empty buffer that remembers its bytes on close."""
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

    procs: list[_FakeProc] = []

    def fake_popen(args: list[str], **kw: Any) -> _FakeProc:
        """Record the detached worker launch without running it yet."""
        assert kw.get("start_new_session") is True
        proc = _FakeProc(args)
        procs.append(proc)
        return proc

    class _Stdin:
        """Provide raw bytes through `.buffer`, matching a real pipe."""

        def __init__(self, data: bytes) -> None:
            """Expose *data* via `buffer`."""
            self.buffer = io.BytesIO(data)

    monkeypatch.setattr(_entry.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sys, "argv", ["se", *argv])
    monkeypatch.setattr(sys, "stdin", _Stdin(payload))
    _entry.main()
    for proc in procs:
        launched.append((proc.args, proc.stdin.captured))
    assert len(launched) == 1
    return launched[0]


def _run_detached_worker(
    monkeypatch: pytest.MonkeyPatch, child_argv: list[str], child_stdin: bytes
) -> None:
    """Execute `ge_cli._workflow_upload` in-process from captured child argv/stdin."""
    import io
    import runpy

    monkeypatch.setattr(sys, "argv", child_argv[3:])
    monkeypatch.setattr(sys, "stdin", io.StringIO(child_stdin.decode("utf-8")))
    runpy.run_module("ge_cli._workflow_upload", run_name="__main__")


def test_delayed_prompt_worker_after_off_on_keeps_visible_turn(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measuring pos before detach keeps a visible turn if the answer arrives first."""
    t = 1_766_400_001.0
    monkeypatch.setattr(time, "time", lambda: t)
    path = grok.file()
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    grok.hook("user_prompt_submit", None, prompt="private 1", ts=t + 2.0)
    grok.user(path, "private 1")
    grok.assistant(path, _text("private ans 1"))
    grok.hook("stop", path, reason="end_turn", ts=t + 4.0)
    t = 1_766_400_010.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    # Turn 2 writes its user record, fires prompt hook, and Grok writes its answer
    # before the detached prompt worker starts.
    grok.user(path, "public 2")
    user_end = path.stat().st_size
    prompt_payload = json.dumps(
        {
            "hookEventName": "user_prompt_submit",
            "sessionId": SID,
            "transcriptPath": str(path),
            "timestamp": datetime.fromtimestamp(t + 2.0, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "prompt": "public 2",
        }
    ).encode("utf-8")
    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch, ["workflow", "hook", "grok", "--capture-pos"], prompt_payload
    )
    assert "--pos" in child_argv
    assert child_argv[child_argv.index("--pos") + 1] == str(user_end)

    grok.assistant(path, _text("visible answer 2"))
    _run_detached_worker(monkeypatch, child_argv, child_stdin)
    grok.hook("stop", path, reason="end_turn", ts=t + 6.0)
    assert [s["message"] for s in _steps(sent)] == ["public 2", "visible answer 2"]
    assert "private" not in json.dumps(sent)


def test_capture_pos_missing_confined_transcript_records_zero(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absent confined transcript at prompt time captures pos=0 before detach."""
    t = 1_766_400_001.0
    monkeypatch.setattr(time, "time", lambda: t)
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    t = 1_766_400_010.0
    with state.tracing_switch(Path.cwd(), off=False):
        pass

    path = grok.file()
    assert not path.exists()
    prompt_payload = json.dumps(
        {
            "hookEventName": "user_prompt_submit",
            "sessionId": SID,
            "transcriptPath": str(path),
            "timestamp": datetime.fromtimestamp(t + 2.0, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "prompt": "first after switch",
        }
    ).encode("utf-8")
    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch, ["workflow", "hook", "grok", "--capture-pos"], prompt_payload
    )
    assert "--pos" in child_argv
    assert child_argv[child_argv.index("--pos") + 1] == "0"

    grok.user(path, "first after switch")
    grok.assistant(path, _text("answer after switch"))
    _run_detached_worker(monkeypatch, child_argv, child_stdin)
    grok.hook("stop", path, reason="end_turn", ts=t + 6.0)
    assert [s["message"] for s in _steps(sent)] == [
        "first after switch",
        "answer after switch",
    ]


def test_capture_pos_refuses_symlink_transcript_before_detach(
    grok: Grok, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked transcript under GROK_HOME is refused and passes no --pos."""
    outside = tmp_path / "secret.jsonl"
    outside.write_text('{"role":"user","message":{"content":"nope"}}\n')
    path = grok.file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside)
    prompt_payload = json.dumps(
        {
            "hookEventName": "user_prompt_submit",
            "sessionId": SID,
            "transcriptPath": str(path),
            "timestamp": "2026-12-23T00:00:00Z",
        }
    ).encode("utf-8")
    child_argv, child_stdin = _run_hook_through_entry(
        monkeypatch, ["workflow", "hook", "grok", "--capture-pos"], prompt_payload
    )
    assert "--pos" not in child_argv
    assert child_stdin == prompt_payload


def test_post_tool_use_inherits_stdin_without_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-prompt hooks keep stdin=None and never read or copy tool output."""
    calls: list[tuple[list[str], dict[str, Any]]] = []

    class _NoReadStdin:
        """Fail if the fast hook touches stdin on a non-prompt event."""

        @property
        def buffer(self) -> Any:
            """Forbid binary reads."""
            raise AssertionError("stdin.buffer must not be read on PostToolUse")

        def read(self, *_args: Any) -> str:
            """Forbid text reads."""
            raise AssertionError("stdin.read must not be read on PostToolUse")

    monkeypatch.setattr(
        _entry.subprocess, "Popen", lambda args, **kw: calls.append((args, kw))
    )
    monkeypatch.setattr(sys, "argv", ["se", "workflow", "hook", "grok"])
    monkeypatch.setattr(sys, "stdin", _NoReadStdin())
    monkeypatch.setattr(_entry.time, "time", lambda: 7.5)
    _entry.main()
    assert len(calls) == 1
    args, kw = calls[0]
    worker = [sys.executable, "-PE", "-m", "ge_cli._workflow_upload"]
    assert args == [*worker, "grok", "--at=7.5"]
    assert kw["stdin"] is None
    assert "--pos" not in args


def test_split_mirror_and_three_unanswered_prompts_across_splits(
    grok: Grok, sent: list[Any]
) -> None:
    """Split-read mirror, U0/U1/U2 across every split, bad line in run, and U1+A1+U2."""
    # 1. Split-read mirror: U1 marked at its end and sent on Read 1, Stop, off,
    #    unmarked U2 written, on -> Read 2 must not send U2; private entry -> still
    #    nothing of U2; public entry -> U2 is sent.
    t = time.time() - 50.0
    p1 = grok.file("split-mirror-priv")
    p2 = grok.file("split-mirror-pub")
    grok.user(p1, "u1")
    grok.hook("user_prompt_submit", p1, sid="split-mirror-priv", prompt="u1", ts=t)
    grok.hook("stop", p1, sid="split-mirror-priv", reason="end_turn", ts=t + 1.0)
    grok.user(p2, "u1")
    grok.hook("user_prompt_submit", p2, sid="split-mirror-pub", prompt="u1", ts=t)
    grok.hook("stop", p2, sid="split-mirror-pub", reason="end_turn", ts=t + 1.0)
    assert [
        s["message"]
        for r, b in sent
        if r == "batches" and b["session"] == "split-mirror-priv"
        for s in b["steps"]
    ] == ["u1"]
    assert [
        s["message"]
        for r, b in sent
        if r == "batches" and b["session"] == "split-mirror-pub"
        for s in b["steps"]
    ] == ["u1"]

    with state.tracing_switch(Path.cwd(), off=True):
        pass
    t_off = time.time()
    pos1, pos2 = p1.stat().st_size, p2.stat().st_size
    grok.user(p1, "u2")  # Written while off; its prompt hook has not arrived.
    grok.user(p2, "u2")
    with state.tracing_switch(Path.cwd(), off=False):
        pass
    t_on = time.time()
    grok.hook("session_start", p1, sid="split-mirror-priv", source="load", ts=t_on + 1)
    assert [
        s["message"]
        for r, b in sent
        if r == "batches" and b["session"] == "split-mirror-priv"
        for s in b["steps"]
    ] == ["u1"]

    # U2's private entry arrives -> still nothing of U2 sent.
    grok.hook(
        "user_prompt_submit",
        p1,
        sid="split-mirror-priv",
        ts=t_off,
        prompt="u2",
        pos=pos1,
    )
    assert [
        s["message"]
        for r, b in sent
        if r == "batches" and b["session"] == "split-mirror-priv"
        for s in b["steps"]
    ] == ["u1"]

    # Same split mirror on p2, where U2 gets a public entry -> U2 is sent.
    grok.hook("session_start", p2, sid="split-mirror-pub", source="load", ts=t_on + 2)
    assert [
        s["message"]
        for r, b in sent
        if r == "batches" and b["session"] == "split-mirror-pub"
        for s in b["steps"]
    ] == ["u1"]
    grok.hook(
        "user_prompt_submit",
        p2,
        sid="split-mirror-pub",
        ts=t_on + 3,
        prompt="u2",
        pos=pos2,
    )
    assert [
        s["message"]
        for r, b in sent
        if r == "batches" and b["session"] == "split-mirror-pub"
        for s in b["steps"]
    ] == ["u1", "u2"]

    # 2. U0, U1, U2 (U0 & U1 marked at their ends, U2 missing / public / private),
    #    tested whole and at every split: [0,1,2], [0]|[1,2], [0,1]|[2], [0]|[1]|[2].
    for mode in ("missing", "public", "private"):
        for chunks in ([[0, 1, 2]], [[0], [1, 2]], [[0, 1], [2]], [[0], [1], [2]]):
            sent.clear()
            sid = f"tri-{mode}-{'_'.join(str(len(c)) for c in chunks)}"
            path = grok.file(sid)
            u_lines = [
                json.dumps(
                    {
                        "role": "user",
                        "message": {"content": [{"type": "text", "text": f"u{i}"}]},
                    }
                ).encode()
                + b"\n"
                for i in range(3)
            ]
            # A non-message bad line between u0 and u1 must not break the run.
            bad = b'{"type":"progress","note":"ignored"}\n'
            seq_bytes = [u_lines[0] + bad, u_lines[1], u_lines[2]]
            end0 = len(u_lines[0])
            end1 = len(seq_bytes[0]) + len(u_lines[1])
            end2 = len(seq_bytes[0]) + len(u_lines[1]) + len(u_lines[2])
            turns: list[list[Any]] = [[end0, t, t + 0.5], [end1, t + 1.0, t + 1.5]]
            if mode == "public":
                turns.append([end2, t_on + 5.0, t_on + 6.0])
            elif mode == "private":
                turns.append([end2, t_off, t_off + 0.1])

            from ge_cli._workflow_batches import Destination, Session
            from ge_cli._workflow_cli import GROK
            from ge_cli_core.scrubber import Scrubber

            row: dict[str, Any] = {
                "cli": "grok",
                "session": sid,
                "seat": None,
                "offset": 0,
                "last_batch": 0,
                "last_step_id": 0,
                "base_step": 0,
                "base_tokens": 0,
                "interval": None,
                "carried": None,
                "pending": None,
                "reset": None,
                "stopped": {},
                "files": {sid: str(path.relative_to(grok.home))},
                "started": False,
                "ended": False,
                "turns": turns,
                "grok_marks": [0, len(seq_bytes[0]), end1][: len(turns)],
            }
            spath = state.home() / "sessions" / f"{sid}.json"
            state.write_state(spath, row)
            session = Session(spath, path, grok.home, row)
            with _push.client() as client:
                dest = Destination(
                    client,
                    f"https://example.test/api/workflows/{WORKFLOW}",
                    KEY,
                    Scrubber(()),
                    Path.cwd(),
                    {"run": f"run-{sid}"},
                    state.off_periods(Path.cwd()),
                    GROK,
                )
                buf = b""
                for group in chunks:
                    for idx in group:
                        buf += seq_bytes[idx]
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(buf)
                    session.send(
                        dest, session.read(), final_at=None, force=False, batches=[]
                    )
            msgs = [s["message"] for s in _steps(sent)]
            if mode == "missing":
                assert "u2" not in msgs, f"chunks={chunks} leaked u2: {msgs}"
            elif mode == "public":
                assert msgs == ["u0", "u1", "u2"], f"chunks={chunks} got {msgs}"
            else:
                assert msgs == ["u0", "u1"], f"chunks={chunks} got {msgs}"

    # 3. U1 + A1 (consumed, clearing user_run), then dated U2 -> U2 is sent.
    sent.clear()
    p3 = grok.file("u1-a1-u2")
    grok.user(p3, "u1")
    grok.assistant(p3, _text("a1"))
    grok.hook("stop", p3, sid="u1-a1-u2", reason="end_turn", ts=t_on + 10)
    pos3 = p3.stat().st_size
    grok.user(p3, "u2")
    grok.hook(
        "user_prompt_submit", p3, sid="u1-a1-u2", ts=t_on + 12, pos=pos3, prompt="u2"
    )
    assert [s["message"] for s in _steps(sent)] == ["u2"]


def test_history_reset_with_pending_batch_ending_in_unanswered_prompt(
    grok: Grok, sent: list[Any]
) -> None:
    """_discard_pending updates user_run so an unmarked prompt after a reset cannot
    borrow the discarded unanswered prompt's end mark, while keeping unread results."""
    from ge_cli._workflow_batches import Destination, Session
    from ge_cli._workflow_cli import GROK, _grok_result_path
    from ge_cli_core.scrubber import Scrubber

    sid = "reset-pending-u1"
    path = grok.file(sid)
    grok.user(path, "u1")
    u1_len = len(path.read_bytes())
    grok.user(path, "u2")
    grok.assistant(path, _text("a2"), _call("c_later", "Bash", command="echo hi"))

    # History reset at t_reset=200.0; U1's mark sits at u1_len with ts>=200 (e.g.
    # clock skew), so without user_run updated by _discard_pending, unmarked U2
    # would borrow U1's public mark at u1_len.
    t_reset = 200.0
    state.write_state(
        state.marker(Path.cwd()), {"boundaries": [state._ALL_PAST, t_reset]}
    )
    row: dict[str, Any] = {
        "cli": "grok",
        "session": sid,
        "seat": None,
        "offset": 0,
        "last_batch": 0,
        "last_step_id": 0,
        "base_step": 0,
        "base_tokens": 0,
        "interval": None,
        "carried": None,
        "pending": {
            "length": u1_len,
            "consumed": u1_len,
            "final": False,
            "final_before": None,
            "force": False,
            "switches": 0,
            "carried": {"last_user_pos": 0, "user_run": [0, u1_len, 1]},
        },
        "reset": None,
        "stopped": {},
        "files": {sid: str(path.relative_to(grok.home))},
        "started": True,
        "ended": False,
        "turns": [[u1_len, 210.0, 215.0]],
        "grok_marks": [0],
    }
    spath = state.home() / "sessions" / f"{sid}.json"
    state.write_state(spath, row)
    session = Session(spath, path, grok.home, row)
    # Save a pending tool result for unread c_later; _discard_pending must keep it.
    res_file = _grok_result_path(session, "c_later")
    state.write_state(res_file, {"id": "c_later", "content": "hi", "is_error": False})

    with _push.client() as client:
        dest = Destination(
            client,
            f"https://example.test/api/workflows/{WORKFLOW}",
            KEY,
            Scrubber(()),
            Path.cwd(),
            {"run": f"run-{sid}"},
            state.off_periods(Path.cwd()),
            GROK,
        )
        session.send(
            dest,
            session.read(),
            final_at=len(path.read_bytes()),
            force=False,
            batches=[],
        )
        assert _steps(sent) == []
        assert res_file.exists()

        # Once U2's own post-reset prompt entry arrives, U2 + A2 + c_later result send.
        session.row["turns"].append([u1_len, 220.0, 225.0])
        session.row["grok_marks"].append(u1_len)
        session.save()
        session.send(
            dest,
            session.read(),
            final_at=len(path.read_bytes()),
            force=False,
            batches=[],
        )
    msgs = [s["message"] for s in _steps(sent)]
    assert msgs == ["u2", "a2"]
    assert _steps(sent)[1]["observation"]["results"][0]["content"] == "hi"
    assert not res_file.exists()


def test_reply_read_after_switch_to_unmarked_prompt_in_run_is_not_sent(
    grok: Grok, sent: list[Any]
) -> None:
    """A reply read later (split over two reads) for an unmarked prompt in a run
    cannot borrow the prior prompt's end mark; a marked public prompt's reply sends."""
    from ge_cli._workflow_batches import Destination, Session
    from ge_cli._workflow_cli import GROK, _grok_result_path
    from ge_cli_core.scrubber import Scrubber

    def run_flow(sid: str, *, mark_u2: bool) -> list[str]:
        """Run the 5-step pre-switch read + post-switch two-read A2 flow."""
        sent.clear()
        path = grok.file(sid)
        grok.user(path, "u1")
        u1_end = len(path.read_bytes())
        grok.user(path, "u2")
        u2_end = len(path.read_bytes())

        # Start with no off-marker (no switch history yet).
        state.marker(Path.cwd()).unlink(missing_ok=True)
        turns: list[list[Any]] = [[u1_end, 1.0, 2.0]]
        if mark_u2:
            turns.append([u2_end, 3.0, 4.0])
        row: dict[str, Any] = {
            "cli": "grok",
            "session": sid,
            "seat": None,
            "offset": 0,
            "last_batch": 0,
            "last_step_id": 0,
            "base_step": 0,
            "base_tokens": 0,
            "interval": None,
            "carried": None,
            "pending": None,
            "reset": None,
            "stopped": {},
            "files": {sid: str(path.relative_to(grok.home))},
            "started": False,
            "ended": False,
            "turns": turns,
            "grok_marks": [0, u1_end] if mark_u2 else [0],
        }
        spath = state.home() / "sessions" / f"{sid}.json"
        state.write_state(spath, row)
        session = Session(spath, path, grok.home, row)

        with _push.client() as client:
            # Step 3: first read happens before the project was ever switched.
            dest_before = Destination(
                client,
                f"https://example.test/api/workflows/{WORKFLOW}",
                KEY,
                Scrubber(()),
                Path.cwd(),
                {"run": f"run-{sid}"},
                state.off_periods(Path.cwd()),
                GROK,
            )
            session.send(
                dest_before, session.read(), final_at=None, force=False, batches=[]
            )
            assert [s["message"] for s in _steps(sent)] == ["u1", "u2"]

            # Step 4: off, then on, with A2 split over two reads (A2_1 then A2_2).
            state.write_state(state.marker(Path.cwd()), {"boundaries": [5.0, 10.0]})
            dest_after = Destination(
                client,
                f"https://example.test/api/workflows/{WORKFLOW}",
                KEY,
                Scrubber(()),
                Path.cwd(),
                {"run": f"run-{sid}"},
                state.off_periods(Path.cwd()),
                GROK,
            )
            grok.assistant(path, _text("a2_1"), _call("c_a2", "Bash", command="ls"))
            state.write_state(
                _grok_result_path(session, "c_a2"),
                {"id": "c_a2", "content": "ok", "is_error": False},
            )
            grok.assistant(path, _text("a2_2"))
            # Read 2: A2_1 is followed by A2_2 and answered (sends mid-turn if visible).
            session.send(
                dest_after, session.read(), final_at=None, force=False, batches=[]
            )
            # Read 3: final/force finishes A2_2.
            session.send(
                dest_after,
                session.read(),
                final_at=len(path.read_bytes()),
                force=True,
                batches=[],
            )
        return [s["message"] for s in _steps(sent)]

    assert run_flow("unmarked-u2-reply-after-switch", mark_u2=False) == ["u1", "u2"]
    assert run_flow("marked-u2-reply-after-switch", mark_u2=True) == [
        "u1",
        "u2",
        "a2_1",
        "a2_2",
    ]


def test_kill_after_cursor_save_keeps_marks_atomic_at_all_three_sites(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killing right after offset saves (on_confirmed raises) at batch confirm,
    zero-step advance, or history-reset discard must not leak a later unmarked line."""
    from dataclasses import replace

    from ge_cli._workflow_batches import Destination, Session, UploadFailed
    from ge_cli._workflow_cli import GROK
    from ge_cli_core.scrubber import Scrubber

    class _KillAfterSave(RuntimeError):
        """Stand-in for a process kill between offset save and on_confirmed."""

    def boom(_session: Session, _consumed: bytes) -> None:
        """Abort immediately after the cursor save."""
        raise _KillAfterSave("killed before on_confirmed")

    killer_cli = replace(GROK, on_confirmed=boom)

    def make_session(sid: str, path: Path, row: dict[str, Any]) -> tuple[Path, Session]:
        """Persist *row* and return `(state_path, Session)`."""
        spath = state.home() / "sessions" / f"{sid}.json"
        state.write_state(spath, row)
        return spath, Session(spath, path, grok.home, row)

    def reload_session(spath: Path, path: Path) -> Session:
        """Reload the persisted session row from disk after a simulated kill."""
        return Session(spath, path, grok.home, json.loads(spath.read_text()))

    def base_row(sid: str, path: Path, **extra: Any) -> dict[str, Any]:
        """Minimal session row matching production defaults."""
        return {
            "cli": "grok",
            "session": sid,
            "seat": None,
            "offset": 0,
            "last_batch": 0,
            "last_step_id": 0,
            "base_step": 0,
            "base_tokens": 0,
            "interval": None,
            "carried": None,
            "pending": None,
            "reset": None,
            "stopped": {},
            "files": {sid: str(path.relative_to(grok.home))},
            "started": False,
            "ended": False,
            **extra,
        }

    # Site 1: normal batch confirm (_advance -> on_confirmed).
    sent.clear()
    state.marker(Path.cwd()).unlink(missing_ok=True)
    p1 = grok.file("kill-site-1")
    grok.user(p1, "u1")
    u1_end = len(p1.read_bytes())
    sp1, s1 = make_session(
        "kill-site-1", p1, base_row("kill-site-1", p1, turns=[[u1_end, 1.0, 2.0]])
    )
    with _push.client() as client:
        dest1 = Destination(
            client,
            f"https://example.test/api/workflows/{WORKFLOW}",
            KEY,
            Scrubber(()),
            Path.cwd(),
            {"run": "run-kill-1"},
            state.off_periods(Path.cwd()),
            killer_cli,
        )
        with pytest.raises(_KillAfterSave):
            s1.send(dest1, s1.read(), final_at=None, force=False, batches=[])
        assert [s["message"] for s in _steps(sent)] == ["u1"]

        # Off, private U2 without hook, on, next wake from reloaded state.
        state.write_state(state.marker(Path.cwd()), {"boundaries": [5.0, 10.0]})
        grok.user(p1, "secret-u2-site1")
        reloaded1 = reload_session(sp1, p1)
        dest1_after = replace(dest1, periods=state.off_periods(Path.cwd()), cli=GROK)
        reloaded1.send(
            dest1_after, reloaded1.read(), final_at=None, force=False, batches=[]
        )
    assert [s["message"] for s in _steps(sent)] == ["u1"]

    # Site 2: zero-step advance without a batch (_advance -> on_confirmed).
    sent.clear()
    state.marker(Path.cwd()).unlink(missing_ok=True)
    p2 = grok.file("kill-site-2")
    grok.user(p2, "u0")
    grok.assistant(p2, _text("a0"))
    u0_end = len(p2.read_bytes())
    # Empty user record produces 0 steps so send() takes the zero-step advance path.
    p2.write_bytes(p2.read_bytes() + b'{"role":"user","message":{"content":""}}\n')
    empty_u1_end = len(p2.read_bytes())
    sp2, s2 = make_session(
        "kill-site-2",
        p2,
        base_row(
            "kill-site-2",
            p2,
            offset=u0_end,
            last_batch=1,
            last_step_id=2,
            base_step=2,
            started=True,
            turns=[[0, 0.5, 0.8], [empty_u1_end, 1.0, 2.0]],
        ),
    )
    with _push.client() as client:
        dest2 = Destination(
            client,
            f"https://example.test/api/workflows/{WORKFLOW}",
            KEY,
            Scrubber(()),
            Path.cwd(),
            {"run": "run-kill-2"},
            state.off_periods(Path.cwd()),
            killer_cli,
        )
        with pytest.raises(_KillAfterSave):
            s2.send(dest2, s2.read(), final_at=None, force=False, batches=[])
        assert _steps(sent) == []

        state.write_state(state.marker(Path.cwd()), {"boundaries": [5.0, 10.0]})
        p2.write_bytes(
            p2.read_bytes()
            + b'{"role":"user","message":{"content":"secret-u2-site2"}}\n'
        )
        reloaded2 = reload_session(sp2, p2)
        dest2_after = replace(dest2, periods=state.off_periods(Path.cwd()), cli=GROK)
        reloaded2.send(
            dest2_after, reloaded2.read(), final_at=None, force=False, batches=[]
        )
    assert _steps(sent) == []

    # Site 3: history reset drops a pending piece (reset_position -> on_confirmed).
    sent.clear()
    state.marker(Path.cwd()).unlink(missing_ok=True)
    p3 = grok.file("kill-site-3")
    grok.user(p3, "u1")
    u1_len = len(p3.read_bytes())
    sp3, s3 = make_session(
        "kill-site-3", p3, base_row("kill-site-3", p3, turns=[[u1_len, 210.0, 215.0]])
    )

    # First attempt fails on transport after saving real pending request on disk.
    def fail_post(_request: httpx.Request) -> httpx.Response:
        """Simulate network drop after pending is saved."""
        raise httpx.ConnectError("down")

    with httpx.Client(transport=httpx.MockTransport(fail_post)) as bad_client:
        dest3_fail = Destination(
            bad_client,
            f"https://example.test/api/workflows/{WORKFLOW}",
            KEY,
            Scrubber(()),
            Path.cwd(),
            {"run": "run-kill-3"},
            state.off_periods(Path.cwd()),
            GROK,
        )
        with pytest.raises(UploadFailed):
            s3.send(dest3_fail, s3.read(), final_at=None, force=False, batches=[])
    assert json.loads(sp3.read_text())["pending"] is not None

    # History reset discards pending; kill right before on_confirmed.
    state.write_state(
        state.marker(Path.cwd()), {"boundaries": [state._ALL_PAST, 200.0]}
    )
    grok.user(p3, "secret-u2-site3")
    s3_reset = reload_session(sp3, p3)
    with _push.client() as client:
        dest3_kill = Destination(
            client,
            f"https://example.test/api/workflows/{WORKFLOW}",
            KEY,
            Scrubber(()),
            Path.cwd(),
            {"run": "run-kill-3"},
            state.off_periods(Path.cwd()),
            killer_cli,
        )
        with pytest.raises(_KillAfterSave):
            s3_reset.send(
                dest3_kill, s3_reset.read(), final_at=None, force=False, batches=[]
            )

        reloaded3 = reload_session(sp3, p3)
        dest3_after = replace(dest3_kill, cli=GROK)
        reloaded3.send(
            dest3_after, reloaded3.read(), final_at=None, force=False, batches=[]
        )
    assert _steps(sent) == []


def test_kill_after_post_before_receipt_and_server_rewind_match_offset(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Marks stay aligned with offset after a lost POST reply and after a 409 rewind."""
    from ge_cli._workflow_batches import Destination, Session, UploadFailed
    from ge_cli._workflow_cli import GROK
    from ge_cli_core.scrubber import Scrubber

    state.marker(Path.cwd()).unlink(missing_ok=True)
    path = grok.file("post-kill-rewind")
    grok.user(path, "u1")
    u1_end = len(path.read_bytes())

    server_batch = 0
    server_step = 0
    drop_reply = True
    force_rewind = False
    received: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Accept POST, drop first reply, and later rewind to 0 once."""
        nonlocal server_batch, server_step, drop_reply, force_rewind
        body = json.loads(request.content)
        if force_rewind:
            force_rewind = False
            server_batch = 0
            server_step = 0
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        if body["batch"] <= server_batch:
            return httpx.Response(
                409,
                json={
                    "detail": {"last_batch": server_batch, "last_step_id": server_step}
                },
            )
        server_batch = body["batch"]
        server_step += len(body["steps"])
        received.append([s["message"] for s in body["steps"]])
        if drop_reply:
            drop_reply = False
            raise httpx.ReadTimeout("killed before receipt saved")
        return httpx.Response(
            200,
            json={
                "stored": True,
                "last_batch": server_batch,
                "last_step_id": server_step,
            },
        )

    spath = state.home() / "sessions" / "post-kill-rewind.json"
    row: dict[str, Any] = {
        "cli": "grok",
        "session": "post-kill-rewind",
        "seat": None,
        "offset": 0,
        "last_batch": 0,
        "last_step_id": 0,
        "base_step": 0,
        "base_tokens": 0,
        "interval": None,
        "carried": None,
        "pending": None,
        "reset": None,
        "stopped": {},
        "files": {"post-kill-rewind": str(path.relative_to(grok.home))},
        "started": False,
        "ended": False,
        "turns": [[u1_end, 1.0, 2.0]],
    }
    state.write_state(spath, row)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dest = Destination(
            client,
            f"https://example.test/api/workflows/{WORKFLOW}",
            KEY,
            Scrubber(()),
            Path.cwd(),
            {"run": "run-pkr"},
            state.off_periods(Path.cwd()),
            GROK,
        )
        # 1. Kill after POST before receipt saves: offset stays 0, carried stays None.
        s = Session(spath, path, grok.home, row)
        with pytest.raises(UploadFailed):
            s.send(dest, s.read(), final_at=None, force=False, batches=[])
        disk = json.loads(spath.read_text())
        assert disk["offset"] == 0
        assert disk["carried"] is None
        assert disk["pending"]["carried"] == {
            "last_user_pos": 0,
            "user_run": [0, u1_end, 1],
        }

        # Retry recovers via 409 receipt and advances offset + carried together.
        s2 = Session(spath, path, grok.home, disk)
        s2.send(dest, s2.read(), final_at=None, force=False, batches=[])
        disk2 = json.loads(spath.read_text())
        assert disk2["offset"] == u1_end
        assert disk2["carried"] == {"last_user_pos": 0, "user_run": [0, u1_end, 1]}

        # 2. Server rewind to 0 resets offset and carried to 0/None, then replays.
        grok.user(path, "u2")
        u2_end = len(path.read_bytes())
        disk2["turns"].append([u2_end, 3.0, 4.0])
        state.write_state(spath, disk2)
        force_rewind = True
        s3 = Session(spath, path, grok.home, disk2)
        s3.send(dest, s3.read(), final_at=None, force=False, batches=[])
        disk3 = json.loads(spath.read_text())
        assert disk3["offset"] == u2_end
        assert disk3["carried"] == {"last_user_pos": u1_end, "user_run": [0, u2_end, 2]}
    assert received[-1] == ["u1", "u2"]


def _cancel_files() -> list[Path]:
    """Every saved Grok cancel record of this project."""
    return _result_files(Path.cwd(), kind="cancels")


def _marked(steps: list[dict[str, Any]]) -> list[str]:
    """The messages of the steps sent as cancelled."""
    aborted = {"stop_reason": "aborted"}
    return [step["message"] for step in steps if step.get("extra") == aborted]


def test_a_cancel_is_saved_before_its_wake_and_marks_the_reply(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The id and time are on disk, privately, before the wake that may send."""
    from ge_cli import _workflow_upload

    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="count", promptId="p1")
    grok.user(path, "count")
    grok.assistant(path, _text("part"))

    queued: list[list[str]] = []
    enqueue = _workflow_upload._enqueue

    def spy(*args: Any, **kwargs: Any) -> None:
        """Note which cancel records exist as the wake is queued."""
        queued.append([file.read_text() for file in _cancel_files()])
        assert all(file.stat().st_mode & 0o777 == 0o600 for file in _cancel_files())
        enqueue(*args, **kwargs)

    monkeypatch.setattr(_workflow_upload, "_enqueue", spy)
    grok.hook("stop_cancelled", path, promptId="p1", cancelledBy="user")
    assert [json.loads(text) for text in queued[0]] == [{"id": "p1", "ts": grok.now}]
    assert _marked(_steps(sent)) == ["part"]

    grok.hook("session_end", path, reason="shutdown")
    assert _cancel_files() == []


def test_a_runtime_stop_or_a_cancel_with_tracing_off_saves_nothing(
    grok: Grok, sent: list[Any]
) -> None:
    """Only the user's own cancel is recorded, and never while tracing is off."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="count", promptId="p1")
    grok.user(path, "count")
    grok.assistant(path, _text("part"))
    grok.hook("stop_cancelled", path, promptId="p1", cancelledBy="runtime")
    assert (_cancel_files(), _marked(_steps(sent))) == ([], [])

    with state.tracing_switch(Path.cwd(), off=True):
        pass
    grok.hook("stop_cancelled", path, promptId="p1", cancelledBy="user")
    assert _cancel_files() == []


def test_a_pending_batch_sent_again_keeps_its_steps_after_a_cancel(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch resent after a failure is unchanged though a cancel came in between."""
    bodies: list[list[dict[str, Any]]] = []
    up = False

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse until *up*, recording every batch offered."""
        body = json.loads(request.content)
        bodies.append(body["steps"])
        if not up:
            return httpx.Response(503)
        last = body["steps"][-1]["step_id"]
        receipt = dict(stored=True, last_batch=body["batch"], last_step_id=last)
        return httpx.Response(200, json=receipt)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="count", promptId="p1")
    grok.user(path, "count")
    grok.assistant(path, _text("part"))
    grok.user(path, "queued")
    grok.hook("user_prompt_submit", path, prompt="queued", promptId="p2")
    assert [step["message"] for step in bodies[0]] == ["count", "part", "queued"]

    up = True
    grok.hook("stop_cancelled", path, promptId="p1", cancelledBy="user")
    assert bodies[1] == bodies[0]


def test_saved_turn_entries_decode_with_and_without_a_prompt_id() -> None:
    """Three-part entries from earlier state still read; a bad id reads as none."""
    from ge_cli._workflow_cli import _grok_turns

    raw = [[0, 1.0, None], [1, 2.0, 3.0, "p"], [2, 3.0, None, 5], [3, 4.0, None, ""]]
    assert [(e.pos, e.stop_ts, e.prompt) for e in _grok_turns(raw)] == [
        (0, None, None),
        (1, 3.0, "p"),
        (2, None, None),
        (3, None, None),
    ]


@pytest.mark.parametrize(
    "old", ["x", "old", "gone " * 60, "new"], ids=["short", "same", "long", "identical"]
)
@pytest.mark.parametrize("prefix", [True, False])
def test_cut_replacement_survives_a_saved_cursor(
    grok: Grok, sent: list[Any], old: str, prefix: bool
) -> None:
    """A submit can see the cut before the reader sees the whole replacement."""
    from ge_cli._workflow_upload import upload

    path = grok.file()
    if prefix:
        grok.user(path, "first")
        grok.assistant(path, _text("first answer"))
        grok.hook("stop", path, reason="end_turn")
    grok.hook(
        "user_prompt_submit", path if prefix else None, prompt=old, promptId="first-id"
    )
    grok.user(path, old)
    grok.hook("pre_tool_use", path)
    grok.lines[path].pop()
    grok._flush_file(path)
    pos = path.stat().st_size
    grok.user(path, "new")
    grok.assistant(path, _text("new answer"))
    upload(
        dict(
            hookEventName="user_prompt_submit",
            sessionId=SID,
            transcriptPath=str(path),
            timestamp="2025-12-22T12:00:00Z",
            prompt="new",
            promptId="replacement-id",
        ),
        cli="grok",
        pos=pos,
    )
    grok.hook("stop", path, reason="end_turn", ts=1_770_000_000.0)
    before = ["first", "first answer"] if prefix else []
    assert [s["message"] for s in _steps(sent)] == [*before, old, "new", "new answer"]


def _switch_grok(grok: Grok, monkeypatch: pytest.MonkeyPatch, *, off: bool) -> None:
    """Place a tracing switch strictly between the fixture's hooks."""
    grok.now += 1
    monkeypatch.setattr(time, "time", lambda: grok.now)
    with state.tracing_switch(Path.cwd(), off=off):
        pass


@pytest.mark.parametrize("replacement", ["new", "old"])
def test_cut_unmarked_replacement_cannot_borrow_a_closed_turn(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    """Even a byte-identical user line cannot authorize a later private answer."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="old")
    grok.user(path, "old")
    grok.hook("stop_cancelled", path, reason="user_interrupt")
    _switch_grok(grok, monkeypatch, off=True)
    grok.lines[path].clear()
    grok.user(path, replacement)
    grok.assistant(path, _text("private"))
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == ["old"]


@pytest.mark.parametrize("already_read", [False, True])
def test_cut_private_prompt_does_not_hide_visible_replacement(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, already_read: bool
) -> None:
    """A visible submit at zero survives removal of the old mark at zero."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    grok.hook("user_prompt_submit", None, prompt="private")
    grok.user(path, "private")
    grok.hook("stop_cancelled", path, reason="user_interrupt")
    _switch_grok(grok, monkeypatch, off=False)
    if already_read:
        grok.hook("session_start", path, source="load")
    grok.lines[path].clear()
    grok._flush_file(path)
    grok.hook("user_prompt_submit", None, prompt="shown")
    grok.user(path, "shown")
    grok.assistant(path, _text("answer"))
    grok.hook("stop", path, reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == ["shown", "answer"]


def test_cut_before_first_read_cannot_reuse_a_late_old_hook(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old enabled submit arriving after replacement must not match by position."""
    path = grok.file()
    old_time = grok.now
    _switch_grok(grok, monkeypatch, off=True)
    grok.user(path, "<user_query>\nprivate\n</user_query>")
    grok.assistant(path, _text("hidden"))
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt="deleted", ts=old_time)
    grok.hook("stop_cancelled", path, ts=old_time + 0.5, reason="user_interrupt")
    grok.hook("session_end", path, reason="shutdown")
    assert not sent


def test_cut_at_zero_before_the_next_hook_keeps_no_old_position(
    grok: Grok, sent: list[Any]
) -> None:
    """After a read of an empty file a restart must not restore the cancelled mark."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="gone")
    grok.user(path, "gone")
    grok.hook("stop_cancelled", path, reason="user_interrupt")
    grok.lines[path].clear()
    grok._flush_file(path)
    grok.hook("session_start", path, source="load")
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["offset"] == 0
    assert not row.get("turns") and not row.get("carried")
    grok.user(path, "visible")
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == ["gone", "visible", "reply"]


def test_cut_rewind_then_server_rewind_replays_only_surviving_turns(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A two-turn rewind retains the prefix once and a 409 rereads from zero."""
    accepted: list[str] = []
    restored = False

    def handle(request: httpx.Request) -> httpx.Response:
        """Restore an empty server once after receiving the replacement."""
        nonlocal restored
        body = json.loads(request.content)
        if not restored and any(s["message"] == "after" for s in body["steps"]):
            restored = True
            accepted.clear()
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        for step in body["steps"]:
            assert step["step_id"] == len(accepted) + 1
            accepted.append(step["message"])
        return httpx.Response(
            200,
            json=dict(
                last_batch=body["batch"], last_step_id=len(accepted), stored=True
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    path = grok.file()
    for prompt in ("keep", "remove one", "remove two"):
        grok.hook("user_prompt_submit", path, prompt=prompt)
        grok.user(path, prompt)
        grok.assistant(path, _text("ok"))
        grok.hook("stop", path, reason="end_turn")
    del grok.lines[path][2:]
    grok._flush_file(path)
    grok.hook("user_prompt_submit", path, prompt="replace")
    grok.user(path, "replace")
    grok.assistant(path, _text("ok"))
    grok.hook("stop", path, reason="end_turn")
    assert accepted == [
        "keep",
        "ok",
        "remove one",
        "ok",
        "remove two",
        "ok",
        "replace",
        "ok",
    ]
    grok.hook("user_prompt_submit", path, prompt="after")
    grok.user(path, "after")
    grok.assistant(path, _text("finished"))
    grok.hook("stop", path, reason="end_turn")
    assert accepted == ["keep", "ok", "replace", "ok", "after", "finished"]


@pytest.mark.parametrize("mode", ["lost", "unsent", "split", "reset", "mutable"])
def test_cut_pending_batch_does_not_consume_the_replacement(
    grok: Grok, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Recover the old receipt without resending removed bytes or skipping new ones."""
    stored: list[str] = []
    last_batch = 0
    failed = False

    def handle(request: httpx.Request) -> httpx.Response:
        """Drop the request or its response, optionally after a 413 split."""
        nonlocal last_batch, failed
        body = json.loads(request.content)
        if not failed and mode == "split" and len(body["steps"]) > 1:
            return httpx.Response(413)
        fresh = body["batch"] > last_batch
        if fresh and (failed or mode in ("lost", "split")):
            last_batch = body["batch"]
            for step in body["steps"]:
                assert step["step_id"] == len(stored) + 1
                if step["message"] == "prefix reply" and mode != "mutable":
                    assert step["observation"]["results"] == [
                        {"source_call_id": "call1", "content": "saved output"}
                    ]
                stored.append(step["message"])
        if not failed:
            failed = True
            raise httpx.ReadError("network dropped")
        return httpx.Response(
            200,
            json=dict(last_batch=last_batch, last_step_id=len(stored), stored=fresh),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    path = grok.file()
    grok.user(path, "prefix")
    if mode == "mutable":
        grok.assistant(path, _text("mutable" * 40))
        grok.hook("pre_tool_use", path)
    else:
        grok.assistant(path, _text("prefix reply"), _call("call1", "Read", path="f"))
        grok.hook("post_tool_use", None, toolUseId="call1", toolResult="saved output")
        grok.user(path, "cancelled" * 40)
        grok.hook("stop_cancelled", path, reason="user_interrupt")
    assert failed
    if mode != "mutable":
        assert len(_result_files(Path.cwd())) == 1
    if mode == "reset":
        state.write_state(
            state.marker(Path.cwd()), {"boundaries": [state._ALL_PAST, grok.now]}
        )
    if mode == "mutable":
        grok.rewrite_last(path, _text("prefix reply"))
        grok.hook("stop", path, reason="end_turn")
    else:
        grok.lines[path].pop()
        grok._flush_file(path)
    grok.hook("user_prompt_submit", path, prompt="next")
    grok.user(path, "next")
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    prefix = [] if mode == "reset" else ["prefix", "prefix reply"]
    if mode == "lost":
        prefix.append("cancelled" * 40)
    assert stored == [*prefix, "next", "reply"]
    assert _result_files(Path.cwd()) == []


def test_cut_detector_preserves_stream_queue_compact_and_resume_batches(
    grok: Grok, sent: list[Any]
) -> None:
    """Keep ordinary streaming, double Enter, appended compaction and resume intact."""
    path = grok.file()
    grok.user(path, "first")
    grok.assistant(path, _text("partial"))
    grok.hook("pre_tool_use", path)
    grok.rewrite_last(path, _text("whole"))
    grok.hook("stop", path, reason="end_turn")
    grok.user(path, "wait")
    grok.user(path, "send now")
    grok.assistant(path, _text("done"))
    grok.hook("stop", path, reason="end_turn")
    grok.user(path, "send now")
    grok.hook("user_prompt_submit", path, prompt="next")
    grok.user(path, "next")
    grok.assistant(path, _text("ok"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    grok.hook("session_start", path, source="load")
    grok.user(path, "resumed")
    grok.assistant(path, _text("answer"))
    grok.hook("stop", path, reason="end_turn")
    assert [
        (b["batch"], b["reopen"], [s["message"] for s in b["steps"]])
        for route, b in sent
        if route == "batches"
    ] == [
        (1, False, ["first"]),
        (2, False, ["whole"]),
        (3, False, ["wait", "send now", "done"]),
        (4, False, ["send now"]),
        (5, False, ["next", "ok"]),
        (6, True, []),
        (7, False, ["resumed", "answer"]),
    ]


def test_cut_detector_keeps_a_late_reply_without_an_intervening_switch(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switches before a stopped prompt cannot suppress its late reply."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt="ordinary")
    grok.user(path, "ordinary")
    grok.hook("stop", path, reason="end_turn")
    grok.assistant(path, _text("late"))
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == ["ordinary", "late"]


def test_cut_late_first_submit_does_not_replay_an_uploaded_prompt(
    grok: Grok, sent: list[Any]
) -> None:
    """A late original submit at byte zero is not a second submission."""
    path = grok.file()
    grok.user(path, "original")
    grok.hook("pre_tool_use", path)
    grok.hook("user_prompt_submit", None, prompt="original")
    grok.assistant(path, _text("answer"))
    grok.hook("stop", path, reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == ["original", "answer"]


def _submit_after_write(grok: Grok, path: Path, prompt: str) -> None:
    """Process the detached hook after Grok writes the prompt at the captured size."""
    from ge_cli._workflow_upload import upload

    pos = path.stat().st_size
    grok.user(path, prompt)
    grok.now += 1
    upload(
        dict(
            hookEventName="user_prompt_submit",
            sessionId=SID,
            transcriptPath=str(path),
            timestamp=datetime.fromtimestamp(grok.now, tz=UTC).isoformat(),
            prompt=prompt,
        ),
        cli="grok",
        pos=pos,
    )


def test_cut_held_prompt_cannot_lend_its_mark_to_a_private_neighbor(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remove an unseen turn's obsolete binding even if the cursor never advanced."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    grok.user(path, "private")
    _switch_grok(grok, monkeypatch, off=False)
    _submit_after_write(grok, path, "removed")
    grok.hook("stop_cancelled", path, reason="user_interrupt")
    grok.lines[path].pop()
    grok._flush_file(path)
    _submit_after_write(grok, path, "new")
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    assert "private" not in json.dumps(sent)


def test_cut_deleted_prompt_at_shared_boundary_leaves_no_mark(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removed second submit at the first user's end cannot reveal the first."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    grok.user(path, "private")
    _switch_grok(grok, monkeypatch, off=False)
    _submit_after_write(grok, path, "visible")
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    del grok.lines[path][1:]
    grok._flush_file(path)
    grok.hook("session_end", path, reason="shutdown")
    assert "private" not in json.dumps(sent)


def test_cut_submit_before_adjacent_user_waits_for_its_own_line(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A submit at EOF cannot be discarded on a mismatch with the preceding user."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt="first")
    grok.user(path, "first")
    grok.hook("stop_cancelled", path, reason="user_interrupt")
    grok.hook("user_prompt_submit", path, prompt="queued")
    grok.user(path, "queued")
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == ["first", "queued", "reply"]


def test_cut_detector_keeps_a_reply_seen_before_the_switch(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An already observed assistant record is not an ambiguous new continuation."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="visible")
    grok.user(path, "visible")
    grok.assistant(path, _text("started"))
    grok.hook("pre_tool_use", path)
    grok.rewrite_last(path, _text("complete"))
    payload = json.dumps(
        dict(
            hookEventName="stop",
            reason="end_turn",
            sessionId=SID,
            transcriptPath=str(path),
            timestamp=datetime.fromtimestamp(grok.now + 0.5, tz=UTC).isoformat(),
        )
    ).encode()
    argv, raw = _run_hook_through_entry(
        monkeypatch, ["workflow", "hook", "grok", "--capture-pos"], payload
    )
    _switch_grok(grok, monkeypatch, off=True)
    _run_detached_worker(monkeypatch, argv, raw)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == ["visible", "complete"]


@pytest.mark.parametrize("cut", [False, True])
def test_cut_missing_neighbor_cannot_hide_verified_visible_submit(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, cut: bool
) -> None:
    """The new submit matches its own text despite an adjacent missing hook."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    grok.user(path, "private")
    _switch_grok(grok, monkeypatch, off=False)
    if cut:
        _submit_after_write(grok, path, "removed")
        grok.hook("stop_cancelled", path, reason="user_interrupt")
        grok.lines[path].pop()
        grok._flush_file(path)
    _submit_after_write(grok, path, "visible")
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    expected = ["removed", "visible", "reply"] if cut else ["visible", "reply"]
    assert [s["message"] for s in _steps(sent)] == expected


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("text", ["next", "private"])
def test_cut_next_submit_cannot_release_previous_private_line(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, late: bool, text: str
) -> None:
    """Before Grok appends anything, the new submit is at the private user's end."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    private_time = grok.now + 0.5
    grok.user(path, "private")
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", path, prompt=text)
    assert not sent
    if late:
        grok.hook("user_prompt_submit", None, prompt="private", ts=private_time)
    grok.user(path, text)
    grok.assistant(path, _text("reply"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == [text, "reply"]


@pytest.mark.parametrize("mark", ["text", "held", "bound"])
@pytest.mark.parametrize(
    "replacement", ["longer", "shorter", "unchanged", "textless", "textless_end"]
)
def test_cut_unread_reply_across_switch(
    grok: Grok,
    sent: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    mark: str,
    replacement: str,
) -> None:
    """A Stop inside or beyond the replacement cannot authorize a private reply."""
    from ge_cli import _workflow_upload

    path = grok.file()
    grok.user(path, "prefix")
    if mark == "held":
        grok.assistant(path, _text("waiting"), _call("c", "Read", path="a.txt"))
        grok.hook("pre_tool_use", path)
    else:
        grok.assistant(path, _text("done"))
        grok.hook("stop", path, reason="end_turn")
    grok.hook("user_prompt_submit", path, prompt="same")
    grok.user(path, "same")
    if mark != "text":
        grok.hook("pre_tool_use", path)
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert (
        type(row["grok_marks"][-1]) is {"text": str, "held": list, "bound": int}[mark]
    )
    grok.assistant(path, _text("visible reply"))
    size = path.stat().st_size
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("stop", path, reason="end_turn", pos=size)
    _switch_grok(grok, monkeypatch, off=True)
    if replacement != "unchanged":
        del grok.lines[path][2:]
        grok._flush_file(path)
        if replacement == "textless":
            grok.hook("user_prompt_submit", path)
        grok.user(path, "same")
        if replacement == "textless_end":
            assert path.stat().st_size < size
            grok.hook("user_prompt_submit", path)
        reply = {
            "longer": "a longer private reply",
            "shorter": "private",
            "textless": "private reply",
            "textless_end": "private reply",
        }
        grok.assistant(path, _text(reply[replacement]))
        if replacement == "textless_end":
            assert path.stat().st_size == size
        grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    _switch_grok(grok, monkeypatch, off=False)
    before = len(_steps(sent))
    grok.hook("session_end", path, reason="shutdown")
    expected = ["visible reply"] if replacement == "unchanged" else []
    if replacement == "unchanged" and mark != "bound":
        expected.insert(0, "same")
    assert [s["message"] for s in _steps(sent)[before:]] == expected


def test_cut_held_submit_expires_when_its_line_disappears(
    grok: Grok, sent: list[Any]
) -> None:
    """A held submit cannot mark a replacement cancelled before any switch."""
    path = grok.file()
    grok.user(path, "prefix")
    grok.assistant(path, _text("waiting"), _call("c", "Read", path="a.txt"))
    grok.hook("user_prompt_submit", path, prompt="same", promptId="old")
    grok.user(path, "same")
    grok.hook("pre_tool_use", path)
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert isinstance(row["grok_marks"][-1], list)
    grok.lines[path].pop()
    grok._flush_file(path)
    grok.hook("pre_tool_use", path)
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert row["turns"] == []
    grok.user(path, "same")
    grok.assistant(path, _text("new"))
    grok.hook("stop_cancelled", path, promptId="old", cancelledBy="user")
    assert [s["message"] for s in _steps(sent)] == ["prefix", "waiting", "same", "new"]
    assert _marked(_steps(sent)) == []


@pytest.mark.parametrize("state_at_read", ["open", "late", "cut", "switched"])
def test_cut_waiting_submit_lifetime(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, state_at_read: str
) -> None:
    """Keep a pending append until a cut or a switch after its Stop."""
    path = grok.file()
    grok.user(path, "prefix")
    grok.assistant(path, _text("done"))
    grok.hook("stop", path, reason="end_turn")
    if state_at_read == "open":
        _switch_grok(grok, monkeypatch, off=True)
        _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", path, prompt="same", promptId="old")
    if state_at_read != "open":
        size = path.stat().st_size
        if state_at_read == "cut":
            grok.user(path, "same")
            size = path.stat().st_size
            grok.lines[path].pop()
            grok._flush_file(path)
        grok.hook("stop", path, reason="end_turn", pos=size)
    if state_at_read == "switched":
        _switch_grok(grok, monkeypatch, off=True)
        _switch_grok(grok, monkeypatch, off=False)
    grok.hook("pre_tool_use", path)
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    if state_at_read == "switched":
        _switch_grok(grok, monkeypatch, off=True)
    grok.user(path, "same")
    if state_at_read == "switched":
        _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    expected = ["prefix", "done"]
    if state_at_read != "switched":
        expected.append("same")
    assert [s["message"] for s in _steps(sent)] == expected
    assert bool(row["turns"]) == (state_at_read in {"open", "late"})


def test_cut_late_hook_for_different_text_does_not_replay_the_user(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late hook can reuse a removed prompt's position without another rewind."""
    from ge_cli import _workflow_upload

    path = grok.file()
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("user_prompt_submit", path, prompt="old", pos=0)
        grok.user(path, "old")
        grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    grok.lines[path].clear()
    grok._flush_file(path)
    grok.hook("pre_tool_use", path)
    grok.user(path, "new")
    grok.hook("pre_tool_use", path)
    grok.hook("user_prompt_submit", path, prompt="new", pos=0)
    grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    assert [s["message"] for s in _steps(sent)] == ["new"]


def test_cut_twice_keeps_the_second_identical_resubmit(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut can remove a stopped prompt and then its identical textless replacement."""
    from ge_cli import _workflow_upload

    path = grok.file()
    grok.user(path, "prefix")
    grok.assistant(path, _text("done"))
    start = path.stat().st_size
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("user_prompt_submit", path, prompt="same")
        grok.user(path, "same")
        grok.assistant(path, _text("gone"))
        grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    del grok.lines[path][2:]
    grok._flush_file(path)
    grok.hook("pre_tool_use", path)
    grok.user(path, "same")
    grok.hook("user_prompt_submit", path, pos=start)
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    grok.lines[path].pop()
    grok.user(path, "same")
    grok.assistant(path, _text("new"))
    grok.hook("user_prompt_submit", path, prompt="same", pos=start)
    grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    assert [s["message"] for s in _steps(sent)] == [
        "prefix",
        "done",
        "same",
        "same",
        "new",
    ]


def test_cut_textless_at_old_stop_cannot_release_a_private_reply(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old Stop and the replacement submit both measure the same user end."""
    from ge_cli import _workflow_upload

    path = grok.file()
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("user_prompt_submit", path, prompt="same")
        grok.user(path, "same")
        end = path.stat().st_size
        grok.hook("stop", path, reason="end_turn", pos=end)
    _switch_grok(grok, monkeypatch, off=True)
    grok.lines[path].clear()
    grok.user(path, "same")
    assert path.stat().st_size == end
    grok.hook("user_prompt_submit", path)
    grok.assistant(path, _text("private reply"), _call("c", "Read", path="secret"))
    grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert _steps(sent) == []


def test_cut_textless_neighbor_cannot_retire_the_previous_user_end(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """At a shared endpoint the older submit belongs to the preceding line."""
    from ge_cli import _workflow_upload

    path = grok.file()
    grok.user(path, "first")
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("user_prompt_submit", path, prompt="first")
        grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    _switch_grok(grok, monkeypatch, off=True)
    grok.hook("user_prompt_submit", path)
    grok.user(path, "private")
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == ["first"]


@pytest.mark.parametrize("read_between", [False, True])
def test_cut_stopped_submit_cannot_claim_a_private_resubmit(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, read_between: bool
) -> None:
    """A rewind before the first read must retire the old turn's submit."""
    from ge_cli import _workflow_upload

    path = grok.file()
    grok.user(path, "prefix")
    grok.assistant(path, _text("done"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("user_prompt_submit", path, prompt="same", promptId="old")
    grok.user(path, "same")
    grok.assistant(path, _text("original reply"))
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    del grok.lines[path][2:]
    grok._flush_file(path)
    if read_between:
        grok.hook("pre_tool_use", path)
    _switch_grok(grok, monkeypatch, off=True)
    grok.hook("user_prompt_submit", path, promptId="private")
    grok.user(path, "same")
    grok.assistant(path, _text("private reply"))
    grok.hook("stop", path, reason="end_turn", pos=path.stat().st_size)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == ["prefix", "done"]


@pytest.mark.parametrize("switched", [False, True])
@pytest.mark.parametrize("deliveries", [1, 2])
def test_cut_submit_without_text_at_shared_endpoint(
    grok: Grok,
    sent: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    switched: bool,
    deliveries: int,
) -> None:
    """A submit without text cannot identify either of two adjacent prompts."""
    path = grok.file()
    if switched:
        _switch_grok(grok, monkeypatch, off=True)
    grok.user(path, "first")
    pos = path.stat().st_size
    if switched:
        _switch_grok(grok, monkeypatch, off=False)
    grok.user(path, "second")
    grok.assistant(path, _text("reply"))
    for _ in range(deliveries):
        grok.hook("user_prompt_submit", path, pos=pos, promptId="p2")
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    expected = [] if switched else ["first", "second", "reply"]
    assert [s["message"] for s in _steps(sent)] == expected


@pytest.mark.parametrize("switched", [False, True])
def test_cut_submit_without_text_before_a_reply(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, switched: bool
) -> None:
    """A delayed submit at the end of a prompt cannot identify it without text."""
    path = grok.file()
    if switched:
        _switch_grok(grok, monkeypatch, off=True)
        _switch_grok(grok, monkeypatch, off=False)
    grok.user(path, "unverified")
    pos = path.stat().st_size
    grok.assistant(path, _text("reply"))
    grok.hook("user_prompt_submit", path, pos=pos)
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    expected = [] if switched else ["unverified", "reply"]
    assert [s["message"] for s in _steps(sent)] == expected


@pytest.mark.parametrize("event", ["stop", "stop_cancelled", "stop_failure"])
def test_cut_stop_size_before_worker_decides_what_a_switch_can_send(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """A replacement reply written after an empty Stop must stay private."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="same")
    grok.user(path, "same")
    grok.hook("pre_tool_use", path)
    size = path.stat().st_size
    payload = json.dumps(
        dict(
            hookEventName=event,
            reason="end_turn",
            sessionId=SID,
            transcriptPath=str(path),
            timestamp=datetime.fromtimestamp(grok.now + 0.5, tz=UTC).isoformat(),
        )
    ).encode()
    argv, raw = _run_hook_through_entry(
        monkeypatch, ["workflow", "hook", "grok", "--capture-pos"], payload
    )
    assert argv[-2:] == ["--pos", str(size)]
    _switch_grok(grok, monkeypatch, off=True)
    grok.assistant(path, _text("private"))
    _switch_grok(grok, monkeypatch, off=False)
    _run_detached_worker(monkeypatch, argv, raw)
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == ["same"]


@pytest.mark.parametrize("fingerprint", [True, False])
def test_cut_end_only_submit_at_shutdown_needs_matching_text(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, fingerprint: bool
) -> None:
    """A final user line with no reply needs proof that the end mark belongs to it."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    _switch_grok(grok, monkeypatch, off=False)
    grok.user(path, "unanswered")
    payload: dict[str, Any] = {"prompt": "unanswered"} if fingerprint else {}
    grok.hook("user_prompt_submit", path, **payload)
    grok.hook("stop_cancelled", path, reason="user_interrupt")
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == (
        ["unanswered"] if fingerprint else []
    )


def test_cut_first_read_after_stop_cannot_send_an_identical_private_reply(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The empty Stop predates the switch, even when the first read is delayed."""
    from ge_cli import _workflow_upload

    path = grok.file()
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("user_prompt_submit", None, prompt="same")
        grok.user(path, "same")
        grok.hook(
            "stop_cancelled", path, reason="user_interrupt", pos=path.stat().st_size
        )
    _switch_grok(grok, monkeypatch, off=True)
    grok.assistant(path, _text("private"))
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert "private" not in json.dumps(sent)


def test_cut_while_waiting_for_rewind_cannot_replay_replaced_prompt(
    grok: Grok, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 409 re-read must check marks against the bytes it will actually send."""
    path = grok.file()
    stored: list[str] = []
    rewound = False

    def handle(request: httpx.Request) -> httpx.Response:
        """Replace the newly submitted user line before returning a rewind."""
        nonlocal rewound
        body = json.loads(request.content)
        if not rewound and any(s["message"] == "visible" for s in body["steps"]):
            rewound = True
            stored.clear()
            grok.lines[path].pop()
            grok.user(path, "private")
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        for step in body["steps"]:
            assert step["step_id"] == len(stored) + 1
            stored.append(step["message"])
        return httpx.Response(
            200,
            json=dict(last_batch=body["batch"], last_step_id=len(stored), stored=True),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    _switch_grok(grok, monkeypatch, off=True)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt="first")
    grok.user(path, "first")
    grok.assistant(path, _text("answer"))
    grok.hook("stop", path, reason="end_turn")
    _submit_after_write(grok, path, "visible")
    assert rewound and stored == ["first", "answer"]


@pytest.mark.parametrize("same_position", [True, False])
def test_cut_old_submit_arriving_after_replacement_is_retired(
    grok: Grok, sent: list[Any], same_position: bool
) -> None:
    """A delayed removed hook can land on the new user's start or inside its reply."""
    path = grok.file()
    grok.user(path, "removed")
    grok.assistant(path, _text("answer"))
    pos = 0 if same_position else path.stat().st_size
    grok.user(path, "also gone")
    grok.hook("stop", path, reason="end_turn")
    grok.lines[path].clear()
    grok._flush_file(path)
    _submit_after_write(grok, path, "replacement")
    grok.assistant(path, _text("new answer" * 10))
    grok.hook("stop", path, reason="end_turn")
    grok.hook(
        "user_prompt_submit",
        path,
        prompt="removed" if same_position else "also gone",
        ts=grok.now - 4,
        pos=pos,
    )
    grok.hook("session_end", path, reason="shutdown")
    assert [s["message"] for s in _steps(sent)] == [
        "removed",
        "answer",
        "also gone",
        "replacement",
        "new answer" * 10,
    ]
    [(_, row)] = state.sessions(Path.cwd(), WORKFLOW)
    assert [turn[0] for turn in row["turns"]] == [0]


@pytest.mark.parametrize("cancel_again", [False, True])
def test_replacement_keeps_its_own_cancel_id(
    grok: Grok, sent: list[Any], cancel_again: bool
) -> None:
    """After a cut at zero, the replacement reply uses the new prompt ID."""
    path = grok.file()
    grok.hook("user_prompt_submit", None, prompt="old", promptId="p1")
    grok.user(path, "old")
    grok.hook("stop_cancelled", path, promptId="p1", cancelledBy="user")
    grok.lines[path].clear()
    grok._flush_file(path)
    grok.hook("user_prompt_submit", None, prompt="new", promptId="p2")
    grok.user(path, "new")
    grok.assistant(path, _text("part"))
    if cancel_again:
        grok.hook("stop_cancelled", path, promptId="p2", cancelledBy="user")
    else:
        grok.hook("stop", path, promptId="p2", reason="end_turn")
    assert [s["message"] for s in _steps(sent)] == ["old", "new", "part"]
    assert _marked(_steps(sent)) == (["part"] if cancel_again else [])


@pytest.mark.parametrize(
    ("prompt", "record"),
    [
        (
            "Explain this XML: <user_query>hello</user_query>",
            "<user_query>\nExplain this XML: <user_query>hello</user_query>\n"
            "</user_query>",
        ),
        (
            "/trace-form Explain this XML: <user_query>hello</user_query>",
            "<user_query>\n/trace-form Explain this XML: "
            "<user_query>hello</user_query>\n"
            "</user_query>\n<manually_attached_skills>\n"
            "The user has manually attached the following skills to their message.\n"
            "These skills contain specific instructions or workflows that the user "
            "wants you to follow for this request.\n"
            "Only read the files if needed, the full skill content is inlined here.\n\n"
            "Skill Name: trace-form\nPath: /home/.grok/skills/trace-form/SKILL.md\n"
            "SKILL.md content:\n[[after]] use the synthetic prompt.\n\n"
            "**ARGUMENTS:** Explain this XML: <user_query>hello</user_query>\n"
            "</manually_attached_skills>",
        ),
        (
            "Explain this XML: <user_query>hello</user_query>",
            "Explain this XML: <user_query>hello</user_query>",
        ),
        (
            "[Image #1]  Explain this XML: <user_query>hello</user_query>",
            "[Image]\n<image_files>\nThe following images were provided by the user "
            "and saved to disk for future use:\n1. /project/assets/image.png\n\n"
            "These files can be read with tools, copied to other locations, or "
            "attached to subagents using the file_attachments parameter.\n"
            "</image_files>\n<user_query>\n[Image #1]  Explain this XML: "
            "<user_query>hello</user_query>\n</user_query>",
        ),
        ("Explain <user_query>", "<user_query>\nExplain <user_query>\n</user_query>"),
        ("Explain </user_query>", "<user_query>\nExplain </user_query>\n</user_query>"),
        (
            "[[after]] ordinary control",
            "<user_query>\n[[after]] ordinary control\n</user_query>",
        ),
        (
            "hello</user_query>private",
            "<user_query>\nhello</user_query>private\n</user_query>",
        ),
        (
            "<user_query>hello</user_query>",
            "<user_query>\n<user_query>hello</user_query>\n</user_query>",
        ),
        (
            "/trace-form [[after]] invoke skill",
            "<user_query>\n/trace-form [[after]] invoke skill\n</user_query>\n"
            "<manually_attached_skills>\nSkill Name: trace-form\n"
            "SKILL.md content:\nUse the synthetic prompt.\n</manually_attached_skills>",
        ),
        (
            "[Image #1] ",
            "[Image]\n<image_files>\n1. /project/assets/image.png\n</image_files>\n"
            "<user_query>\n[Image #1] \n</user_query>",
        ),
        (
            "[Image #1]  [[after]] describe swatch",
            "[Image]\n<image_files>\n1. /project/assets/image.png\n</image_files>\n"
            "<user_query>\n[Image #1]  [[after]] describe swatch\n</user_query>",
        ),
    ],
    ids=[
        "literal",
        "literal-skill",
        "whole",
        "literal-image",
        "open",
        "close",
        "ordinary",
        "inline",
        "tags",
        "skill",
        "image-only",
        "image",
    ],
)
def test_cut_submit_matches_query_with_attached_metadata(
    grok: Grok,
    sent: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    record: str,
) -> None:
    """Metadata outside the submitted query preserves visibility and the cancel ID."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt=prompt, promptId="p1")
    grok.user(path, record)
    grok.assistant(path, _text("part"))
    grok.hook("stop_cancelled", path, promptId="p1", cancelledBy="user")
    assert [s["message"] for s in _steps(sent)] == [record, "part"]
    assert _marked(_steps(sent)) == ["part"]


@pytest.mark.parametrize(
    "private",
    [
        "Explain this XML: <user_query>hello</user_query>",
        "<user_query>hello</user_query>",
        "hello</user_query>private",
        "hello\n</user_query>\nprivate",
    ],
)
@pytest.mark.parametrize("textless", [False, True])
def test_cut_literal_tags_cannot_borrow_the_inner_submit(
    grok: Grok,
    sent: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    textless: bool,
    private: str,
) -> None:
    """A rewound visible submit cannot match a private prompt's literal XML."""
    from ge_cli import _workflow_upload

    path = grok.file()
    with monkeypatch.context() as m:
        m.setattr(_workflow_upload, "_flush", lambda *_: (None, False))
        grok.hook("user_prompt_submit", None, prompt="hello")
        grok.user(path, "<user_query>\nhello\n</user_query>")
        # Equal Stop sizes leave the submit text as the distinguishing evidence.
        padding = "x" * (len(json.dumps(private)) - 2)
        grok.assistant(path, _text("visible" + padding))
        size = path.stat().st_size
        grok.hook("stop", path, reason="end_turn", pos=size)
    _switch_grok(grok, monkeypatch, off=True)
    grok.lines[path].clear()
    if textless:
        grok.hook("user_prompt_submit", None)
    grok.user(path, f"<user_query>\n{private}\n</user_query>")
    grok.assistant(path, _text("private text"))
    assert path.stat().st_size == size
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("session_end", path, reason="shutdown")
    assert not _steps(sent)


@pytest.mark.parametrize(
    "record",
    [
        "<user_query>\nshown\n</user_query>\n<user_query>\nprivate\n</user_query>",
        "<user_query>\nprivate\n</user_query>\n<user_query>\nshown\n</user_query>",
        "</user_query>\nprivate\n<user_query>\nshown",
    ],
    ids=["first", "last", "reversed"],
)
def test_cut_ambiguous_query_cannot_authorize_a_private_record(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """A matching fragment cannot identify a record with multiple or reversed tags."""
    path = grok.file()
    _switch_grok(grok, monkeypatch, off=True)
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt="shown")
    grok.user(path, record)
    grok.assistant(path, _text("hidden"))
    grok.hook("stop", path, reason="end_turn")
    grok.hook("session_end", path, reason="shutdown")
    assert not sent


def test_cut_larger_old_stop_cannot_authorize_a_unique_position(
    grok: Grok, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled submit can be the only mark at a shorter private replacement."""
    path = grok.file()
    old = "deleted" * 30
    old_time = grok.now
    grok.user(path, f"<user_query>\n{old}\n</user_query>")
    old_size = path.stat().st_size
    _switch_grok(grok, monkeypatch, off=True)
    grok.lines[path].clear()
    grok.user(path, "<user_query>\nprivate\n</user_query>")
    grok.assistant(path, _text("hidden"))
    assert path.stat().st_size < old_size
    _switch_grok(grok, monkeypatch, off=False)
    grok.hook("user_prompt_submit", None, prompt=old, ts=old_time)
    grok.hook("stop_cancelled", path, ts=old_time + 0.5, pos=old_size)
    grok.hook("session_end", path, reason="shutdown")
    assert not sent


def _turn(grok: Grok, path: Path, prompt: str, sid: str = SID) -> None:
    """One whole turn: its prompt, a reply that names it, and its stop."""
    grok.hook("user_prompt_submit", path, sid=sid, prompt=prompt)
    grok.user(path, prompt)
    grok.assistant(path, _text(f"{prompt} done"))
    grok.hook("stop", path, sid=sid, reason="end_turn")


def _fork(grok: Grok, parent: Path, *, marked: bool = True) -> Path:
    """Copy *parent*'s log into a new session, as grok 2.0.25 does before its hooks."""
    path = grok.file(OTHER_SID, slug="another-worktree")
    grok.lines[path] = list(grok.lines[parent])
    grok._flush_file(path)
    if marked:
        mark = grok.home / "agent-host" / "sessions" / OTHER_SID / "grok-fork"
        mark.parent.mkdir(parents=True)
        mark.write_text(parent.stem)
    return path


def _forked_messages(sent: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """What the fork's own session sent."""
    mine = [item for item in sent if item[1].get("session") == OTHER_SID]
    return [step["message"] for step in _steps(mine)]


@pytest.mark.parametrize("seen", [True, False])
def test_a_fork_sends_only_its_own_steps(
    grok: Grok, sent: list[tuple[str, dict[str, Any]]], seen: bool
) -> None:
    """The parent's turns stay out, also when its own session was never traced."""
    parent = grok.file()
    if seen:
        _turn(grok, parent, "parent")
    else:
        grok.user(parent, "parent")
        grok.assistant(parent, _text("parent done"))
    path = _fork(grok, parent)
    grok.hook("session_start", path, sid=OTHER_SID, source="load")
    assert _forked_messages(sent) == []
    _turn(grok, path, "fork", OTHER_SID)
    _turn(grok, path, "again", OTHER_SID)
    grok.hook("session_end", path, sid=OTHER_SID)
    assert _forked_messages(sent) == ["fork", "fork done", "again", "again done"]
    assert sent[-1] == ("end", {"run": OTHER_SID})


def test_a_fork_made_during_a_turn_leaves_the_running_reply_out(
    grok: Grok, sent: list[tuple[str, dict[str, Any]]]
) -> None:
    """Grok 2.0.25 copied that reply with text its parent's log did not have."""
    parent = grok.file()
    grok.user(parent, "parent")
    path = _fork(grok, parent)
    call = {"type": "tool_use", "id": "call-1", "name": "Shell", "input": {}}
    grok.assistant(parent, call)
    grok.assistant(path, _text("running it"), call)
    _turn(grok, path, "fork", OTHER_SID)
    assert _forked_messages(sent) == ["fork", "fork done"]


@pytest.mark.parametrize("missing", ["mark", "parent log"])
def test_a_fork_that_cannot_be_compared_drops_nothing(
    grok: Grok, sent: list[tuple[str, dict[str, Any]]], missing: str
) -> None:
    """Without the parent's name or log, a copied turn may be new, so it is sent."""
    parent = grok.file()
    _turn(grok, parent, "parent")
    path = _fork(grok, parent, marked=missing != "mark")
    if missing == "parent log":
        parent.unlink()
    grok.hook("session_start", path, sid=OTHER_SID, source="load")
    _turn(grok, path, "fork", OTHER_SID)
    assert _forked_messages(sent) == ["parent", "parent done", "fork", "fork done"]


def test_a_fork_given_the_same_prompt_as_its_parent_keeps_its_turn(
    grok: Grok, sent: list[tuple[str, dict[str, Any]]]
) -> None:
    """A script can send both on with the same words, and the replies can match too."""
    parent = grok.file()
    _turn(grok, parent, "parent")
    path = _fork(grok, parent)
    _turn(grok, parent, "go on")
    grok.user(path, "go on")
    grok.hook("session_start", path, sid=OTHER_SID, source="load")
    grok.hook(
        "user_prompt_submit",
        path,
        sid=OTHER_SID,
        prompt="go on",
        pos=len(b"".join(grok.lines[parent][:2])),
    )
    grok.assistant(path, _text("go on done"))
    grok.hook("stop", path, sid=OTHER_SID, reason="end_turn")
    assert _forked_messages(sent) == ["go on", "go on done"]


def test_a_fork_first_seen_late_keeps_its_earlier_turns(
    grok: Grok, sent: list[tuple[str, dict[str, Any]]]
) -> None:
    """Turns the fork had before its hooks were trusted are its own."""
    parent = grok.file()
    _turn(grok, parent, "parent")
    path = _fork(grok, parent)
    grok.user(path, "unseen")
    grok.assistant(path, _text("unseen done"))
    _turn(grok, path, "seen", OTHER_SID)
    assert _forked_messages(sent) == ["unseen", "unseen done", "seen", "seen done"]


def test_a_fork_closed_without_a_prompt_sends_nothing(
    grok: Grok, sent: list[tuple[str, dict[str, Any]]]
) -> None:
    """A log that holds only the copy starts no session and ends no run."""
    parent = grok.file()
    _turn(grok, parent, "parent")
    path = _fork(grok, parent)
    before = len(sent)
    grok.hook("session_start", path, sid=OTHER_SID, source="load")
    grok.hook("session_end", path, sid=OTHER_SID)
    assert len(sent) == before


@pytest.mark.parametrize("into_copy", [False, True])
def test_a_forks_rewind_and_replay_never_bring_the_copy_back(
    grok: Grok, monkeypatch: pytest.MonkeyPatch, into_copy: bool
) -> None:
    """After `/rewind`, a server that lost the session gets the fork's turns alone."""
    counts: dict[str, int] = {}
    kept: list[str] = []
    lost = False

    def accept(request: httpx.Request) -> httpx.Response:
        """Count steps per session, and forget the fork once when it says "last"."""
        nonlocal lost
        body = json.loads(request.content)
        texts = [step["message"] for step in body["steps"]]
        if not lost and "last" in texts:
            lost = True
            kept.clear()
            counts.clear()
            return httpx.Response(
                409, json={"detail": {"last_batch": 0, "last_step_id": 0}}
            )
        if body["session"] == OTHER_SID:
            kept.extend(texts)
        for step in body["steps"]:
            assert step["step_id"] == counts.get(body["session"], 0) + 1
            counts[body["session"]] = step["step_id"]
        return httpx.Response(
            200,
            json=dict(
                stored=True,
                last_batch=body["batch"],
                last_step_id=counts.get(body["session"], 0),
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    parent = grok.file()
    _turn(grok, parent, "one")
    _turn(grok, parent, "two")
    path = _fork(grok, parent)
    _turn(grok, path, "fork", OTHER_SID)
    del grok.lines[path][2 if into_copy else 4 :]
    grok._flush_file(path)
    _turn(grok, path, "instead", OTHER_SID)
    assert kept == ["fork", "fork done", "instead", "instead done"]
    _turn(grok, path, "last", OTHER_SID)
    assert kept == ["instead", "instead done", "last", "last done"]
