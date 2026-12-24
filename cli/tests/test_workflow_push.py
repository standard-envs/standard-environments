"""`se workflow push` sends a run recorded elsewhere and ends it, once."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_workflow_grok import OTHER_SID, SID, Grok, _fork, _text
from test_workflow_grok import _turn as _grok_turn
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli._workflow_upload import upload
from ge_cli.main import app
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
LEAD = "11111111-1111-4111-8111-111111111111"
THREAD = "22222222-2222-4222-8222-222222222222"
TRACED = "33333333-3333-4333-8333-333333333333"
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
            if (body.get("lane", "default"), body["run"]) not in self.runs:
                return httpx.Response(404, json={})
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
    # A push reads each CLI's `standardenvs.json`: never the developer's own.
    homes = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME", "PI_CODING_AGENT_DIR")
    for name in (*PROVIDER_CREDENTIAL_ENV_NAMES, *homes):
        monkeypatch.delenv(name, raising=False)
    for name in ("SE_WORKFLOW_RUN", "SE_WORKFLOW_LANE", "SE_WORKFLOW_SEAT"):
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


@pytest.mark.parametrize("named", [True, False])
def test_a_pi_log_straight_in_the_session_folder_is_pushed(saved, server, named):
    """Pi's hooks take such a log, so a push does too: named, or found in a folder."""
    at = "2026-12-20T10:00:00.000Z"
    said = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    sessions = saved / ".pi" / "agent" / "sessions"
    log = sessions / "2026-12-20T10-00-00_direct.jsonl"
    _write(
        log,
        {"type": "session", "version": 3, "id": "direct", "timestamp": at},
        {"type": "message", "id": "e1", "parentId": None, "message": said},
    )
    _write(sessions / "notes.jsonl", {})  # not a name Pi gives a session

    result = _push_run(log if named else saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert [name for cli, name in server.steps if cli == "pi"] == ["direct"]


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


def test_a_file_with_no_step_is_named_and_makes_no_session(saved, server, tmp_path):
    """A wrong .jsonl makes no run of its own, and no session beside the real ones."""
    wrong = tmp_path / "metrics.jsonl"
    _write(wrong, {"metric": "loss", "value": 0.1})
    given = (wrong, "--cli", "claude-code", "--run", "old run")

    alone = _push_run(*given)

    assert alone.exit_code == 1 and "nothing to send" in alone.output
    assert server.sent == [] and server.ends == []

    beside = _push_run(saved, *given)

    assert beside.exit_code == 0, beside.output
    assert "metrics.jsonl: no step to send" in beside.output
    assert server.steps == EVERY_STEP_ONCE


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


def _off(since: str, until: str) -> None:
    """Switch tracing off and on again in this project, at these times."""
    with pytest.MonkeyPatch.context() as patch:
        for at, off in ((since, True), (until, False)):
            now = datetime.fromisoformat(at).timestamp()
            patch.setattr(time, "time", lambda now=now: now)
            with state.tracing_switch(Path.cwd(), off=off):
                pass


def _hook(
    run: Path,
    monkeypatch,
    kind: str,
    name: str,
    log: Path,
    cli="claude-code",
    at: float | None = None,
    **more: str,
):
    """What the CLI calls while its session is traced into the run "old run"."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(run / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(run / ".codex"))
    monkeypatch.setenv("SE_WORKFLOW_RUN", "old run")
    event = {"hook_event_name": kind, "session_id": name, "transcript_path": str(log)}
    upload({**event, **more}, cli=cli, wait=True, at=at)


def _turn(log: Path, asked: str, answered: str, second: int) -> None:
    """Append one Claude turn at this second of 2026-12-20 09:00."""
    with log.open("a") as file:
        for kind, text, at in (("user", asked, 0), ("assistant", answered, 1)):
            when = f"2026-12-20T09:00:{second + at:02}.000Z"
            file.write(json.dumps(_claude(kind, text, when)) + "\n")


def _texts(server: Workflow, session: str) -> list[str]:
    """What the server stored of a session, in order."""
    sent = [body for body in server.sent if body["session"] == session]
    return [step["message"] for body in sent for step in body["steps"]]


def _lead(run: Path) -> Path:
    """The saved Claude session's own log."""
    return run / ".claude" / "projects" / "-repo" / f"{LEAD}.jsonl"


def _traced_with_a_turn_off(run: Path, monkeypatch) -> Path:
    """Turn one, and the sub-agent it ran, while tracing was off; turn two traced."""
    _off("2026-12-20T08:59:00+00:00", "2026-12-20T09:00:10+00:00")
    log = _lead(run)
    _turn(log, "and then", "done", 20)
    _hook(run, monkeypatch, "Stop", LEAD, log)
    return log


@pytest.mark.parametrize("dropped", [False, True])
def test_a_traced_session_gets_only_what_tracing_had_left_to_send(
    saved, server, monkeypatch, dropped
):
    """Each step is stored once, and nothing said while tracing was off is stored."""
    log = _traced_with_a_turn_off(saved, monkeypatch)
    assert _texts(server, LEAD) == ["and then", "done"]
    # After the last hook, with tracing on: another turn, a sub-agent of turn two
    # and one of that sub-agent's. "late" came of work begun while tracing was off.
    subagents = log.with_suffix("") / "subagents"
    spawn = _claude("assistant", "checked", "2026-12-20T09:00:23.000Z")
    call = {"type": "tool_use", "id": "c2", "name": "Agent", "input": {}}
    spawn["message"]["content"].append(call)
    _write(
        subagents / "agent-child2.jsonl",
        _claude("user", "check", "2026-12-20T09:00:22.000Z"),
        spawn,
    )
    _write(
        subagents / "agent-grand.jsonl",
        _claude("user", "deeper", "2026-12-20T09:00:24.000Z"),
        _claude("assistant", "found", "2026-12-20T09:00:25.000Z"),
    )
    (subagents / "agent-grand.meta.json").write_text('{"toolUseId": "c2"}')
    _write(
        subagents / "agent-late.jsonl",
        _claude("user", "late", "2026-12-20T09:00:12.000Z"),
        _claude("assistant", "later", "2026-12-20T09:00:13.000Z"),
    )
    _turn(log, "more", "finished", 30)
    # A folder lists in no set order: here a sub-agent comes before the one it ran in.
    listed = Path.glob
    monkeypatch.setattr(
        Path, "glob", lambda self, *a, **k: sorted(listed(self, *a, **k), reverse=True)
    )
    if dropped:
        server.most, server.stores_left = 1, 3  # two of Codex, one of this session
        assert _push_run(saved, "--run", "old run").exit_code == 1
        assert _texts(server, LEAD) == ["and then", "done", "more"]
        server.stores_left = None

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, LEAD) == ["and then", "done", "more", "finished"]
    assert _texts(server, "child2") == ["check", "checked"]
    assert _texts(server, "grand") == ["deeper", "found"]
    assert _texts(server, CHILD) == []  # it ran while tracing was off
    assert _texts(server, "late") == []
    assert "already had a run named old run" in result.output


