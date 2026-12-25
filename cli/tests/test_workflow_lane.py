"""The lane a run takes: the variable, the project file, the tool's file, default."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_workflow_run_cut import (  # noqa: F401
    WORKFLOW,
    _claude_log,
    _event,
    _FakePlatform,
    _line,
    env,
)
from typer.testing import CliRunner

from ge_cli import _workflow_state as state
from ge_cli._workflow_upload import upload
from ge_cli.main import app


def _project_file(root: Path, lane: str | None = None) -> Path:
    """Write the project's connection, with its lane when it names one."""
    path = root / ".se" / "workflow.json"
    path.parent.mkdir(exist_ok=True)
    saved = {"workflow_id": WORKFLOW} | ({"lane": lane} if lane else {})
    path.write_text(json.dumps(saved))
    return path


def _tool_file(root: Path, lane: str) -> None:
    """Write Claude Code's own settings file with a lane."""
    path = root / ".claude" / "standardenvs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"lane": lane}))


def _say(log: Path, text: str) -> None:
    """Add a prompt to *log* and run the hook that sends it."""
    with log.open("a") as stream:
        stream.write(_line("user", text))
    upload(_event(log, "Stop"))


def _sent(platform: _FakePlatform) -> list[tuple[str, str, list[int]]]:
    """Each batch's lane, session and step numbers."""
    return [
        (b.get("lane", "default"), b["session"], [s["step_id"] for s in b["steps"]])
        for b in platform.batches
    ]


@pytest.mark.parametrize(
    ("variable", "project", "tool", "lane"),
    [
        ("from-variable", "from-project", "from-tool", "from-variable"),
        ("", "from-project", "from-tool", "from-project"),
        (" ", None, " from-tool ", "from-tool"),
        ("", None, None, "default"),
    ],
    ids=["variable", "project-file", "tool-file", "default"],
)
def test_a_new_run_takes_the_first_lane_named(
    env,  # noqa: F811
    monkeypatch,
    variable,
    project,
    tool,
    lane,  # noqa: F811
):
    """One order for every source; a blank one counts as unset."""
    root, platform = env
    monkeypatch.setenv("SE_WORKFLOW_LANE", variable)
    _project_file(root, project)
    if tool:
        _tool_file(root, tool)

    _say(_claude_log(root, "lead"), "first")

    assert _sent(platform) == [(lane, "lead", [1])]


@pytest.mark.parametrize("named", ["", "team"], ids=["unnamed", "named"])
@pytest.mark.parametrize("changed", ["second", None], ids=["renamed", "removed"])
def test_a_run_keeps_its_lane_when_the_file_changes(env, monkeypatch, named, changed):  # noqa: F811
    """A session that sent goes on in its lane; only a new session takes the new one."""
    root, platform = env
    monkeypatch.setenv("SE_WORKFLOW_RUN", named)
    _project_file(root, "first")
    log = _claude_log(root, "lead")
    _say(log, "one")
    _project_file(root, changed)

    _say(log, "two")
    _say(_claude_log(root, "other"), "three")

    assert _sent(platform) == [
        ("first", "lead", [1]),
        ("first", "lead", [2]),
        (changed or "default", "other", [1]),
    ]


def test_a_session_from_before_lead_records_keeps_its_lane(env):  # noqa: F811
    """`se` 0.2.1 saved only a checkpoint, and that names the lane it sent to."""
    root, platform = env
    log = _claude_log(root, "lead")
    _say(log, "one")
    for path, _ in state.leads(root, WORKFLOW):
        path.unlink()
    [(checkpoint, row)] = state.sessions(root, WORKFLOW)
    del row["start_offset"]
    state.write_state(checkpoint, row)
    _project_file(root, "second")

    _say(log, "two")

    assert _sent(platform) == [("default", "lead", [1]), ("default", "lead", [2])]


