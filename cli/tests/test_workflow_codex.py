"""Codex sessions reach their workflow live, from made-up logs and hook payloads."""

from __future__ import annotations

import json
import os
import site
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _entry, _push, _workflow
from ge_cli import _workflow_state as state
from ge_cli.main import app
from ge_cli_core.claude_code_projection import TracingPeriods
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
OTHER = "87654321-4321-4321-8321-cba987654321"
KEY = "mapped-workflow-fixture-key"
HOOK = "-PE -m ge_cli workflow hook codex"
LEAD = "01a29d36-484f-7ef2-8da9-5c324aa3c1ee"
CHILD = "01a29d36-6187-7620-a9b4-fc03c745e5fb"
GRANDCHILD = "01a29d36-6ad2-7d10-a529-a58fe9a19498"


class Codex:
    """A scratch Codex home whose logs and hook payloads match 0.179.0's shapes."""

    def __init__(self, home: Path) -> None:
        """Use *home* as the Codex folder."""
        self.home = home
        self.ordinals: dict[Path, int] = {}
        self.second = 16

    def file(self, name: str, rewind: str = "") -> Path:
        """The log Codex would keep for *name*, or the one a rewind starts."""
        tail = f"_{rewind}" if rewind else ""
        folder = self.home / "sessions" / "2026" / "12" / "22"
        return folder / f"rollout-2026-12-22T10-05-16-{name}{tail}.jsonl"

    def write(self, path: Path, *records: tuple[str, dict[str, Any]]) -> None:
        """Append complete records."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as log:
            for kind, payload in records:
                ordinal = self.ordinals.get(path, 0)
                self.ordinals[path] = ordinal + 1
                record = dict(
                    timestamp=f"2026-12-22T10:05:{self.second}.000Z",
                    ordinal=ordinal,
                    type=kind,
                    payload=payload,
                )
                log.write(json.dumps(record) + "\n")

    def open(self, path: Path, name: str, parent: str | None = None) -> None:
        """Write the record every log starts with."""
        meta = dict(id=name, session_id=LEAD, cli_version="0.179.0")
        if parent:
            meta["parent_thread_id"] = parent
        self.write(path, ("session_meta", meta))

    def turn(self, path: Path, prompt: str, answer: str) -> None:
        """Write one finished turn of 15 tokens."""
        self.write(path, _said("user", prompt), _said("assistant", answer))
        usage = {"input_tokens": 10, "output_tokens": 5, "cached_input_tokens": 0}
        self.write(path, ("token_usage_record", {"usage": usage}))
        self.write(path, ("event_msg", {"type": "token_count", "info": None}))

    def hook(self, kind: str, path: Path | None, agent: str = "", **extra: Any) -> None:
        """Deliver one hook; Codex names the lead as the session of every child."""
        from ge_cli._workflow_upload import upload

        event = dict(
            hook_event_name=kind,
            session_id=LEAD,
            transcript_path=str(path) if path else None,
        )
        if agent:
            event["agent_id"] = agent
        upload({**event, **extra}, cli="codex")


def _said(role: str, text: str) -> tuple[str, dict[str, Any]]:
    """One message record."""
    content = [{"type": "output_text", "text": text}]
    return "response_item", {"type": "message", "role": role, "content": content}


def _answer_check(
    monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, Any]
) -> None:
    """Stand in for the server that `connect` asks about the workflow and its key."""

    def answer(request: httpx.Request) -> httpx.Response:
        """Reply to the check alone."""
        assert (request.method, request.url.path) == (
            "GET",
            f"/api/workflows/{WORKFLOW}",
        )
        return httpx.Response(status, json=body)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )


@pytest.fixture
def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Codex:
    """Connect a scratch project and give it an empty Codex home."""
    project = tmp_path / "project"
    (project / ".se").mkdir(parents=True)
    (project / ".se" / "workflow.json").write_text(
        json.dumps({"workflow_id": WORKFLOW})
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for name in (
        *PROVIDER_CREDENTIAL_ENV_NAMES,
        "SE_WORKFLOW_ID",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
        "PYTHONUSERBASE",
    ):
        monkeypatch.delenv(name, raising=False)
    # Python works its user folder out once and keeps it here.
    monkeypatch.setattr(site, "USER_BASE", str(tmp_path / "user"))
    _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
    for workflow in (WORKFLOW, OTHER):
        key = state.key_path(workflow)
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text(KEY)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    _answer_check(monkeypatch, 200, {"workflow_id": WORKFLOW, "name": "Research"})
    return Codex(tmp_path / "codex")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture requests behind a server that keeps each session's step count."""
    requests: list[tuple[str, dict[str, Any]]] = []
    counts: dict[str, int] = {}
    batches: dict[str, int] = {}

    def accept(request: httpx.Request) -> httpx.Response:
        """Accept batches and ends as the platform does."""
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        assert request.url.path.split("/")[-2] == WORKFLOW
        requests.append((route, body))
        if route == "end":
            return httpx.Response(200, json={"run_id": str(uuid4()), "ended_at": "now"})
        stored = body["batch"] > batches.get(body["session"], 0)
        batches[body["session"]] = max(body["batch"], batches.get(body["session"], 0))
        for step in body["steps"] if stored else ():
            assert step["step_id"] == counts.get(body["session"], 0) + 1
            counts[body["session"]] = step["step_id"]
        return httpx.Response(
            200,
            json=dict(
                stored=stored,
                last_batch=batches[body["session"]],
                last_step_id=counts.get(body["session"], 0),
            ),
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    return requests


def _shown(sent: list[tuple[str, dict[str, Any]]], session: str) -> list[str]:
    """Every message the page has for *session*."""
    return [
        step["message"]
        for route, body in sent
        if route == "batches" and body["session"] == session
        for step in body["steps"]
    ]


def test_prompt_written_during_the_wait_goes_out_with_its_wake(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex logs the prompt just after its hook, inside the reader's one second."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    monkeypatch.setattr(
        time, "sleep", lambda seconds: codex.write(path, _said("user", "made-up ask"))
    )
    codex.hook("UserPromptSubmit", path)
    assert _shown(sent, LEAD) == ["made-up ask"]
    [(_, body)] = sent
    assert (body["cli"], body["run"], body["parent_session"]) == ("codex", LEAD, None)
    assert "total_tokens" not in body


def test_turn_is_sent_with_its_tokens_and_the_exit_ends_the_run(
    codex: Codex, sent: list[Any]
) -> None:
    """A stop sends the turn and leaves the run open until the session ends."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", f"answer {KEY}")
    codex.hook("Stop", path)
    [(route, body)] = sent
    assert (route, body["total_tokens"], body["agent_version"]) == (
        "batches",
        15,
        "0.179.0",
    )
    assert KEY not in json.dumps(body)
    codex.turn(path, "more", "done")
    codex.hook("SessionEnd", path)
    assert sent[1][1]["total_tokens"] == 30
    assert sent[2] == ("end", {"run": LEAD})


def test_children_are_live_under_their_real_parent(
    codex: Codex, sent: list[Any]
) -> None:
    """A grandchild's hooks name the lead, so its parent comes from its own log."""
    lead, child, grand = (codex.file(n) for n in (LEAD, CHILD, GRANDCHILD))
    codex.open(lead, LEAD)
    codex.hook("SessionStart", lead, source="startup")
    codex.open(child, CHILD, LEAD)
    codex.turn(child, "child ask", "child answer")
    codex.hook("PostModelRequest", child, CHILD)
    assert _shown(sent, CHILD) == ["child ask", "child answer"]
    codex.open(grand, GRANDCHILD, CHILD)
    codex.turn(grand, "grand ask", "grand answer")
    codex.hook("SubagentStart", grand, GRANDCHILD)
    parents = {b["session"]: b["parent_session"] for r, b in sent if r == "batches"}
    assert parents == {LEAD: None, CHILD: LEAD, GRANDCHILD: CHILD}
    assert not [body for route, body in sent if route == "end"]

    codex.turn(grand, "last ask", "last answer")
    codex.hook("SubagentStop", child, GRANDCHILD, agent_transcript_path=str(grand))
    assert _shown(sent, GRANDCHILD)[-1] == "last answer"
    assert [body for route, body in sent if route == "end"] == [
        {"run": LEAD, "cli": "codex", "session": GRANDCHILD}
    ]


def test_grandchild_first_read_while_off_keeps_its_parent(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log names the parent on its first line, read long before the first send."""
    off = datetime.fromisoformat("2026-12-22T10:05:00Z").timestamp()
    periods = TracingPeriods((off, off + 30))
    monkeypatch.setattr(state, "off_periods", lambda project: periods)
    grand = codex.file(GRANDCHILD)
    codex.open(grand, GRANDCHILD, CHILD)
    codex.write(grand, ("event_msg", {"type": "thread_settings_applied"}))
    codex.hook("PostToolUse", grand, GRANDCHILD)
    assert not sent
    codex.second = 45
    for name, parent in ((LEAD, None), (CHILD, LEAD)):
        path = codex.file(name)
        codex.open(path, name, parent)
        codex.write(path, ("event_msg", {"type": "task_started"}))
        codex.turn(path, "public", "answer")
        codex.hook("PostToolUse", path, name if parent else "")
    codex.write(grand, ("event_msg", {"type": "task_started"}))
    codex.turn(grand, "ask", "answer")
    codex.hook("PostToolUse", grand, GRANDCHILD)
    assert _shown(sent, GRANDCHILD) == ["ask", "answer"]
    parents = {b["session"]: b["parent_session"] for r, b in sent if r == "batches"}
    assert parents == {LEAD: None, CHILD: LEAD, GRANDCHILD: CHILD}


def test_subagent_of_a_private_turn_stays_private(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It starts after tracing came back, so only its parent's log can tell."""
    off = datetime.fromisoformat("2026-12-22T10:05:12Z").timestamp()
    periods = TracingPeriods((off, off + 10))
    monkeypatch.setattr(state, "off_periods", lambda project: periods)
    started = ("event_msg", {"type": "task_started"})
    lead, child, later = (codex.file(n) for n in (LEAD, CHILD, GRANDCHILD))
    codex.second = 15
    codex.open(lead, LEAD)
    codex.write(lead, started, _said("user", "private"))
    codex.second = 24
    codex.hook("PostModelRequest", lead)
    for path, name, second in ((child, CHILD, 25), (later, GRANDCHILD, 40)):
        codex.second = second
        codex.open(path, name, LEAD)
        codex.write(path, started)
        codex.turn(path, f"task at {second}", f"work at {second}")
        codex.second += 5
        codex.write(lead, started)
        codex.turn(lead, f"next at {codex.second}", "answer")
        codex.hook("PostToolUse", path, name)
    codex.hook("Stop", lead)
    assert _shown(sent, LEAD) == ["next at 30", "answer", "next at 45", "answer"]
    assert _shown(sent, CHILD) == []
    assert _shown(sent, GRANDCHILD) == ["task at 40", "work at 40"]


def test_subagent_of_a_refused_parent_stays_private(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parent's turns are never saved, so nothing shows the prompt was public."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def accept(request: httpx.Request) -> httpx.Response:
        """Refuse the lead's batches and store any other."""
        body = json.loads(request.content)
        sent.append((request.url.path.split("/")[-1], body))
        if body["session"] == LEAD:
            return httpx.Response(422)
        step = body["steps"][-1]["step_id"]
        return httpx.Response(
            200, json=dict(stored=True, last_batch=body["batch"], last_step_id=step)
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    off = datetime.fromisoformat("2026-12-22T10:05:12Z").timestamp()
    periods = TracingPeriods((off, off + 10))
    monkeypatch.setattr(state, "off_periods", lambda project: periods)
    started = ("event_msg", {"type": "task_started"})
    lead, child = codex.file(LEAD), codex.file(CHILD)
    for second, text in ((11, "public"), (15, "private")):
        codex.second = second
        if second == 11:
            codex.open(lead, LEAD)
        codex.write(lead, started)
        codex.turn(lead, text, f"{text} answer")
    codex.second = 24
    codex.hook("PostModelRequest", lead)
    codex.open(child, CHILD, LEAD)
    codex.write(child, started)
    codex.turn(child, "private task", "private work")
    codex.hook("PostToolUse", child, CHILD)
    codex.hook("Stop", lead)
    assert _shown(sent, LEAD)[:2] == ["public", "public answer"]
    assert _shown(sent, CHILD) == []


def test_subagent_of_a_parent_no_hook_named_stays_private(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hooks of a prompt typed while off name no log, so its own must not decide."""
    off = datetime.fromisoformat("2026-12-22T10:05:12Z").timestamp()
    periods = [TracingPeriods((off,))]
    monkeypatch.setattr(state, "off_periods", lambda project: periods[-1])
    started = ("event_msg", {"type": "task_started"})
    lead, child = codex.file(LEAD), codex.file(CHILD)
    codex.second = 15
    codex.open(lead, LEAD)
    codex.write(lead, started, _said("user", "private"))
    codex.hook("UserPromptSubmit", lead)
    periods.append(TracingPeriods((off, off + 10)))
    codex.second = 25
    codex.open(child, CHILD, LEAD)
    codex.write(child, started)
    codex.turn(child, "private task", "private work")
    codex.hook("PostToolUse", child, CHILD)
    codex.hook("Stop", lead)
    assert _shown(sent, CHILD) == []


def test_grandchild_of_an_older_codex_keeps_its_parent(
    codex: Codex, sent: list[Any]
) -> None:
    """An older log names the parent only inside its `source`."""
    grand = codex.file(GRANDCHILD)
    source = {"subagent": {"thread_spawn": {"parent_thread_id": CHILD, "depth": 2}}}
    meta = dict(id=GRANDCHILD, source=source)
    codex.write(grand, ("session_meta", meta))
    codex.turn(grand, "ask", "answer")
    codex.hook("SubagentStart", grand, GRANDCHILD)
    assert sent[0][1]["parent_session"] == CHILD


def test_child_is_sent_before_the_lead_file_is_known(
    codex: Codex, sent: list[Any]
) -> None:
    """Hooks approved mid-session can hear from a child first."""
    child, lead = codex.file(CHILD), codex.file(LEAD)
    codex.open(child, CHILD, LEAD)
    codex.turn(child, "child ask", "child answer")
    codex.hook("PostToolUse", child, CHILD)
    assert {body["session"] for _, body in sent} == {CHILD}
    codex.open(lead, LEAD)
    codex.turn(lead, "lead ask", "lead answer")
    codex.hook("Stop", lead)
    assert _shown(sent, LEAD) == ["lead ask", "lead answer"]
    assert _shown(sent, CHILD) == ["child ask", "child answer"]


def test_rewind_continues_in_the_new_file_without_repeats(
    codex: Codex, sent: list[Any]
) -> None:
    """Codex ends the session, then resumes the same id in a file of new records."""
    old, new = codex.file(LEAD), codex.file(LEAD, GRANDCHILD)
    codex.open(old, LEAD)
    codex.turn(old, "first", "one")
    codex.hook("Stop", old)
    codex.hook("SessionEnd", old)
    codex.ordinals[new] = 15
    codex.open(new, LEAD)
    codex.turn(new, "again", "two")
    codex.hook("SessionStart", new, source="resume")
    codex.hook("Stop", new)
    assert _shown(sent, LEAD) == ["first", "one", "again", "two"]
    assert sent[-1][1]["reopen"] is True
    assert sent[-1][1]["total_tokens"] == 30


@pytest.mark.parametrize("trouble", ["signed out", "server down"])
def test_rewind_sends_what_the_first_file_still_held(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    """Turns no hook could send before the rewind go out before the new file's."""
    old, new = codex.file(LEAD), codex.file(LEAD, GRANDCHILD)
    codex.open(old, LEAD)
    codex.turn(old, "first", "one")
    with monkeypatch.context() as broken:
        if trouble == "signed out":
            missing = codex.home / "auth.json"
            broken.setattr(_push, "login_path", lambda: missing)
        else:
            down = httpx.MockTransport(lambda request: httpx.Response(503))
            broken.setattr(_push, "client", lambda: httpx.Client(transport=down))
        codex.hook("Stop", old)
        codex.write(old, _said("user", "second"), _said("assistant", "interrupted"))
        codex.hook("SessionEnd", old)
    assert not sent
    codex.ordinals[new] = 15
    codex.open(new, LEAD)
    codex.hook("SessionStart", new, source="resume")
    codex.turn(new, "again", "two")
    codex.hook("Stop", new)
    # A hook delivered late still names the first file.
    codex.hook("PostToolUse", old)
    codex.turn(new, "more", "three")
    codex.hook("Stop", new)
    expected = ["first", "one", "second", "interrupted", "again", "two"]
    assert _shown(sent, LEAD) == [*expected, "more", "three"]
    assert sent[-1][1]["total_tokens"] == 45


def _compact(codex: Codex, path: Path) -> None:
    """Write a compaction: 44 tokens and nothing to show."""
    usage = {"input_tokens": 40, "output_tokens": 4, "cached_input_tokens": 0}
    codex.write(path, ("compacted", {}), ("token_usage_record", {"usage": usage}))
    codex.write(path, ("event_msg", {"type": "context_compacted"}))


@pytest.mark.parametrize("lost", [False, True])
def test_tokens_of_a_compaction_before_the_exit_reach_the_run(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """Usage with no step after it is sent, once, before the end."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", "answer")
    codex.hook("Stop", path)
    _compact(codex, path)
    if lost:
        with monkeypatch.context() as broken:
            down = httpx.MockTransport(lambda request: httpx.Response(503))
            broken.setattr(_push, "client", lambda: httpx.Client(transport=down))
            codex.hook("PostModelRequest", path)
    codex.hook("SessionEnd", path)
    [_, (route, body), end] = sent
    assert (route, body["batch"], body["steps"]) == ("batches", 2, [])
    assert body["total_tokens"] == 59
    assert end == ("end", {"run": LEAD})


def test_split_batch_counts_usage_that_has_no_step(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the rest of a split batch never arrives, the page must not lack tokens."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    _compact(codex, path)
    codex.turn(path, "ask", "answer")
    client = _push.client

    def split() -> httpx.Client:
        """Refuse more than one step at a time for size."""
        accept = client()._transport.handle_request
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda request: (
                    httpx.Response(413)
                    if len(json.loads(request.content).get("steps", [])) > 1
                    else accept(request)
                )
            )
        )

    monkeypatch.setattr(_push, "client", split)
    codex.hook("Stop", path)
    assert [body["total_tokens"] for _, body in sent] == [44, 59]


@pytest.mark.parametrize("dropped", [False, True])
def test_a_reply_cut_short_counts_zero_in_a_later_read(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch, dropped: bool
) -> None:
    """Codex's total and the turn's model outlive the read that saw them, also when a
    reset drops the batch they came with."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    usage = {"input_tokens": 10, "output_tokens": 5}
    info = {"total_token_usage": {"total_tokens": 15}, "last_token_usage": usage}
    counted = ("event_msg", {"type": "token_count", "info": info})
    codex.write(path, ("event_msg", {"type": "task_started"}))
    codex.write(path, ("turn_context", {"model": "made-up-model"}))
    codex.write(path, _said("user", "ask"), _said("assistant", "whole"), counted)
    with monkeypatch.context() as broken:
        if dropped:
            down = httpx.MockTransport(lambda request: httpx.Response(503))
            broken.setattr(_push, "client", lambda: httpx.Client(transport=down))
        codex.hook("Stop", path)
    if dropped:
        periods = TracingPeriods((-sys.float_info.max, 1.0))
        monkeypatch.setattr(state, "off_periods", lambda project: periods)
    codex.write(path, _said("assistant", "cut"), counted)
    codex.hook("UserPromptSubmit", path)
    step = sent[-1][1]["steps"][-1]
    assert (step["message"], step["model_name"]) == ("cut", "made-up-model")
    assert step["metrics"]["prompt_tokens"] == step["metrics"]["completion_tokens"] == 0
    assert sent[-1][1]["total_tokens"] == (0 if dropped else 15)


def test_reset_keeps_the_tokens_of_a_stored_compaction(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server stored a batch with no steps, but its reply was lost."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.write(path, ("event_msg", {"type": "task_started"}))
    codex.turn(path, "ask", "answer")
    codex.hook("Stop", path)
    _compact(codex, path)
    client = _push.client

    def lose(request: httpx.Request) -> httpx.Response:
        """Deliver the batch and drop the reply."""
        client()._transport.handle_request(request)
        raise httpx.ReadError("reply lost")

    with monkeypatch.context() as broken:
        dropped = httpx.MockTransport(lose)
        broken.setattr(_push, "client", lambda: httpx.Client(transport=dropped))
        codex.hook("PostModelRequest", path)
    periods = TracingPeriods((-sys.float_info.max, 1.0))
    monkeypatch.setattr(state, "off_periods", lambda project: periods)
    codex.write(path, ("event_msg", {"type": "task_started"}))
    codex.turn(path, "more", "done")
    codex.hook("Stop", path)
    assert _shown(sent, LEAD) == ["ask", "answer", "more", "done"]
    assert sent[-1][1]["total_tokens"] == 74


def test_clear_starts_its_own_run_and_a_late_end_closes_only_the_old_one(
    codex: Codex, sent: list[Any]
) -> None:
    """Each event acts on the session it names, whatever started since."""
    for name in (LEAD, CHILD):
        path = codex.file(name)
        codex.open(path, name)
        codex.turn(path, "ask", "answer")
        codex.hook("Stop", path, session_id=name)
    codex.hook("SessionEnd", codex.file(LEAD))
    assert [body for route, body in sent if route == "end"] == [{"run": LEAD}]
    assert {body["run"] for route, body in sent if route == "batches"} == {LEAD, CHILD}


def test_session_joins_the_run_lane_and_seat_its_terminal_names(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The variables beat the project file, and an exit leaves the named run open."""
    Path(".se/workflow.json").write_text(json.dumps({"workflow_id": OTHER}))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team-run")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "team-lane")
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "seat-1")
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", "answer")
    codex.hook("SessionEnd", path)
    batch, end = (body for _, body in sent)
    named = (batch["run"], batch["lane"], batch["seat"])
    assert named == ("team-run", "team-lane", "seat-1")
    assert end == dict(run="team-run", lane="team-lane", cli="codex", session=LEAD)


@pytest.mark.parametrize("case", ["other home", "link", "wrong name", "parent folder"])
def test_only_the_named_log_in_this_codex_home_is_read(
    codex: Codex, sent: list[Any], tmp_path: Path, case: str
) -> None:
    """A path outside this home, through a link, or of another session sends nothing."""
    real = codex.file(LEAD)
    if case == "other home":
        real = Codex(tmp_path / "second").file(LEAD)
    named = codex.file(CHILD) if case == "wrong name" else real
    if case == "link":
        named = Codex(tmp_path / "second").file(LEAD)
    codex.open(named, LEAD)
    codex.turn(named, "private", "private")
    if case == "link":
        real.parent.mkdir(parents=True)
        real.symlink_to(named)
    path = real if case != "wrong name" else named
    if case == "parent folder":
        path = Path(f"{codex.home}/sessions/../sessions/2026/12/22/{real.name}")
    codex.hook("Stop", path)
    assert not sent


def test_end_without_a_log_path_still_ends_the_run(
    codex: Codex, sent: list[Any]
) -> None:
    """Codex may send no path; the session id is enough to end what was sent."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", "answer")
    codex.hook("Stop", path)
    codex.hook("SessionEnd", None)
    assert sent[-1] == ("end", {"run": LEAD})


def test_end_of_an_unknown_session_sends_nothing(codex: Codex, sent: list[Any]) -> None:
    """A stray end creates no run."""
    codex.hook("SessionEnd", None)
    assert not sent


@pytest.mark.parametrize(
    "argv,cli", [(["workflow", "hook"], []), (["workflow", "hook", "codex"], ["codex"])]
)
def test_hook_name_reaches_the_uploader_from_both_start_paths(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], cli: list[str]
) -> None:
    """The fast start and the ordinary command pass the same name on."""
    launched: list[list[str]] = []
    monkeypatch.setattr(_entry, "_in_own_terminal", lambda server: True)
    monkeypatch.setattr(
        _entry.subprocess, "Popen", lambda args, **options: launched.append(args)
    )
    monkeypatch.setattr(sys, "argv", ["se", *argv])
    monkeypatch.setattr(_entry.time, "time", lambda: 7.5)
    _entry.main()
    assert CliRunner().invoke(app, argv).exit_code == 0
    worker = [sys.executable, "-PE", "-m", "ge_cli._workflow_upload"]
    assert launched == [[*worker, *cli, "--at=7.5"]] * 2


def _connect(*options: str) -> Any:
    """Connect the current project, answering the key prompt."""
    return CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW, *options], input=f"{KEY}\n"
    )


def test_connect_leaves_codex_alone_unless_asked(codex: Codex) -> None:
    """Connecting a project is not consent to change a person's Codex settings."""
    assert _connect().exit_code == 0
    assert not codex.home.exists()


def test_connect_adds_hooks_after_the_ones_already_there(codex: Codex) -> None:
    """Codex ties approval to a hook's place in its list, so ours goes last."""
    theirs = {"matcher": "x", "hooks": [{"type": "command", "command": "mine"}]}
    codex.home.mkdir()
    path = codex.home / "hooks.json"
    path.write_text(
        json.dumps({"description": "keep", "hooks": {"Stop": [theirs], "Other": [1]}})
    )
    path.chmod(0o640)
    result = _connect("--cli", "codex")
    assert result.exit_code == 0, result.output
    assert "/hooks" in result.output
    saved = json.loads(path.read_text())
    assert (saved["description"], saved["hooks"]["Other"]) == ("keep", [1])
    assert saved["hooks"]["Stop"][0] == theirs
    ours = {
        event: groups[-1]["hooks"][0]
        for event, groups in saved["hooks"].items()
        if event != "Other"
    }
    assert set(ours) == {
        "SessionStart",
        "UserPromptSubmit",
        "PostToolUse",
        "PostModelRequest",
        "Stop",
        "Interrupt",
        "SessionEnd",
        "SubagentStart",
        "SubagentStop",
    }
    from ge_cli._workflow_cli import hook_command

    command = hook_command("codex")
    assert {ev: hook["command"] for ev, hook in ours.items()} == {
        ev: f"{command} --session-start" if ev == "SessionStart" else command
        for ev in ours
    }
    waits = {
        event: hook["timeout"] for event, hook in ours.items() if "timeout" in hook
    }
    assert waits == {"SessionStart": 5, "Interrupt": 3, "SessionEnd": 3}
    assert path.stat().st_mode & 0o777 == 0o640
    assert not (codex.home / "config.toml").exists()

    before = path.read_bytes()
    assert _connect("--cli", "codex").exit_code == 0
    assert path.read_bytes() == before


def _stop_hooks(codex: Codex) -> list[Any]:
    """The groups of one event as Codex would read them."""
    return json.loads((codex.home / "hooks.json").read_text())["hooks"]["Stop"]


def test_hooks_run_the_python_that_connected_with_its_own_user_folder(
    codex: Codex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pip install --user` puts our package there, and a project could change it."""
    monkeypatch.setattr(sys, "executable", str(tmp_path / "my tools" / "python"))
    monkeypatch.setattr(site, "USER_BASE", None)
    monkeypatch.setenv("PYTHONUSERBASE", "my base")
    assert _connect("--cli", "codex").exit_code == 0
    [group] = _stop_hooks(codex)
    pinned = f"'{Path.cwd()}/my base'"
    command = f"PYTHONUSERBASE={pinned} '{tmp_path}/my tools/python' {HOOK}"
    assert group == {"hooks": [{"type": "command", "command": command}]}


def test_a_hook_keeps_the_user_folder_of_the_home_that_connected(
    codex: Codex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no setting, Python finds that folder from HOME, which a hook can get
    from another terminal."""
    show = "-c 'import site; print(site.getuserbase())'"

    def user_folder(python: str, home: Path) -> str:
        """The folder this start of Python uses under *home*."""
        env = {**os.environ, "HOME": str(home)}
        return subprocess.check_output(f"{python} {show}", shell=True, env=env).decode()

    monkeypatch.setattr(site, "USER_BASE", None)
    assert _connect("--cli", "codex").exit_code == 0
    [group] = _stop_hooks(codex)
    hook = group["hooks"][0]["command"].removesuffix("-m ge_cli workflow hook codex")
    connected = user_folder(sys.executable, tmp_path)
    assert user_folder(sys.executable, tmp_path / "other") != connected
    assert user_folder(hook, tmp_path / "other") == connected


def test_a_hook_loads_no_python_files_from_the_project(codex: Codex) -> None:
    """A terminal with `PYTHONPATH=.` would run a project's file before our code.
    The worker's own start is pinned by the test of both start paths above."""
    assert _connect("--cli", "codex").exit_code == 0
    [group] = _stop_hooks(codex)
    Path("ge_cli").mkdir()
    for name in ("sitecustomize.py", "ge_cli/__init__.py", "ge_cli/__main__.py"):
        Path(name).write_text("print('planted')")
    prefix = group["hooks"][0]["command"].removesuffix("workflow hook codex")
    chosen = {"PYTHONPATH": ".", "PYTHONHOME": "home", "PYTHONINSPECT": "1"}
    ran = subprocess.run(
        ["/bin/sh", "-c", f"{prefix} --help"],
        env={**os.environ, **chosen},
        capture_output=True,
        text=True,
    )
    assert (ran.returncode, ran.stderr) == (0, "")
    assert "The Standard Environments CLI" in ran.stdout
    assert "planted" not in ran.stdout


@pytest.mark.parametrize(
    "earlier",
    [
        [f"PYTHONUSERBASE= /old/python {HOOK}"],
        [f"PYTHONUSERBASE='/a b' '/old tools/python' {HOOK}"],
        [f"PYTHONUSERBASE= /old/python {HOOK}", f"PYTHONUSERBASE=/b /b/python {HOOK}"],
    ],
    ids=["plain", "quoted", "two"],
)
def test_connecting_again_replaces_our_own_entry_in_its_place(
    codex: Codex, earlier: list[str]
) -> None:
    """One entry is left, and the user's keep the places their approval is tied to."""
    before, after = ({"type": "command", "command": name} for name in ("a", "b"))
    ours = [
        {"type": "command", "command": command, "timeout": 9} for command in earlier
    ]
    groups = [{"hooks": [before]}, {"hooks": [ours[0], after]}]
    groups += [{"hooks": [extra]} for extra in ours[1:]] + [{"hooks": [after]}]
    codex.home.mkdir()
    (codex.home / "hooks.json").write_text(json.dumps({"hooks": {"Stop": groups}}))
    assert _connect("--cli", "codex").exit_code == 0
    command = f"PYTHONUSERBASE={site.USER_BASE} {sys.executable} {HOOK}"
    new = {**ours[0], "command": command}
    assert _stop_hooks(codex) == [
        {"hooks": [before]},
        {"hooks": [new, after]},
        *[{"hooks": []} for _ in ours[1:]],
        {"hooks": [after]},
    ]


def test_connect_leaves_commands_that_only_look_like_ours(codex: Codex) -> None:
    """A wrapper, another command and an unreadable one all belong to the user."""
    theirs = [
        {"type": "command", "command": command}
        for command in (
            "se workflow hook codex",
            f"/old/python {HOOK}",
            f"PYTHONPATH= /old/python {HOOK}",
            f"PYTHONUSERBASE= log /old/python {HOOK}",
            f"PYTHONUSERBASE= /old/python {HOOK} PYTHONPATH=",
            f"PYTHONUSERBASE= /old/python {HOOK.replace('-PE', '-P')}",
            f"PYTHONUSERBASE= /old/python {HOOK}'",
        )
    ]
    codex.home.mkdir()
    (codex.home / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [*theirs, {"type": "prompt"}]}]}})
    )
    assert _connect("--cli", "codex").exit_code == 0
    kept, ours = _stop_hooks(codex)
    assert kept == {"hooks": [*theirs, {"type": "prompt"}]}
    assert len(ours["hooks"]) == 1


def test_connect_keeps_a_linked_hooks_file_linked(codex: Codex, tmp_path: Path) -> None:
    """People keep this file in a dotfiles folder; the link must survive."""
    real = tmp_path / "dotfiles.json"
    real.write_text("{}")
    codex.home.mkdir()
    (codex.home / "hooks.json").symlink_to(real)
    assert _connect("--cli", "codex").exit_code == 0
    assert (codex.home / "hooks.json").is_symlink()
    assert len(json.loads(real.read_text())["hooks"]) == 9


@pytest.mark.parametrize(
    "raw", ["{oops", "[]", '{"hooks": []}', '{"hooks":{"Stop":1}}']
)
def test_connect_changes_nothing_when_the_hooks_file_is_unreadable(
    codex: Codex, raw: str
) -> None:
    """Refuse before writing the key or project, not halfway through."""
    codex.home.mkdir()
    (codex.home / "hooks.json").write_text(raw)
    key, project = state.key_path(WORKFLOW), Path(".se/workflow.json")
    key.write_text("old-key")
    project.write_text(json.dumps({"workflow_id": OTHER}))
    result = _connect("--cli", "codex")
    assert result.exit_code == 1
    assert "hooks.json" in result.output
    assert (codex.home / "hooks.json").read_text() == raw
    assert key.read_text() == "old-key"
    assert json.loads(project.read_text()) == {"workflow_id": OTHER}


def test_connect_says_when_only_the_hooks_failed(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project is connected and the hooks are not, and the message says both."""
    project = Path(".se/workflow.json")
    project.write_text(json.dumps({"workflow_id": OTHER}))
    replace = os.replace

    def refuse(source: str, target: Path) -> None:
        """Fail as a folder the user cannot write to does."""
        if Path(target).name == "hooks.json":
            raise PermissionError(13, "Permission denied", str(target))
        replace(source, target)

    with monkeypatch.context() as locked:
        locked.setattr(os, "replace", refuse)
        result = _connect("--cli", "codex")
    assert result.exit_code == 1
    assert f"Connected workflow Research ({WORKFLOW})" in result.output
    assert "codex hooks were not added" in result.output
    assert "trust each one" not in result.output
    assert json.loads(project.read_text()) == {"workflow_id": WORKFLOW}
    assert not list(codex.home.iterdir())


def test_connect_that_the_server_refuses_changes_nothing(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's check comes before the key, the project and the hooks."""
    _answer_check(monkeypatch, 403, {})
    key, project = state.key_path(WORKFLOW), Path(".se/workflow.json")
    key.write_text("old-key")
    project.write_text(json.dumps({"workflow_id": OTHER}))
    assert _connect("--cli", "codex").exit_code == 1
    assert key.read_text() == "old-key"
    assert json.loads(project.read_text()) == {"workflow_id": OTHER}
    assert not codex.home.exists()


def _edit_during_check(monkeypatch: pytest.MonkeyPatch, path: Path, text: str) -> None:
    """Have the user save *text* to *path* before the server's answer arrives."""
    verify = _workflow._verify_workflow

    def edit(*args: str) -> str:
        """Save first, then let the check finish."""
        path.write_text(text)
        return verify(*args)

    monkeypatch.setattr(_workflow, "_verify_workflow", edit)


def test_connect_keeps_hooks_added_while_the_server_answers(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writing back what was read before the check would drop the user's edit."""
    codex.home.mkdir()
    path = codex.home / "hooks.json"
    path.write_text("{}")
    theirs = {"hooks": [{"type": "command", "command": "mine"}]}
    _edit_during_check(monkeypatch, path, json.dumps({"hooks": {"Stop": [theirs]}}))
    assert _connect("--cli", "codex").exit_code == 0
    stop = json.loads(path.read_text())["hooks"]["Stop"]
    assert (len(stop), stop[0]) == (2, theirs)


def test_connect_leaves_a_hooks_file_broken_while_the_server_answers(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit saved halfway is reported and left as it is."""
    codex.home.mkdir()
    path = codex.home / "hooks.json"
    path.write_text("{}")
    _edit_during_check(monkeypatch, path, '{"hooks":')
    result = _connect("--cli", "codex")
    assert result.exit_code == 1
    assert "codex hooks were not added" in result.output
    assert path.read_text() == '{"hooks":'


def test_connect_that_cannot_write_the_project_adds_no_hooks(codex: Codex) -> None:
    """Hooks go last, so a failed connection never leaves them behind."""
    project = Path(".se/workflow.json")
    project.unlink()
    project.mkdir()
    assert _connect("--cli", "codex").exit_code == 1
    assert not codex.home.exists()


def test_connect_leaves_a_file_with_an_earlier_temporary_name_alone(
    codex: Codex,
) -> None:
    """A name built from the process number can already be someone's file."""
    codex.home.mkdir()
    other = codex.home / f".hooks.json.{os.getpid()}"
    other.write_text("theirs")
    assert _connect("--cli", "codex").exit_code == 0
    assert other.read_text() == "theirs"
    assert len(list(codex.home.iterdir())) == 2


def test_connect_names_the_hooks_file_when_its_link_loops(codex: Codex) -> None:
    """A loop in the Codex folder is not a fault of the project's own file."""
    codex.home.mkdir()
    hooks = codex.home / "hooks.json"
    hooks.symlink_to(hooks)
    result = _connect("--cli", "codex")
    assert result.exit_code == 1
    assert str(hooks) in result.output.replace("\n", "")
    assert "workflow.json" not in result.output


def test_connect_refuses_a_cli_it_cannot_set_up(codex: Codex) -> None:
    """An unknown name, or one with nothing to install, says so."""
    for name in ("unknown", "claude-code"):
        result = _connect("--cli", name)
        assert result.exit_code == 2
        assert "codex" in result.output