def test_a_session_of_a_traced_run_pushed_under_another_name_goes_whole(
    saved, server, monkeypatch
):
    """Tracing kept nothing for that run, so the files are sent as they are."""
    _traced_with_a_turn_off(saved, monkeypatch)
    server.__init__()

    result = _push_run(saved, "--run", "another run")

    assert result.exit_code == 0, result.output
    assert _texts(server, LEAD) == ["plan it", "planned", "and then", "done"]


@pytest.mark.parametrize(
    "lane, typed, stored",
    [
        ("", ["--run", "old run "], {"run": "old run"}),
        ("team", ["--run", "old run", "--lane", " team "], {"lane": "team"}),
        ("", ["--run", "old run", "--lane", "  "], {"run": "old run"}),
    ],
    ids=["run", "lane", "blank-lane"],
)
def test_a_name_typed_with_spaces_still_reads_what_tracing_saved(
    saved, server, monkeypatch, lane, typed, stored
):
    """The server trims both names, so the logs reach the run tracing filled: what
    was said while tracing was off must stay out of it."""
    monkeypatch.setenv("SE_WORKFLOW_LANE", lane)
    log = _traced_with_a_turn_off(saved, monkeypatch)
    _turn(log, "more", "finished", 30)

    result = _push_run(saved, *typed)

    assert result.exit_code == 0, result.output
    assert _texts(server, CHILD) == []  # it ran while tracing was off
    assert _texts(server, LEAD) == ["and then", "done", "more", "finished"]
    assert server.ends == [{"run": "old run", **stored}]