@pytest.mark.parametrize("flagged", [True, False], ids=["this-release", "older-record"])
def test_a_lane_from_the_variable_stays_with_its_process(
    env,  # noqa: F811
    monkeypatch,
    flagged,
):
    """Without the variable the session goes where the file says, as it did before."""
    root, platform = env
    log = _claude_log(root, "lead")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "mine")
    _say(log, "one")
    if not flagged:
        [(path, row)] = state.leads(root, WORKFLOW)
        del row["lane_from_variable"]
        state.write_state(path, row)
    monkeypatch.delenv("SE_WORKFLOW_LANE")
    _project_file(root, "theirs")

    _say(log, "two")

    assert [lane for lane, _, _ in _sent(platform)] == ["mine", "theirs"]


def test_a_file_lane_applies_to_the_workflow_the_variable_names(env):  # noqa: F811
    """A lane names a machine or process, so another workflow's file still gives it."""
    root, platform = env
    path = _project_file(root, "builders")
    other = {"workflow_id": "87654321-4321-4321-8321-cba987654321", "lane": "builders"}
    path.write_text(json.dumps(other))

    _say(_claude_log(root, "lead"), "one")

    assert _sent(platform) == [("builders", "lead", [1])]


@pytest.mark.parametrize(
    ("variable", "lane", "ended"),
    [("", "first", True), ("elsewhere", "elsewhere", False)],
    ids=["file-edited", "variable"],
)
def test_done_ends_the_calling_session_where_it_sent(
    env,  # noqa: F811
    monkeypatch,
    variable,
    lane,
    ended,
):
    """A file edit does not move a run; the variable still picks the lane to end."""
    root, platform = env
    _project_file(root, "first")
    _say(_claude_log(root, "lead"), "one")
    _project_file(root, "second")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lead")
    monkeypatch.setenv("SE_WORKFLOW_LANE", variable)

    result = CliRunner().invoke(app, ["workflow", "done"])

    assert result.exit_code == 0, result.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "lead", "lane": lane}]
    assert platform.runs["first", "lead"]["ended"] is ended


def test_done_takes_the_files_lane_for_a_session_in_two(env, monkeypatch):  # noqa: F811
    """The variable split the session; without it the configured lane picks."""
    root, platform = env
    log = _claude_log(root, "lead")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "mine")
    _say(log, "one")
    monkeypatch.delenv("SE_WORKFLOW_LANE")
    _project_file(root, "theirs")
    _say(log, "two")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lead")

    result = CliRunner().invoke(app, ["workflow", "done"])

    assert result.exit_code == 0, result.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "lead", "lane": "theirs"}]


@pytest.mark.parametrize(
    ("caller", "lane"),
    [(None, "second"), ("lead", "first"), ("not-sent", "second")],
    ids=["terminal", "its-record", "no-record"],
)
def test_done_ends_a_named_run_in_the_callers_lane_or_the_files(
    env,  # noqa: F811
    monkeypatch,
    caller,
    lane,  # noqa: F811
):
    """The calling session's own record, else the file, names a named run's lane."""
    root, platform = env
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team")
    _project_file(root, "first")
    _say(_claude_log(root, "lead"), "one")
    _project_file(root, "second")
    _say(_claude_log(root, "seat"), "two")
    if caller:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller)

    result = CliRunner().invoke(app, ["workflow", "done"])

    assert result.exit_code == 0, result.output
    assert platform.ends == [{**state.RUN_ENDED, "run": "team", "lane": lane}]


def test_a_session_joining_an_ended_run_in_a_file_lane_does_not_reopen_it(
    env,  # noqa: F811
    monkeypatch,  # noqa: F811
):
    """`done` ended the run in the file's lane, which a later seat reads too."""
    root, platform = env
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team")
    _project_file(root, "builders")
    _say(_claude_log(root, "lead"), "one")
    assert CliRunner().invoke(app, ["workflow", "done"]).exit_code == 0

    late = _claude_log(root, "late")
    _say(late, "two")
    # Only a session that ends and then goes on could reopen the run.
    upload(_event(late, "SessionEnd"))
    with late.open("a") as stream:
        stream.write(_line("user", "three"))
    upload(_event(late, "UserPromptSubmit", prompt="three"))

    assert "three" in str(platform.batches[-1]["steps"])
    assert not any(b.get("reopen") for b in platform.batches)
    assert platform.runs["builders", "team"]["ended"]
    status = CliRunner().invoke(app, ["workflow", "status"])
    assert "Run: team (ended;" in status.output


