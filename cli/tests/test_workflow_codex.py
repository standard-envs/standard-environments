"""Codex sessions reach their workflow live, from made-up logs and hook payloads."""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _entry, _push
from ge_cli import _workflow_state as state
from ge_cli.main import app
from ge_cli_core.claude_code_projection import TracingPeriods
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
OTHER = "87654321-4321-4321-8321-cba987654321"
KEY = "mapped-workflow-fixture-key"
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
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url="https://example.test/api", key="login-key"))
    for workflow in (WORKFLOW, OTHER):
        key = state.key_path(workflow)
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text(KEY)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return Codex(tmp_path / "codex")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture requests behind a server that keeps each session's step count."""
    requests: list[tuple[str, dict[str, Any]]] = []
    counts: dict[str, int] = {}

    def accept(request: httpx.Request) -> httpx.Response:
        """Accept batches and ends as the platform does."""
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        assert request.url.path.split("/")[-2] == WORKFLOW
        requests.append((route, body))
        if route == "end":
            return httpx.Response(200, json={"run_id": str(uuid4()), "ended_at": "now"})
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


def test_grandchild_with_private_work_first_keeps_its_parent(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log names the parent on its first line, read long before the first send."""
    off = datetime.fromisoformat("2026-12-22T10:05:00Z").timestamp()
    periods = TracingPeriods((off, off + 30))
    monkeypatch.setattr(state, "off_periods", lambda project: periods)
    grand = codex.file(GRANDCHILD)
    codex.open(grand, GRANDCHILD, CHILD)
    codex.turn(grand, "private", "private")
    codex.hook("PostToolUse", grand, GRANDCHILD)
    assert not sent
    codex.second = 45
    codex.turn(grand, "ask", "answer")
    codex.hook("PostToolUse", grand, GRANDCHILD)
    assert _shown(sent, GRANDCHILD) == ["ask", "answer"]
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


def test_terminal_settings_from_another_project_are_ignored(
    codex: Codex, sent: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex's shared process hands every hook the first terminal's variables."""
    monkeypatch.setenv("SE_WORKFLOW_ID", OTHER)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "other-run")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "other-lane")
    monkeypatch.setenv("SE_WORKFLOW_SEAT", "other-seat")
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", "answer")
    codex.hook("SessionEnd", path)
    batch, end = (body for _, body in sent)
    assert (batch["run"], batch["seat"], "lane" in batch) == (LEAD, None, False)
    assert end == {"run": LEAD}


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
    monkeypatch.setattr(
        _entry.subprocess, "Popen", lambda args, **options: launched.append(args)
    )
    monkeypatch.setattr(sys, "argv", ["se", *argv])
    _entry.main()
    assert CliRunner().invoke(app, argv).exit_code == 0
    assert (
        launched == [[sys.executable, "-P", "-m", "ge_cli._workflow_upload", *cli]] * 2
    )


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
        "SessionEnd",
        "SubagentStart",
        "SubagentStop",
    }
    assert {hook["command"] for hook in ours.values()} == {"se workflow hook codex"}
    assert ours["SessionEnd"]["timeout"] == 3
    assert path.stat().st_mode & 0o777 == 0o640
    assert not (codex.home / "config.toml").exists()

    before = path.read_bytes()
    assert _connect("--cli", "codex").exit_code == 0
    assert path.read_bytes() == before


def test_connect_keeps_a_linked_hooks_file_linked(codex: Codex, tmp_path: Path) -> None:
    """People keep this file in a dotfiles folder; the link must survive."""
    real = tmp_path / "dotfiles.json"
    real.write_text("{}")
    codex.home.mkdir()
    (codex.home / "hooks.json").symlink_to(real)
    assert _connect("--cli", "codex").exit_code == 0
    assert (codex.home / "hooks.json").is_symlink()
    assert len(json.loads(real.read_text())["hooks"]) == 8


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


def test_connect_that_cannot_write_the_hooks_leaves_the_project_as_it_was(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal must not leave the project sending without the hooks asked for."""
    project = Path(".se/workflow.json")
    project.write_text(json.dumps({"workflow_id": OTHER}))
    with state.tracing_switch(Path.cwd(), off=True):
        pass

    def refuse(source: Path, target: Path) -> None:
        """Fail as a folder the user cannot write to does."""
        raise PermissionError(13, "Permission denied", str(target))

    with monkeypatch.context() as locked:
        locked.setattr("ge_cli._workflow.os.replace", refuse)
        result = _connect("--cli", "codex")
    assert result.exit_code == 1
    assert json.loads(project.read_text()) == {"workflow_id": OTHER}
    assert state.off_periods(Path.cwd()).off
    assert not list(codex.home.iterdir())


def test_connect_refuses_a_cli_it_cannot_set_up(codex: Codex) -> None:
    """An unknown name, or one with nothing to install, says so."""
    for name in ("unknown", "claude-code"):
        result = _connect("--cli", name)
        assert result.exit_code == 2
        assert "codex" in result.output