def test_a_push_without_lane_follows_the_connected_lane(saved, server, monkeypatch):
    """Tracing filled the project's lane: what it left out must stay out of a push."""
    Path(".se").mkdir()
    Path(".se", "workflow.json").write_text(
        json.dumps({"workflow_id": WORKFLOW, "lane": "team"})
    )
    _traced_with_a_turn_off(saved, monkeypatch)

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, CHILD) == []  # it ran while tracing was off
    assert _texts(server, LEAD) == ["and then", "done"]
    assert server.ends == [{"run": "old run", "lane": "team"}]


def test_a_push_without_lane_reads_the_lane_of_the_logs_cli(saved, server, monkeypatch):
    """Tracing takes a lane from its own CLI's file: a push of those logs does too."""
    Path(".se").mkdir()
    Path(".se", "workflow.json").write_text(json.dumps({"workflow_id": WORKFLOW}))
    home = saved / ".claude"
    (home / "standardenvs.json").write_text(json.dumps({"lane": "team"}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))

    result = _push_run(_lead(saved), "--run", "old run")

    assert result.exit_code == 0, result.output
    assert server.ends == [{"run": "old run", "lane": "team"}]


def test_a_run_name_of_only_spaces_is_refused_before_anything_is_sent(saved, server):
    """No run to push into: said before a log is read or a batch leaves."""
    result = _push_run(saved, "--run", "  ")

    assert result.exit_code == 1
    assert "--run is empty" in result.output
    assert server.sent == [] and server.ends == []


