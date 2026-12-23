"""`se workflow push` sends a run recorded elsewhere and ends it, once."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli.main import app
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
LEAD = "11111111-1111-4111-8111-111111111111"
THREAD = "22222222-2222-4222-8222-222222222222"
CHILD = "child1"


class Workflow:
    """The batches and end routes, counting each session's steps as the server does."""

    def __init__(self) -> None:
        """Start empty, accepting whole sessions."""
        self.steps: dict[tuple[str, str], list[int]] = {}
        self.batches: dict[tuple[str, str], int] = {}
        self.sent: list[dict] = []
        self.ends: list[dict] = []
        self.runs: set[tuple[str, str]] = set()
        self.most: int | None = None  # steps a batch may hold before a 413
        self.stores_left: int | None = None  # batches stored before the line drops

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Store the next batch once, repeat the counters for one already held."""
        body = json.loads(request.content)
        if request.url.path.endswith("/end"):
            self.ends.append(body)
            done = {"run_id": str(uuid4()), "ended_at": "2026-12-23T00:00:00Z"}
            return httpx.Response(200, json=done)
        key = (body["cli"], body["session"])
        held = self.steps.setdefault(key, [])
        last = self.batches.get(key, 0)
        stored = body["batch"] > last
        if stored:
            if self.most is not None and len(body["steps"]) > self.most:
                return httpx.Response(413, json={})
            if self.stores_left == 0:
                raise httpx.ConnectError("line dropped")
            assert body["batch"] == last + 1
            ids = [step["step_id"] for step in body["steps"]]
            assert ids == list(range(len(held) + 1, len(held) + 1 + len(ids)))
            held.extend(ids)
            last = self.batches[key] = body["batch"]
            self.sent.append(body)
            if self.stores_left is not None:
                self.stores_left -= 1
        run = (body.get("lane", "default"), body["run"])
        new_run, _ = run not in self.runs, self.runs.add(run)
        receipt = {"run_id": str(uuid4()), "session_id": str(uuid4())}
        receipt.update(stored=stored, last_batch=last, last_step_id=len(held))
        return httpx.Response(200, json={**receipt, "new_run": new_run})


def _write(path: Path, *records: dict) -> None:
    """Write one record per line, as each CLI's log holds them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def _claude(kind: str, text: str, at: str) -> dict:
    """A Claude Code record, a reply with its usage."""
    message = {"role": kind, "content": [{"type": "text", "text": text}]}
    if kind == "assistant":
        message.update(id=f"msg-{at}", model="claude-opus-5-6", stop_reason="end_turn")
        message["usage"] = {"input_tokens": 3, "output_tokens": 2}
    return {"type": kind, "message": message, "version": "2.1.354", "timestamp": at}


def _codex(kind: str, payload: dict, at: str) -> dict:
    """A Codex rollout record."""
    return {"timestamp": at, "ordinal": 0, "type": kind, "payload": payload}


def _said(role: str, text: str, at: str) -> dict:
    """A Codex message record."""
    content = [{"type": "output_text", "text": text}]
    message = {"type": "message", "role": role, "content": content}
    return _codex("response_item", message, at)