@pytest.mark.parametrize("named", ["", "team"], ids=["last-batch", "named"])
def test_status_names_the_lane_and_links_the_run_there(env, monkeypatch, named):  # noqa: F811
    """The lane line says where the name came from, and the run page follows it."""
    root, platform = env
    monkeypatch.setenv("SE_WORKFLOW_RUN", named)
    path = _project_file(root, "builders")
    _say(_claude_log(root, "lead"), "one")

    result = CliRunner().invoke(app, ["workflow", "status"])

    assert result.exit_code == 0, result.output
    assert f"Lane: builders ({path})" in result.output
    assert platform.runs["builders", named or "lead"]["id"] in result.output


@pytest.mark.parametrize(
    ("variable", "line"),
    [("", "Lane: default (default)"), ("x", "Lane: x (SE_WORKFLOW_LANE)")],
)
def test_status_names_the_variable_or_the_default(env, monkeypatch, variable, line):  # noqa: F811
    """Without a file lane the line still says where the lane comes from."""
    monkeypatch.setenv("SE_WORKFLOW_LANE", variable)

    result = CliRunner().invoke(app, ["workflow", "status"])

    assert line in result.output


@pytest.fixture
def verified(monkeypatch) -> None:
    """Let `connect` pass the server's check of the workflow and key."""
    monkeypatch.setattr("ge_cli._workflow._verify_workflow", lambda *_: "Research")


def _connect(*args: str):
    """Run `se workflow connect` with a key on stdin."""
    command = ["workflow", "connect", WORKFLOW, *args]
    return CliRunner().invoke(app, command, input="made-up-key\n")


def test_connect_saves_the_lane_and_reconnecting_without_one_removes_it(env, verified):  # noqa: F811
    """What `connect` is given is what the project file says."""
    root, _ = env
    path = root / ".se" / "workflow.json"

    named = _connect("--lane", " builders ")

    assert named.exit_code == 0, named.output
    assert "Lane: builders" in named.output
    assert json.loads(path.read_text()) == {
        "workflow_id": WORKFLOW,
        "lane": "builders",
    }
    plain = _connect()
    assert "Lane:" not in plain.output
    assert json.loads(path.read_text()) == {"workflow_id": WORKFLOW}


def test_connect_saves_the_lane_in_each_tools_file(env, verified):  # noqa: F811
    """With `--all-projects` the lane goes where the workflow id goes."""
    root, _ = env
    path = root / ".claude" / "standardenvs.json"
    args = ("--all-projects", "--cli", "claude-code")

    assert _connect(*args, "--lane", "builders").exit_code == 0

    assert json.loads(path.read_text())["lane"] == "builders"
    assert _connect(*args).exit_code == 0
    assert "lane" not in json.loads(path.read_text())


@pytest.mark.parametrize(
    ("lane", "rule"),
    [
        ("a/b", "one folder name"),
        ("..", "one folder name"),
        ("  ", "not empty"),
        ("a" * 256, "at most 255 bytes"),
    ],
    ids=["path", "parent", "blank", "long"],
)
def test_connect_refuses_a_lane_the_server_would_refuse(env, verified, lane, rule):  # noqa: F811
    """The server's own rule, said before the key is asked for and anything saved."""
    root, _ = env

    result = _connect("--lane", lane)

    assert result.exit_code == 2
    assert rule in " ".join(result.output.replace("│", " ").split())
    assert "Workflow API key" not in result.output
    assert not (root / ".se").exists()
    assert not state.key_path(WORKFLOW).read_text().startswith("made-up-key")