def test_a_traced_session_with_off_periods_does_not_date_the_run(
    saved, server, monkeypatch
):
    """Its earliest step time is of a turn said while tracing was off."""
    _traced_with_a_turn_off(saved, monkeypatch)
    server.__init__()  # live tracing never reached it: the push makes the run

    result = _push_run(_lead(saved), "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, LEAD) == ["and then", "done"]
    assert [body.get("started_at") for body in server.sent] == [None]


def test_a_session_done_split_over_two_runs_is_pushed_into_neither(saved, monkeypatch):
    """Into either of them, the push would store part of the other one's work again."""
    runs: defaultdict[str, Workflow] = defaultdict(Workflow)  # one count per run
    transport = httpx.MockTransport(
        lambda request: runs[json.loads(request.content)["run"]](request)
    )
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(saved / ".claude"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", LEAD)
    log = _lead(saved)
    event = {"session_id": LEAD, "transcript_path": str(log)}
    upload({**event, "hook_event_name": "Stop"}, cli="claude-code", wait=True)
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0
    now = datetime.now(UTC).isoformat()  # after the `done`: it starts a second run
    with log.open("a") as file:
        for kind in ("user", "assistant"):
            file.write(json.dumps(_claude(kind, "next job", now)) + "\n")
    for kind in ("UserPromptSubmit", "Stop"):
        upload({**event, "hook_event_name": kind}, cli="claude-code", wait=True)
    names = [LEAD, f"{LEAD}-2"]
    assert sorted(runs) == names  # tracing split it
    live = {name: len(runs[name].sent) for name in names}

    for name in names:
        result = _push_run(saved, "--run", name)

        assert result.exit_code == 0, result.output
        assert f"claude-code session {LEAD} was not sent" in result.output
        pushed = runs[name].sent[live[name] :]
        assert [body["session"] for body in pushed] == [THREAD]  # never traced


def test_a_damaged_switch_history_stops_the_push_and_a_repaired_one_goes_on(
    saved, server, monkeypatch
):
    """Damaged, nobody can say what was said while off; repaired, tracing's saved
    place still says what the server holds."""
    log = _traced_with_a_turn_off(saved, monkeypatch)
    state.marker(Path.cwd()).write_text("not a history")

    damaged = _push_run(saved, "--run", "old run")

    assert damaged.exit_code == 1 and state.HISTORY_REPAIR in damaged.output
    assert [body["session"] for body in server.sent] == [LEAD]  # the live batch only

    _off("2026-12-20T09:00:40+00:00", "2026-12-20T09:00:40+00:00")
    _turn(log, "after repair", "fine", 50)
    repaired = _push_run(saved, "--run", "old run")

    assert repaired.exit_code == 0, repaired.output
    assert _texts(server, LEAD) == ["and then", "done", "after repair", "fine"]


def test_a_session_traced_only_while_off_makes_no_run(saved, server, monkeypatch):
    """Nothing of it may be sent, and the person is told so."""
    _off("2026-12-20T08:59:00+00:00", "2026-12-20T09:00:10+00:00")
    _hook(saved, monkeypatch, "SessionEnd", LEAD, _lead(saved))

    result = _push_run(_lead(saved), "--run", "old run")

    assert result.exit_code == 1
    assert "nothing to send" in result.output
    assert server.sent == [] and server.ends == []


def _thread(run: Path, name: str, parent: str | None, *turns: tuple[int, str]) -> Path:
    """A Codex thread's rollout naming its parent, with a turn at each second given."""
    meta = {"id": name, "session_id": TRACED, "cli_version": "0.179.0"}
    if parent:
        meta["parent_thread_id"] = parent
    records = [_codex("session_meta", meta, "2026-12-20T09:00:00.000Z")]
    for second, text in turns:
        at = f"2026-12-20T09:00:{second:02}.000Z"
        records += [
            _codex("event_msg", {"type": "task_started"}, at),
            _said("user", f"{text}?", at),
            _said("assistant", f"{text}.", at),
            _codex("event_msg", {"type": "task_complete"}, at),
        ]
    day = run / ".codex" / "sessions" / "2026" / "12" / "20"
    log = day / f"rollout-2026-12-20T09-00-00-{name}.jsonl"
    _write(log, *records)
    return log


def test_a_sub_agent_thread_of_a_traced_codex_session_is_read_as_traced_too(
    saved, server, monkeypatch
):
    """Its own log, never seen by a hook, hides what ran while tracing was off."""
    _off("2026-12-20T08:59:00+00:00", "2026-12-20T09:00:10+00:00")
    log = _thread(saved, TRACED, None, (1, "lead off"), (20, "lead on"))
    _hook(saved, monkeypatch, "Stop", TRACED, log, cli="codex")
    _thread(saved, "kidoff", TRACED, (2, "kid off"))
    _thread(saved, "kidlate", TRACED, (12, "kid late"))  # of work begun while off
    _thread(saved, "kidon", TRACED, (21, "kid on"))

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, TRACED) == ["lead on?", "lead on."]
    assert _texts(server, "kidon") == ["kid on?", "kid on."]
    assert _texts(server, "kidoff") == []
    assert _texts(server, "kidlate") == []


def test_a_sub_agent_further_down_follows_the_traced_session_above_it(
    saved, server, monkeypatch
):
    """Two levels below what was traced, nothing said while off is sent, nor what
    came of its own parent's turn begun while off."""
    _off("2026-12-20T09:00:10+00:00", "2026-12-20T09:00:15+00:00")
    log = _thread(saved, TRACED, None, (1, "lead"), (16, "lead later"))
    _hook(saved, monkeypatch, "Stop", TRACED, log, cli="codex")
    _thread(saved, "kid", TRACED, (2, "kid"), (12, "kid off"))
    # Its file lists before its parent's. At second 17 the traced session is in a
    # turn begun after tracing went on, its parent in one begun while off.
    _thread(saved, "grand", "kid", (3, "grand"), (12, "gone off"), (17, "came late"))

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, TRACED) == ["lead?", "lead.", "lead later?", "lead later."]
    assert _texts(server, "kid") == ["kid?", "kid."]
    assert _texts(server, "grand") == ["grand?", "grand."]
    assert "not among these files" not in result.output


def test_a_session_whose_way_up_leaves_the_files_goes_whole_and_is_named(
    saved, server, monkeypatch
):
    """Nobody can say whether tracing was off for it, so the command says which."""
    _off("2026-12-20T09:00:10+00:00", "2026-12-20T09:00:15+00:00")
    log = _thread(saved, TRACED, None, (1, "lead"))
    _hook(saved, monkeypatch, "Stop", TRACED, log, cli="codex")
    _thread(saved, "kid", "not-here", (12, "kid off"))
    _thread(saved, "grand", "kid", (13, "grand off"))

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, "kid") == ["kid off?", "kid off."]
    assert _texts(server, "grand") == ["grand off?", "grand off."]
    named = [line for line in result.output.splitlines() if "not among these" in line]
    assert sorted(line.split()[2] for line in named) == ["grand", "kid"]