@pytest.fixture
def saved(tmp_path, monkeypatch) -> Path:
    """A connected project, and a run folder as each CLI wrote it on another day."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    for name in (*PROVIDER_CREDENTIAL_ENV_NAMES, "SE_WORKFLOW_RUN", "SE_WORKFLOW_LANE"):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
    key = state.key_path(WORKFLOW)
    key.parent.mkdir(parents=True)
    key.write_text("mapped-workflow-fixture-key")
    run = tmp_path / "saved"
    lead = run / ".claude" / "projects" / "-repo" / f"{LEAD}.jsonl"
    _write(
        lead,
        _claude("user", "plan it", "2026-12-20T09:00:00.000Z"),
        _claude("assistant", "planned", "2026-12-20T09:00:05.000Z"),
    )
    _write(
        lead.with_suffix("") / "subagents" / f"agent-{CHILD}.jsonl",
        _claude("user", "look", "2026-12-20T09:00:01.000Z"),
        _claude("assistant", "looked", "2026-12-20T09:00:02.000Z"),
    )
    meta = {"id": THREAD, "session_id": THREAD, "cli_version": "0.179.0"}
    _write(
        run
        / ".codex"
        / "sessions"
        / "2026"
        / "12"
        / "19"
        / f"rollout-a-{THREAD}.jsonl",
        _codex("session_meta", meta, "2026-12-19T23:00:00.000Z"),
        _said("user", "review it", "2026-12-19T23:00:01.000Z"),
        _said("assistant", "reviewed", "2026-12-19T23:00:02.000Z"),
        _codex(
            "event_msg",
            {"type": "token_count", "info": None},
            "2026-12-19T23:00:03.000Z",
        ),
    )
    return run


@pytest.fixture
def server(monkeypatch) -> Workflow:
    """Answer the command's requests."""
    workflow = Workflow()
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(workflow))
    )
    return workflow


def _push_run(*args: object):
    """Run `se workflow push` as a person would."""
    return CliRunner().invoke(app, ["workflow", "push", *map(str, args)])


EVERY_STEP_ONCE = {
    ("claude-code", LEAD): [1, 2],
    ("claude-code", CHILD): [1, 2],
    ("codex", THREAD): [1, 2],
}


def test_a_push_stopped_halfway_then_run_again_stores_each_step_once(saved, server):
    """A dropped line ends nothing, and the next push sends only what is missing."""
    server.most, server.stores_left = 1, 1  # one step a batch; drops after the first

    stopped = _push_run(saved, "--run", "old run")

    assert stopped.exit_code == 1
    assert "network error" in stopped.output
    assert server.ends == []  # a push that did not finish ends nothing

    server.stores_left = None
    again = _push_run(saved, "--run", "old run")

    assert again.exit_code == 0, again.output
    assert server.steps == EVERY_STEP_ONCE
    assert server.ends == [{"run": "old run"}]


def test_only_run_ended_sends_the_event_also_on_a_later_push(saved, server):
    """A plain push ends the run without an event; `--run-ended` adds it, later too."""
    first = _push_run(saved, "--run", "old run", "--lane", "mac")
    stored = len(server.sent)
    second = _push_run(saved, "--run", "old run", "--lane", "mac", "--run-ended")

    assert (first.exit_code, second.exit_code) == (0, 0), first.output + second.output
    assert "no event was sent" in first.output
    assert server.ends == [
        {"run": "old run", "lane": "mac"},
        {"type": "workflow.run.ended", "version": 1, "run": "old run", "lane": "mac"},
    ]
    assert len(server.sent) == stored  # sending again stores nothing


def test_every_batch_carries_the_earliest_step_time_of_the_pushed_files(saved, server):
    """The server can date the run from whichever batch happens to make it."""
    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert {body["started_at"] for body in server.sent} == {"2026-12-19T23:00:01+00:00"}


def test_the_output_says_when_the_lane_already_had_the_run(saved, server):
    """A reused run name takes the sessions in, and the person is told."""
    first = _push_run(saved, "--run", "old run")
    second = _push_run(saved, "--run", "old run")

    assert "already had" not in first.output
    assert "The lane already had a run named old run" in second.output
    assert "from live tracing or an earlier push" in second.output


def _every_agent(run: Path) -> None:
    """One session of Pi, Antigravity and Grok beside the two the run already has."""
    at = "2026-12-20T10:00:00.000Z"
    said = [{"type": "text", "text": "hi"}]
    _write(
        run / ".pi" / "agent" / "sessions" / "-repo" / f"t_{uuid4()}.jsonl",
        {"type": "session", "version": 3, "id": "pi-session", "timestamp": at},
        {
            "type": "message",
            "id": "e1",
            "parentId": None,
            "timestamp": at,
            "message": {"role": "user", "content": said},
        },
    )
    logs = run / ".gemini/antigravity-cli/brain/conversation/.system_generated/logs"
    record = {"created_at": at, "source": "user", "status": "DONE", "step_index": 1}
    for name, content in (("transcript", "cut"), ("transcript_full", "whole")):
        _write(
            logs / f"{name}.jsonl",
            {**record, "type": "USER_INPUT", "content": content},
        )
    _write(
        run / ".grok/agent-host/projects/repo/agent-transcripts/talk/talk.jsonl",
        {"role": "user", "message": {"content": said}},
    )