def test_sessions_that_name_each_other_as_parent_are_still_sent(saved, server):
    """A circle in the parents ends the way up: no history, and nothing missing."""
    _thread(saved, "one", "two", (1, "one"))
    _thread(saved, "two", "one", (2, "two"))

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, "one") == ["one?", "one."]
    assert _texts(server, "two") == ["two?", "two."]
    assert "not among these files" not in result.output


def _signed_out() -> _push.Login:
    """What tracing finds when nobody is signed in: it keeps its notes, sends none."""
    raise _push.PushRefused("not signed in")


def test_a_traced_grok_session_keeps_which_turns_were_private(
    saved, server, monkeypatch
):
    """Grok's log dates nothing: only what its hooks saved says which turn was off."""
    monkeypatch.setenv("GROK_HOME", str(saved / ".grok"))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "old run")
    talk = saved / ".grok/agent-host/projects/repo/agent-transcripts/talk/talk.jsonl"
    talk.parent.mkdir(parents=True)
    talk.touch()

    def hook(name: str, second: int, **extra: str) -> None:
        """One Grok hook at this second."""
        event = {"hookEventName": name, "sessionId": "talk", **extra}
        event |= {"timestamp": f"2026-12-20T09:00:{second:02}+00:00"}
        upload({**event, "transcriptPath": str(talk)}, cli="grok", wait=True)

    def turn(second: int, text: str, tool: str = "") -> None:
        """A prompt, its records and tool result, and the turn's end."""
        hook("user_prompt_submit", second, prompt=f"{text}?")
        reply = [{"type": "text", "text": f"{text}."}]
        if tool:
            reply.append({"type": "tool_use", "id": "c1", "name": "Shell", "input": {}})
        with talk.open("a") as log:
            for role, content in (
                ("user", [{"type": "text", "text": f"{text}?"}]),
                ("assistant", reply),
            ):
                line = {"role": role, "message": {"content": content}}
                log.write(json.dumps(line) + "\n")
        if tool:
            used = {"toolName": "Shell", "toolUseId": "c1", "toolResult": tool}
            hook("post_tool_use", second + 1, **used)
        hook("stop", second + 2, reason="end_turn")

    with monkeypatch.context() as patch:
        patch.setattr(_push, "load_login", _signed_out)
        # Off until the second switch, so the first turn is private.
        with patch.context() as clock:
            now = datetime.fromisoformat("2026-12-20T09:00:00+00:00").timestamp()
            clock.setattr(time, "time", lambda: now)
            with state.tracing_switch(Path.cwd(), off=True):
                pass
        turn(1, "private")
        with patch.context() as clock:
            now = datetime.fromisoformat("2026-12-20T09:00:10+00:00").timestamp()
            clock.setattr(time, "time", lambda: now)
            with state.tracing_switch(Path.cwd(), off=False):
                pass
        turn(20, "public", tool="kept output")

    result = _push_run(talk, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, "talk") == ["public?", "public."]
    (answer,) = server.sent[-1]["steps"][-1]["observation"]["results"]
    assert "kept output" in answer["content"]


def test_a_traced_antigravity_session_is_released_by_the_idle_stop_it_kept(
    saved, server, monkeypatch, tmp_path
):
    """What followed a switch is held until an idle stop, which only hooks know of."""
    logs = tmp_path / ".gemini/antigravity-cli/brain/talk/.system_generated/logs"
    log = logs / "transcript_full.jsonl"
    log.parent.mkdir(parents=True)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "old run")

    def write(text: str, second: int) -> None:
        """One prompt at this second."""
        record = {"type": "USER_INPUT", "content": text, "status": "DONE"}
        record |= {"created_at": f"2026-12-20T09:00:{second:02}+00:00"}
        with log.open("a") as file:
            file.write(json.dumps({**record, "step_index": 1}) + "\n")

    def hook(kind: str, **fields: object) -> None:
        """One Antigravity hook."""
        event = {"hookEventName": kind, "transcriptPath": str(log), **fields}
        event |= {"conversationId": "talk", "rootConversationId": "talk"}
        event["cwd"] = str(Path.cwd())  # Antigravity runs its hooks elsewhere
        upload(event, cli="antigravity", wait=True)

    _off("2026-12-20T09:00:10+00:00", "2026-12-20T09:00:20+00:00")
    write("private", 15)
    with monkeypatch.context() as patch:
        patch.setattr(_push, "load_login", _signed_out)
        hook("Stop", fullyIdle=True)
        write("public", 25)
        hook("PostInvocation")

    result = _push_run(log, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, "talk") == ["public"]


def test_a_rewritten_copy_of_a_traced_log_is_read_from_its_start(
    saved, server, monkeypatch, tmp_path
):
    """A copy need not hold its records at the bytes tracing had reached."""
    log = _traced_with_a_turn_off(saved, monkeypatch)
    _turn(log, "more", "finished", 30)
    copy = tmp_path / "copy" / ".claude" / "projects" / "-repo" / f"{LEAD}.jsonl"
    copy.parent.mkdir(parents=True)
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    copy.write_text(
        "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines)
    )

    result = _push_run(copy, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, LEAD) == ["and then", "done", "more", "finished"]


@pytest.mark.parametrize("newest_first", [False, True])
def test_rollouts_in_two_day_folders_named_as_files_go_as_their_folder(
    saved, server, newest_first
):
    """A rewound thread is read from one root that holds all its logs."""
    sessions = saved / ".codex" / "sessions" / "2026" / "12"
    first = sessions / "19" / f"rollout-a-{THREAD}.jsonl"
    later = sessions / "20" / f"rollout-b-{THREAD}_again.jsonl"
    meta = {"id": THREAD, "session_id": THREAD, "cli_version": "0.179.0"}
    _write(
        later,
        _codex("session_meta", meta, "2026-12-20T01:00:00.000Z"),
        _said("user", "once more", "2026-12-20T01:00:01.000Z"),
        _said("assistant", "done", "2026-12-20T01:00:02.000Z"),
    )
    files = [later, first] if newest_first else [first, later]

    named = _push_run(*files, "--run", "old run")

    assert named.exit_code == 0, named.output
    assert _texts(server, THREAD) == ["review it", "reviewed", "once more", "done"]
    as_files = server.sent
    server.__init__()
    assert _push_run(saved / ".codex", "--run", "old run").exit_code == 0
    assert server.sent == as_files


@pytest.mark.parametrize("flags", [["--cli", "claude-code"], []])
def test_a_sub_agents_log_given_beside_its_lead_is_left_to_the_lead(
    saved, server, flags
):
    """A shell's `**/*.jsonl` names every log, and each session still goes once."""
    claude = saved / ".claude"
    workflows = (
        claude / "projects" / "-repo" / LEAD / "subagents" / "workflows" / "wf_1"
    )
    _write(
        workflows / "agent-wfa.jsonl",
        _claude("user", "scan", "2026-12-20T09:00:03.000Z"),
        _claude("assistant", "scanned", "2026-12-20T09:00:04.000Z"),
    )
    _write(workflows / "journal.jsonl", {"type": "started", "agentId": "wfa"})
    logs = sorted(claude.rglob("*.jsonl"), reverse=True)  # sub-agents before their lead

    result = _push_run(*logs, "--run", "old run", *flags)

    assert result.exit_code == 0, result.output
    assert server.steps == {
        ("claude-code", LEAD): [1, 2],
        ("claude-code", CHILD): [1, 2],
        ("claude-code", "wfa"): [1, 2],
    }


@pytest.mark.parametrize("folder", [False, True])
def test_a_sub_agents_log_given_without_its_lead_is_refused_by_name(
    saved, server, folder
):
    """By itself it would go up as a second session, under another id."""
    sub = next((saved / ".claude").rglob(f"agent-{CHILD}.jsonl")).resolve()

    given = sub.parent if folder else sub
    result = _push_run(given, "--run", "old run", "--cli", "claude-code")

    assert result.exit_code == 1
    assert str(sub) in result.output and f"{LEAD}.jsonl" in result.output
    assert server.sent == [] and server.ends == []


@pytest.mark.parametrize("named", [None, "builder"])
def test_the_seat_tracing_saved_stays_unless_one_is_given(
    saved, server, monkeypatch, named
):
    """Its first batch never arrived, so this push's makes the session and its seat."""
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "reviewer")
    server.stores_left = 0
    _hook(saved, monkeypatch, "Stop", LEAD, _lead(saved))
    monkeypatch.delenv("SE_WORKFLOW_SEAT")
    assert server.sent == []
    server.stores_left = None
    flags = ["--seat", named] if named else []

    result = _push_run(saved / ".claude", "--run", "old run", *flags)

    assert result.exit_code == 0, result.output
    seats = {body["session"]: body["seat"] for body in server.sent}
    assert seats == {LEAD: named or "reviewer", CHILD: named}