def test_each_agents_log_is_sent_under_the_id_its_hooks_use(saved, server):
    """A session traced live and then pushed has one id, so it is stored once."""
    _every_agent(saved)
    (saved / "notes.jsonl").write_text("{}\n")  # no CLI writes a session here

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert sorted(server.steps) == [
        ("antigravity", "conversation"),
        ("claude-code", LEAD),
        ("claude-code", CHILD),
        ("codex", THREAD),
        ("grok", "talk"),
        ("pi", "pi-session"),
    ]
    by_cli = {body["cli"]: body for body in server.sent}
    assert by_cli["antigravity"]["steps"][0]["message"] == "whole"
    parents = {body["session"]: body["parent_session"] for body in server.sent}
    assert parents[CHILD] == LEAD and parents[THREAD] is None


def test_a_rewound_codex_thread_is_one_session_across_its_logs(saved, server):
    """The further log of a rewind continues the first one's step numbers."""
    logs = saved / ".codex" / "sessions" / "2026" / "12" / "19"
    further = logs / f"rollout-b-{THREAD}_again.jsonl"
    _write(
        further,
        _codex(
            "session_meta",
            {"id": THREAD, "session_id": THREAD, "cli_version": "0.179.0"},
            "2026-12-19T23:05:00.000Z",
        ),
        _said("user", "once more", "2026-12-19T23:05:01.000Z"),
        _said("assistant", "done", "2026-12-19T23:05:02.000Z"),
    )

    result = _push_run(further, saved, "--run", "old run")  # newest named first

    assert result.exit_code == 0, result.output
    assert server.steps[("codex", THREAD)] == [1, 2, 3, 4]
    said = [
        s["message"] for b in server.sent if b["cli"] == "codex" for s in b["steps"]
    ]
    assert said == ["review it", "reviewed", "once more", "done"]


def test_a_time_nothing_can_read_does_not_stop_the_push(saved, server):
    """Live tracing sends such a line, so a push does too, and dates from the rest."""
    lead = next((saved / ".claude").rglob(f"{LEAD}.jsonl"))
    with lead.open("a") as log:
        log.write(json.dumps(_claude("user", "and then", "soon")) + "\n")

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert server.steps[("claude-code", LEAD)] == [1, 2, 3]
    assert {body["started_at"] for body in server.sent} == {"2026-12-19T23:00:01+00:00"}


def test_a_copied_file_is_pushed_once_the_agent_is_named(saved, server, tmp_path):
    """A file outside its CLI's folders is pushed only when `--cli` names the agent."""
    copy = tmp_path / "copied.jsonl"
    copy.write_bytes(next((saved / ".claude").rglob(f"{LEAD}.jsonl")).read_bytes())

    unnamed = _push_run(copy, "--run", "old run")
    named = _push_run(copy, "--run", "old run", "--cli", "claude-code")

    assert unnamed.exit_code == 1 and "pass --cli" in unnamed.output
    assert named.exit_code == 0, named.output
    assert list(server.steps) == [("claude-code", "copied")]


def test_two_files_of_one_session_are_refused_and_nothing_is_sent(saved, server):
    """Neither file is picked for the person, so neither is sent."""
    lead = next((saved / ".claude").rglob(f"{LEAD}.jsonl"))
    twin = lead.parent.parent / "-other" / lead.name
    twin.parent.mkdir()
    twin.write_bytes(lead.read_bytes())

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 1
    assert f"two logs of claude-code session {LEAD}" in result.output
    assert server.sent == [] and server.ends == []