def test_a_traced_log_with_no_step_is_not_said_to_have_been_private(
    saved, server, monkeypatch
):
    """An empty log makes no run either, so the sentence holds for both."""
    _off("2026-12-20T08:59:00+00:00", "2026-12-20T09:00:10+00:00")
    log = _lead(saved)
    (log.with_suffix("") / "subagents" / f"agent-{CHILD}.jsonl").unlink()
    _write(log, {"type": "summary", "summary": "nothing yet", "leafUuid": "none"})
    _hook(saved, monkeypatch, "SessionEnd", LEAD, log)

    result = _push_run(log, "--run", "old run")

    assert result.exit_code == 1
    assert "the logs are empty, or it was said while tracing was off" in result.output


@pytest.mark.parametrize("beside_another", [True, False])
def test_a_sub_agent_without_its_traced_parents_log_is_held_back_and_named(
    saved, server, monkeypatch, beside_another
):
    """No one can say which of its turns were private: none goes, or is counted."""
    _off("2026-12-20T09:00:10+00:00", "2026-12-20T09:00:15+00:00")
    log = _thread(saved, TRACED, None, (1, "lead"))
    _hook(saved, monkeypatch, "Stop", TRACED, log, cli="codex")
    given = [
        _thread(saved, "kid", TRACED, (20, "kid")),
        _thread(saved, "grand", "kid", (21, "grand")),
    ]
    if beside_another:
        given.append(_thread(saved, "other", None, (22, "other")))
    before = len(server.sent), len(server.ends)

    result = _push_run(*given, "--run", "old run")

    held = [line for line in result.output.splitlines() if "nothing of it" in line]
    assert [line.split(" session ")[1].split()[0] for line in held] == ["kid", "grand"]
    assert _texts(server, "kid") == [] and _texts(server, "grand") == []
    if beside_another:
        assert result.exit_code == 0, result.output
        assert "Pushed 1 sessions" in result.output
        assert _texts(server, "other") == ["other?", "other."]
    else:
        assert result.exit_code == 1 and "Pushed" not in result.output
        assert (len(server.sent), len(server.ends)) == before


def test_a_sub_agent_named_before_its_parent_is_still_bounded_by_it(
    saved, server, monkeypatch
):
    """Two logs can begin at the same time: the parent is read first all the same."""
    _off("2026-12-20T09:00:10+00:00", "2026-12-20T09:00:15+00:00")
    log = _thread(saved, TRACED, None, (1, "lead"))
    _hook(saved, monkeypatch, "Stop", TRACED, log, cli="codex")
    kid = _thread(saved, "kid", TRACED, (1, "kid"))

    result = _push_run(kid, log, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, "kid") == ["kid?", "kid."]
    assert "nothing of it" not in result.output


def _defaults(home: Path, **fields: object) -> Path:
    """A CLI's own `standardenvs.json` in this settings folder."""
    path = home / "standardenvs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"workflow_id": WORKFLOW, **fields}))
    path.chmod(0o600)
    return path


def _turn_at(log: Path, asked: str, answered: str, stamp: float) -> None:
    """Append one Claude turn at this time, against a settings file's own."""
    with log.open("a") as file:
        for kind, text, at in (("user", asked, stamp), ("assistant", answered, stamp)):
            when = datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")
            file.write(json.dumps(_claude(kind, text, when)) + "\n")


@pytest.mark.parametrize("enabled", [True, False])
def test_files_never_traced_here_go_whole_whatever_the_settings_files_say(
    saved, server, tmp_path, enabled
):
    """A CLI's settings file bounds what its hooks send, not the files named here."""
    for folder in (".claude", ".codex"):
        _defaults(tmp_path / folder, enabled=enabled)

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert server.steps == EVERY_STEP_ONCE


@pytest.mark.parametrize("paused", [False, True])
def test_a_traced_session_keeps_out_what_its_settings_file_discarded(
    saved, server, monkeypatch, paused
):
    """Tracing sends nothing older than the file's last edit, and nothing while its
    CLI is paused, so a push of a session it traced sends none of that either."""
    settings = _defaults(saved / ".claude")
    log = _lead(saved)
    _turn_at(log, "traced", "yes", settings.stat().st_ctime + 1)
    _hook(saved, monkeypatch, "Stop", LEAD, log)
    assert _texts(server, LEAD) == ["traced", "yes"]
    _defaults(saved / ".claude", enabled=not paused, agent_id="editor")
    edited = settings.stat().st_ctime
    _turn_at(log, "discarded", "gone", edited - 1)
    _turn_at(log, "after", "sent", edited + 2)

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    later = [] if paused else ["after", "sent"]
    assert _texts(server, LEAD) == ["traced", "yes", *later]
    assert server.steps["codex", THREAD] == [1, 2]  # never traced, so whole


def test_a_push_takes_the_connection_that_done_would(
    saved, server, monkeypatch, tmp_path
):
    """A CLI default with its own key needs no variable, project file or sign-in."""
    inline = "inline-fixture-credential"
    monkeypatch.delenv("SE_WORKFLOW_ID")
    monkeypatch.setattr(_push, "load_login", _signed_out)
    state.key_path(WORKFLOW).unlink()
    url = "https://example.test/api"
    _defaults(tmp_path / ".claude", api_url=url, api_key=inline)
    _turn(_lead(saved), f"the key is {inline}", "noted", 20)
    used: set[str] = set()

    def answer(request: httpx.Request) -> httpx.Response:
        """Note the key each request carries."""
        used.add(request.headers["Authorization"])
        return server(request)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert used == {f"Bearer {inline}"}
    assert server.steps["claude-code", LEAD] == [1, 2, 3, 4]
    assert inline not in json.dumps(server.sent)


def test_cli_picks_a_connection_without_renaming_another_clis_log(
    saved, server, monkeypatch, tmp_path
):
    """Two CLI defaults with different keys make a person pass `--cli`; the Codex log
    in the same folder is still Codex's."""
    monkeypatch.delenv("SE_WORKFLOW_ID")
    url = "https://example.test/api"
    for folder, key in ((".claude", "claude-fixture"), (".codex", "codex-fixture")):
        _defaults(tmp_path / folder, api_url=url, api_key=key)

    unsure = _push_run(saved, "--run", "old run")
    chosen = _push_run(saved, "--run", "old run", "--cli", "claude-code")

    assert "Choose --cli" in unsure.output
    assert chosen.exit_code == 0, chosen.output
    assert server.steps == EVERY_STEP_ONCE


@pytest.mark.parametrize("hooked", [True, False])
def test_a_forks_copied_turns_stay_out_of_a_push_as_tracing_left_them(
    saved, server, monkeypatch, hooked
):
    """Tracing sends only a fork's own steps, so a push of its run sends only those."""
    fork = "44444444-4444-4444-8444-444444444444"
    log = _lead(saved).with_name(f"{fork}.jsonl")
    log.write_bytes(_lead(saved).read_bytes())  # Claude Code copies the parent's lines
    forked = datetime(2026, 12, 20, 9, 0, 10, tzinfo=UTC).timestamp()
    _hook(saved, monkeypatch, "SessionStart", fork, log, at=forked, source="fork")
    _turn(log, "on my own", "sure", 20)
    if hooked:
        _hook(saved, monkeypatch, "Stop", fork, log)
    _turn(log, "no hook", "later", 30)

    result = _push_run(saved, "--run", "old run")

    assert result.exit_code == 0, result.output
    assert _texts(server, fork) == ["on my own", "sure", "no hook", "later"]


def test_a_grok_fork_traced_with_its_copy_is_not_cut_by_the_push(
    saved, server, monkeypatch
):
    """The server counted the copy an older CLI sent, so skipping it now would drop the
    fork's newest turn as already stored."""
    grok = Grok(saved / ".grok")
    monkeypatch.setenv("GROK_HOME", str(grok.home))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    parent = grok.file()
    _grok_turn(grok, parent, "parent")
    log = _fork(grok, parent, marked=False)  # no mark read: the copy goes out too
    _grok_turn(grok, log, "fork", OTHER_SID)
    mark = grok.home / "agent-host" / "sessions" / OTHER_SID / "grok-fork"
    mark.parent.mkdir(parents=True)
    mark.write_text(SID)
    grok.user(log, "no hook")
    grok.assistant(log, _text("later"))

    result = _push_run(grok.home, "--run", OTHER_SID)

    assert result.exit_code == 0, result.output
    copied = ["parent", "parent done"]
    own = ["fork", "fork done", "no hook", "later"]
    assert _texts(server, OTHER_SID) == [*copied, *own]
