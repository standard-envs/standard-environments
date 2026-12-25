"""One private workflow configuration per CLI, shared by its projects."""

import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push, _workflow
from ge_cli import _workflow_state as state
from ge_cli._workflow_cli import hook_command
from ge_cli._workflow_upload import upload
from ge_cli.main import app

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
OTHER = "87654321-4321-4321-8321-cba987654321"
SAVED = "saved-fixture-credential"
INLINE = "inline-fixture-credential"
URL = "https://example.test/api/ge"
ENV_KEY = "environment-fixture-credential"
ENV_URL = "https://environment.test/api/ge"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Write a Claude configuration outside a project without any login."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for name in ("ID", "RUN", "LANE", "SEAT"):
        monkeypatch.delenv(f"SE_WORKFLOW_{name}", raising=False)
    path = tmp_path / "claude" / "standardenvs.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            dict(
                enabled=True,
                agent_id="editor",
                workflow_id=WORKFLOW,
                api_url=URL,
                api_key=INLINE,
            )
        )
    )
    path.chmod(0o600)
    return path


def test_status_reports_cli_default_without_login(settings: Path) -> None:
    """Identify a hand-written default and warn about a readable credential."""
    settings.chmod(0o640)
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 0, result.output
    assert INLINE not in result.output
    assert "Sending: on" in result.output
    assert f"Workflow: {WORKFLOW}" in result.output
    assert f"Address: {URL}" in result.output
    assert "Seat: editor" in result.output
    assert "Key: " in result.output and "standardenvs.json" in result.output
    assert "chmod 600" in result.output
    assert "enabled" in result.output and "false" in result.output


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Record recipients and bodies while serving verification and batch replies."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Acknowledge the exact batch and step the CLI submitted."""
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"workflow_id": WORKFLOW, "name": "Test"})
        body = json.loads(request.content)
        if "batch" not in body:
            return httpx.Response(200, json={"run_id": "id", "ended_at": "now"})
        return httpx.Response(
            200,
            json={
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": body["steps"][-1]["step_id"] if body["steps"] else 0,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    return seen


def _message(text: str, stamp: float) -> str:
    """Make a dated Claude user line."""
    return (
        json.dumps(
            dict(
                type="user",
                timestamp=datetime.fromtimestamp(stamp, UTC).isoformat(),
                message={"role": "user", "content": text},
            )
        )
        + "\n"
    )


def _event(settings: Path) -> dict[str, Any]:
    """Point a stop event at the isolated Claude transcript."""
    path = settings.parent / "projects" / "-project" / "session.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return dict(session_id="session", hook_event_name="Stop", transcript_path=str(path))


@pytest.fixture(params=["Invalid JSON", "is a link", "workflow_id"])
def bad_cli(settings: Path, request: pytest.FixtureRequest) -> str:
    """Place a bad Codex file next to a working Claude configuration."""
    path = Path.home() / "codex" / "standardenvs.json"
    path.parent.mkdir()
    if request.param == "is a link":
        path.symlink_to(settings)
    else:
        path.write_text("{ broken" if request.param == "Invalid JSON" else "{}")
    return str(request.param)


@pytest.mark.parametrize("project_file", [True, False])
def test_off_with_bad_cli(
    settings: Path, bad_cli: str, calls: list[httpx.Request], project_file: bool
) -> None:
    """A bad file for another CLI cannot prevent a project pause."""
    if project_file:
        state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    result = CliRunner().invoke(app, ["workflow", "off"])
    assert result.exit_code == 0, result.output
    assert state.off_periods(Path.cwd()).off
    event = _event(settings)
    Path(event["transcript_path"]).write_text(
        _message("private", state.off_periods(Path.cwd()).boundaries[-1] + 1)
    )
    upload(event)
    assert not calls


def test_status_with_bad_cli(settings: Path, bad_cli: str) -> None:
    """Report a broken file under its own CLI, keeping the valid status visible."""
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 1
    assert "CLI: claude-code" in result.output and WORKFLOW in result.output
    assert "CLI: codex" in result.output
    assert bad_cli in result.output.split("CLI: codex")[1]
    assert INLINE not in result.output


@pytest.mark.parametrize("broken", [True, False])
def test_status_keeps_project_for_cli_without_file(
    settings: Path, broken: bool
) -> None:
    """Claude uses the project even if Codex has its own settings or an error."""
    settings.unlink()
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    key = state.key_path(WORKFLOW)
    key.parent.mkdir(parents=True)
    key.write_text(SAVED)
    codex = Path.home() / "codex" / "standardenvs.json"
    codex.parent.mkdir()
    codex.write_text(
        "{ broken" if broken else json.dumps(dict(workflow_id=OTHER, enabled=False))
    )
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == int(broken)
    assert f"Workflow: {WORKFLOW}" in result.output
    assert "Sending: on" in result.output and SAVED not in result.output
    assert "CLI: codex" in result.output
    if broken:
        assert result.output.index("Sending: on") < result.output.index("Invalid JSON")
    else:
        assert "Sending: off" in result.output


@pytest.mark.parametrize("source", ["home", "project", "environment"])
@pytest.mark.parametrize(
    ("file_id", "inline", "saved", "login", "address", "expected"),
    [
        (WORKFLOW, True, False, None, URL, INLINE),
        (WORKFLOW, True, True, URL, URL, INLINE),
        (WORKFLOW, True, True, URL + "/other", URL, INLINE),
        (WORKFLOW, True, True, URL, None, None),
        (WORKFLOW, True, False, URL, "http://example.test", None),
        (WORKFLOW, False, True, URL, URL + "/", SAVED),
        (WORKFLOW, False, True, URL, None, SAVED),
        (WORKFLOW, False, True, URL, URL + "/other", None),
        (WORKFLOW, False, True, None, URL, None),
        (WORKFLOW, False, False, URL, URL, None),
        (OTHER, True, True, URL, URL, SAVED),
        (OTHER, True, True, URL, URL + "/other", None),
        (OTHER, True, False, URL, URL, None),
    ],
)
def test_recipients(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    file_id: str,
    inline: bool,
    saved: bool,
    login: str | None,
    address: str | None,
    expected: str | None,
) -> None:
    """Check both routes with conflicting destinations and trace content."""
    data = json.loads(settings.read_text())
    data["workflow_id"] = file_id
    if not inline:
        del data["api_key"]
    if address is None:
        del data["api_url"]
    else:
        data["api_url"] = address
    settings.write_text(json.dumps(data))
    if login:
        _push.save_login(_push.Login(url=login, key="login-fixture-value"))
    if saved:
        path = state.key_path(WORKFLOW)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SAVED)
    if source != "home":
        state.write_state(
            Path(".se/workflow.json"),
            {
                "workflow_id": WORKFLOW if source == "project" else OTHER,
                "api_url": URL + "/project",
                "api_key": "project-secret",
                "agent_id": "project-seat",
                "enabled": False,
            },
        )
    elif file_id == OTHER:
        expected = INLINE
    if source == "environment":
        monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
        monkeypatch.setenv("SE_WORKFLOW_SEAT", "terminal")
    event = _event(settings)
    Path(event["transcript_path"]).write_text(
        _message(f"hello {INLINE} {SAVED}", settings.stat().st_ctime + 1)
    )
    upload(event)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "named")
    needs_cli = source != "home" and expected == INLINE and saved and login is not None
    result = CliRunner().invoke(app, ["workflow", "done"])
    if needs_cli:
        assert result.exit_code == 1 and "--cli" in result.output
        assert len(calls) == 1
        result = CliRunner().invoke(app, ["workflow", "done", "--cli", "claude-code"])
    if expected is None:
        assert result.exit_code == 1
        assert calls == []
        if saved and login and address == URL + "/other":
            status = CliRunner().invoke(app, ["workflow", "status"])
            assert "api_url differs" in status.output
        return
    assert result.exit_code == 0, result.output
    workflow = file_id if source == "home" else WORKFLOW
    base = address if expected == INLINE else login
    assert [str(r.url) for r in calls] == [
        f"{base}/workflows/{workflow}/{route}" for route in ("batches", "end")
    ]
    assert {r.headers["Authorization"] for r in calls} == {f"Bearer {expected}"}
    body = json.loads(calls[0].content)
    assert body["seat"] == ("terminal" if source == "environment" else "editor")
    assert "hello" in body["steps"][0]["message"]
    if inline:
        assert INLINE not in calls[0].content.decode()
    if saved and workflow == WORKFLOW:
        assert SAVED not in calls[0].content.decode()


def _lower_pair(settings: Path, lower: str) -> None:
    """Leave the named key and address below the environment: a file's or a login's."""
    if lower == "file without an ID":
        settings.write_text(json.dumps(dict(api_key=INLINE, api_url=URL)))
    elif lower != "file":
        settings.unlink()
    if lower == "saved":
        _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
        path = state.key_path(WORKFLOW)
        path.parent.mkdir(parents=True)
        path.write_text(SAVED)


NEEDS_URL = "set SE_WORKFLOW_URL with SE_WORKFLOW_KEY"
DIFFERS = "SE_WORKFLOW_URL differs"


@pytest.mark.parametrize(
    ("key", "url", "lower", "recipient", "reason"),
    [
        (ENV_KEY, ENV_URL, "none", (ENV_URL, ENV_KEY), "Sending: on"),
        (ENV_KEY, ENV_URL, "file", (ENV_URL, ENV_KEY), "Sending: on"),
        (ENV_KEY, ENV_URL, "saved", (ENV_URL, ENV_KEY), "Sending: on"),
        (ENV_KEY, ENV_URL, "file without an ID", (ENV_URL, ENV_KEY), "Sending: on"),
        (ENV_KEY, "http://environment.test", "file", None, "https"),
        (ENV_KEY, "", "none", None, NEEDS_URL),
        (ENV_KEY, "", "file", None, NEEDS_URL),
        (ENV_KEY, "", "saved", None, NEEDS_URL),
        ("", ENV_URL, "none", None, "no key"),
        ("", ENV_URL, "file", None, DIFFERS),
        ("", ENV_URL, "saved", None, DIFFERS),
        ("", URL + "/", "file", (URL, INLINE), "Sending: on"),
        ("", URL + "/", "saved", (URL, SAVED), "Sending: on"),
        (" ", " ", "file", (URL, INLINE), "Sending: on"),
        (" ", " ", "saved", (URL, SAVED), "Sending: on"),
    ],
)
def test_environment_recipients(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    url: str,
    lower: str,
    recipient: tuple[str, str] | None,
    reason: str,
) -> None:
    """A key goes only to the address it came with, whichever of the two is set here."""
    stamp = settings.stat().st_ctime + 5
    _lower_pair(settings, lower)
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    monkeypatch.setenv("SE_WORKFLOW_KEY", key)
    monkeypatch.setenv("SE_WORKFLOW_URL", url)
    event = _event(settings)
    Path(event["transcript_path"]).write_text(
        _message(f"hello {ENV_KEY} {INLINE} {SAVED}", stamp)
    )
    upload(event)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "named")
    result = CliRunner().invoke(app, ["workflow", "done"])
    status = CliRunner().invoke(app, ["workflow", "status"])
    assert reason in status.output
    written = [p for p in state.home().rglob("*") if p.is_file()]
    for secret in (ENV_KEY, INLINE):
        assert secret not in result.output + status.output
        assert all(secret not in p.read_text() for p in written)
    if recipient is None:
        assert result.exit_code == 1 and calls == []
        return
    assert result.exit_code == 0, result.output
    address, sent_key = recipient
    assert [str(r.url) for r in calls] == [
        f"{address}/workflows/{WORKFLOW}/{route}" for route in ("batches", "end")
    ]
    assert {r.headers["Authorization"] for r in calls} == {f"Bearer {sent_key}"}
    [step] = json.loads(calls[0].content)["steps"]
    assert "hello" in step["message"] and sent_key not in step["message"]


def test_environment_pair_respects_a_disabled_cli(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file's switch stops this CLI even when the environment has the key."""
    stamp = settings.stat().st_ctime + 5
    settings.write_text(json.dumps(dict(enabled=False)))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    monkeypatch.setenv("SE_WORKFLOW_KEY", ENV_KEY)
    monkeypatch.setenv("SE_WORKFLOW_URL", ENV_URL)
    event = _event(settings)
    Path(event["transcript_path"]).write_text(_message("hello", stamp))
    upload(event)
    assert calls == []
    assert "Sending: off" in CliRunner().invoke(app, ["workflow", "status"]).output


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("https://user:hidden@environment.test/api/ge", ENV_URL),
        ("", "not set"),
    ],
)
def test_status_names_the_environment_sources(
    settings: Path, monkeypatch: pytest.MonkeyPatch, url: str, address: str
) -> None:
    """Status says which variables were used, without the key or a URL's password."""
    monkeypatch.setenv("SE_WORKFLOW_KEY", ENV_KEY)
    monkeypatch.setenv("SE_WORKFLOW_URL", url)
    result = CliRunner().invoke(app, ["workflow", "status", "--cli", "claude-code"])
    assert result.exit_code == 0, result.output
    assert "Key: SE_WORKFLOW_KEY\n" in result.output
    assert f"Address: {address} (SE_WORKFLOW_URL)\n" in result.output
    assert ENV_KEY not in result.output and "hidden" not in result.output


@pytest.mark.parametrize("all_projects", [False, True])
def test_connect_uses_the_environment_pair(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    all_projects: bool,
) -> None:
    """A signed-out machine connects and gets its hooks without saving the key."""
    settings.unlink()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(Path.home() / "pi"))
    monkeypatch.setenv("SE_WORKFLOW_KEY", ENV_KEY)
    monkeypatch.setenv("SE_WORKFLOW_URL", ENV_URL + "/")
    command = ["workflow", "connect", WORKFLOW, "--cli", "pi"]
    result = CliRunner().invoke(app, command + ["--all-projects"] * all_projects)
    assert result.exit_code == 0, result.output
    assert "Workflow API key" not in result.output
    assert "SE_WORKFLOW_KEY" in result.output and ENV_KEY not in result.output
    [check] = calls
    assert str(check.url) == f"{ENV_URL}/workflows/{WORKFLOW}"
    assert check.headers["Authorization"] == f"Bearer {ENV_KEY}"
    written = [p for p in Path.home().rglob("*") if p.is_file()]
    assert any("workflow" in p.read_text() for p in written if p.suffix == ".ts")
    assert all(ENV_KEY not in p.read_text() for p in written)
    assert not state.key_path(WORKFLOW).exists()
    assert Path(".se/workflow.json").exists() is not all_projects


@pytest.mark.parametrize("stdin", [False, True])
@pytest.mark.parametrize(
    ("name", "value", "login", "message"),
    [
        ("KEY", ENV_KEY, None, NEEDS_URL),
        ("KEY", ENV_KEY, URL, NEEDS_URL),
        ("URL", ENV_URL, URL, DIFFERS),
        ("URL", ENV_URL, None, "Sign in first"),
    ],
)
def test_connect_refuses_half_a_pair(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    stdin: bool,
    name: str,
    value: str,
    login: str | None,
    message: str,
) -> None:
    """One variable alone gets the refusal that sending gives, before any prompt."""
    if login:
        _push.save_login(_push.Login(url=login, key="login-fixture-value"))
    monkeypatch.setenv(f"SE_WORKFLOW_{name}", value)
    result = CliRunner().invoke(
        app,
        ["workflow", "connect", WORKFLOW, *["--key-stdin"] * stdin],
        input=SAVED,
    )
    assert result.exit_code == 1 and message in result.output
    assert "Workflow API key" not in result.output
    assert calls == [] and not Path(".se").exists()


def test_connect_key_stdin_wins_over_the_environment_pair(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key given on standard input still goes to the login's address and is saved."""
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    monkeypatch.setenv("SE_WORKFLOW_KEY", ENV_KEY)
    monkeypatch.setenv("SE_WORKFLOW_URL", ENV_URL)
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW, "--key-stdin"], input=SAVED
    )
    assert result.exit_code == 0, result.output
    assert [(str(r.url), r.headers["Authorization"]) for r in calls] == [
        (f"{URL}/workflows/{WORKFLOW}", f"Bearer {SAVED}")
    ]
    assert state.key_path(WORKFLOW).read_text() == SAVED


@pytest.mark.parametrize("change", [{"mine": 1}, {"api_key": SAVED}])
def test_connect_keeps_edits_during_check(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    """Keep a new field or leave a conflicting key alone after verification."""
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    settings.write_text("{}")
    verify = _workflow._verify_workflow

    def edit(*args: str) -> str:
        """Save a manual change before the verification reply arrives."""
        settings.write_text(json.dumps(change))
        return verify(*args)

    monkeypatch.setattr(_workflow, "_verify_workflow", edit)
    args = ["workflow", "connect", WORKFLOW, "--all-projects", "--cli", "claude-code"]
    result = CliRunner().invoke(app, [*args, "--key-stdin"], input=INLINE)
    assert len(calls) == 1
    assert INLINE not in result.output and SAVED not in result.output
    data = json.loads(settings.read_text())
    if "api_key" in change:
        assert data == change
        assert result.exit_code == 1 and "api_key" in result.output
        assert not state.key_path(WORKFLOW).exists()
    else:
        assert result.exit_code == 0, result.output
        assert data["workflow_id"] == WORKFLOW and data.get("mine") == 1


def test_connect_sets_cli_defaults_only(
    settings: Path, calls: list[httpx.Request], tmp_path: Path
) -> None:
    """Keep hand-written fields and the project switch while installing two defaults."""
    _push.save_login(_push.Login(url=URL + "/", key="login-fixture-value"))
    state.write_state(Path(".se/workflow.json"), {"workflow_id": OTHER})
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    settings.write_text(
        json.dumps({**json.loads(settings.read_text()), "enabled": False, "mine": 1})
    )
    runner = CliRunner()
    args = ["workflow", "connect", WORKFLOW, "--key-stdin", "--all-projects"]
    assert runner.invoke(app, args, input=INLINE).exit_code == 2
    args.extend(["--cli", "claude-code", "--cli", "codex"])
    result = runner.invoke(app, args, input=INLINE)
    assert result.exit_code == 0, result.output
    assert INLINE not in result.output
    assert [str(r.url) for r in calls] == [f"{URL}/workflows/{WORKFLOW}"]
    assert calls[0].headers["Authorization"] == f"Bearer {INLINE}"
    assert json.loads(settings.read_text()) == dict(
        mine=1,
        enabled=True,
        agent_id="editor",
        workflow_id=WORKFLOW,
        api_url=URL,
        api_key=INLINE,
    )
    codex = tmp_path / "codex" / "standardenvs.json"
    assert json.loads(codex.read_text()) == dict(
        enabled=True,
        agent_id="codex",
        workflow_id=WORKFLOW,
        api_url=URL,
    )
    assert codex.stat().st_mode & 0o777 == 0o600
    hooks = json.loads(codex.with_name("hooks.json").read_text())["hooks"]
    assert hooks["Stop"][0]["hooks"][0]["command"] == hook_command("codex")
    assert state.key_path(WORKFLOW).read_text() == INLINE
    assert state.off_periods(Path.cwd()).off
    assert json.loads(Path(".se/workflow.json").read_text()) == {"workflow_id": OTHER}
    before = settings.stat().st_ino
    assert runner.invoke(app, args, input=INLINE).exit_code == 0
    assert settings.stat().st_ino == before


@pytest.mark.parametrize(
    "problem", ["key", "address", "workflow", "json", "verification", "link"]
)
def test_connect_failure_leaves_settings_alone(
    settings: Path, calls: list[httpx.Request], problem: str
) -> None:
    """A failed preflight leaves credentials, settings and hooks alone."""
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    if problem == "address":
        _push.save_login(_push.Login(url=URL + "/different", key="other-login"))
    if problem == "json":
        settings.write_text("{")
    if problem == "link":
        target = settings.rename(settings.with_suffix(".original"))
        settings.symlink_to(target)
    workflow = OTHER if problem in ("workflow", "verification") else WORKFLOW
    if problem == "verification":
        settings.write_text("{}")
    before = settings.read_bytes()
    result = CliRunner().invoke(
        app,
        [
            "workflow",
            "connect",
            workflow,
            "--all-projects",
            "--cli",
            "claude-code",
            "--cli",
            "codex",
            "--key-stdin",
        ],
        input=SAVED if problem == "key" else INLINE,
    )
    assert result.exit_code == 1, result.output
    assert INLINE not in result.output
    assert settings.read_bytes() == before
    assert not state.key_path(workflow).exists()
    assert not (Path.home() / "codex").exists()
    assert len(calls) == (1 if problem == "verification" else 0)


@pytest.mark.parametrize("hook_while_off", [False, True])
def test_edit_skips_private_work_across_projects(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    hook_while_off: bool,
) -> None:
    """A toggle between hooks still hides earlier lead and child turns."""
    data = json.loads(settings.read_text())
    event = _event(settings)
    path = Path(event["transcript_path"])
    subagents = path.with_suffix("") / "subagents"
    subagents.mkdir(parents=True)
    private_child = subagents / "agent-private.jsonl"
    child = subagents / "agent-helper.jsonl"
    settings.write_text(json.dumps({**data, "enabled": False}))
    for log in (path, private_child):
        log.write_text(_message("private", settings.stat().st_ctime - 1))
    if hook_while_off:
        upload(event)
        with monkeypatch.context() as patch:
            patch.chdir(settings.parent)
            patch.setenv("SE_WORKFLOW_ID", WORKFLOW)
            upload(event)
        assert calls == []
    updated = settings.with_suffix(".new")
    updated.write_text(json.dumps(data))
    updated.replace(settings)
    stamp = settings.stat().st_ctime
    for log in (path, child):
        with log.open("a") as stream:
            stream.write(_message("visible", stamp + 1))
    with private_child.open("a") as stream:
        stream.write(_message("private-later", stamp + 1))
    upload({**event, "hook_event_name": "SessionEnd"})
    batches = [json.loads(r.content) for r in calls if r.url.path.endswith("/batches")]
    assert {b["session"] for b in batches} == {"session", "helper"}
    assert [b["seat"] for b in batches] == ["editor", "editor"]
    assert [s["message"] for b in batches for s in b["steps"]] == ["visible", "visible"]


def test_project_switch_overlaps_edit(
    settings: Path, calls: list[httpx.Request]
) -> None:
    """Keep the project's closed and open intervals across an edit."""
    event = _event(settings)
    stamp = math.ceil(settings.stat().st_ctime)
    path = Path(event["transcript_path"])
    path.write_text("".join(_message(str(n), stamp + n) for n in range(-1, 7)))
    times = [stamp - 1, stamp + 2, stamp + 4]
    marker = state.marker(Path.cwd())
    state.write_state(marker, {"boundaries": times})
    upload(event)
    assert not calls
    state.write_state(marker, {"boundaries": [*times, stamp + 6]})
    upload(event)
    assert [s["message"] for s in json.loads(calls[0].content)["steps"]] == [
        "2",
        "3",
        "6",
    ]


def test_file_off_during_projection(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sender that read a stale enabled file must recheck before posting."""
    from ge_cli._workflow_batches import Session

    event = _event(settings)
    Path(event["transcript_path"]).write_text(
        _message("stale", settings.stat().st_ctime + 1)
    )
    read = Session.read

    def disable(session: Session) -> bytes:
        """Toggle the file after reading the bytes and before posting them."""
        data = read(session)
        settings.write_text(
            json.dumps({**json.loads(settings.read_text()), "enabled": False})
        )
        return data

    monkeypatch.setattr(Session, "read", disable)
    upload(event)
    assert not calls
    assert (
        "settings changed"
        in state.sessions(Path.cwd(), WORKFLOW)[0][1]["last_error"]["message"]
    )


def test_grok_cannot_wake_claude(settings: Path, calls: list[httpx.Request]) -> None:
    """A second invocation of the Claude hook ignores Grok paths and pathless events."""
    home = Path.home() / ".grok"
    state.write_state(
        home / "standardenvs.json", {"enabled": False, "workflow_id": OTHER}
    )
    path = home / "agent-host/projects/project/agent-transcripts/session/session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(_message("from Grok", settings.stat().st_ctime + 1))
    event = dict(
        session_id="session",
        sessionId="session",
        hook_event_name="SessionStart",
        hookEventName="session_start",
    )
    upload(event)
    upload(
        {
            **event,
            "hook_event_name": "Stop",
            "hookEventName": "stop",
            "transcript_path": str(path),
            "transcriptPath": str(path),
        }
    )
    assert not calls and not state.sessions(Path.cwd(), WORKFLOW)
    control = _event(settings)
    Path(control["transcript_path"]).write_text(
        _message("Claude", settings.stat().st_ctime + 1)
    )
    upload(control)
    assert (
        len(calls) == 1
        and json.loads(calls[0].content)["steps"][0]["message"] == "Claude"
    )


def test_select_cli_and_keep_project_switch(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Select either file explicitly while off applies to the entire project."""
    codex = Path.home() / "codex" / "standardenvs.json"
    state.write_state(
        codex,
        dict(
            enabled=True,
            workflow_id=OTHER,
            api_key=SAVED,
            agent_id="agent-two",
            api_url=URL + "/other",
        ),
    )
    runner = CliRunner()
    monkeypatch.setenv("SE_WORKFLOW_RUN", "run")
    both = runner.invoke(app, ["workflow", "status"])
    assert "CLI: claude-code" in both.output and "CLI: codex" in both.output
    assert INLINE not in both.output and SAVED not in both.output
    selected = runner.invoke(app, ["workflow", "status", "--cli", "codex"])
    assert OTHER in selected.output and WORKFLOW not in selected.output
    ambiguous = runner.invoke(app, ["workflow", "done"])
    assert ambiguous.exit_code == 1 and "--cli" in ambiguous.output
    assert not calls
    assert runner.invoke(app, ["workflow", "done", "--cli", "codex"]).exit_code == 0
    assert [str(r.url) for r in calls] == [f"{URL}/other/workflows/{OTHER}/end"]
    assert calls[0].headers["Authorization"] == f"Bearer {SAVED}"
    assert runner.invoke(app, ["workflow", "off"]).exit_code == 0
    assert runner.invoke(app, ["workflow", "status"]).output.count("Sending: off") == 2


def test_edit_after_lost_receipt(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uncertain batch is recovered without replaying text across an edit."""
    event = _event(settings)
    log = Path(event["transcript_path"])
    log.write_text(_message("pending", settings.stat().st_ctime + 1))

    def lose(request: httpx.Request) -> httpx.Response:
        """Leave an unacknowledged batch on disk."""
        assert json.loads(request.content)["steps"][0]["message"] == "pending"
        raise httpx.ReadError("lost")

    with monkeypatch.context() as patch:
        patch.setattr(
            _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(lose))
        )
        upload(event)
    assert state.sessions(Path.cwd(), WORKFLOW)[0][1]["pending"]
    settings.write_text(
        json.dumps({**json.loads(settings.read_text()), "agent_id": "changed"})
    )
    with log.open("a") as stream:
        stream.write(_message("private", settings.stat().st_ctime - 1))
        stream.write(_message("later", settings.stat().st_ctime + 2))
    upload(event)
    assert json.loads(calls[0].content)["steps"] == []
    assert [s["message"] for r in calls for s in json.loads(r.content)["steps"]] == [
        "later"
    ]


def test_edit_discards_undated_prefix_and_split_tool_call(
    settings: Path, calls: list[httpx.Request]
) -> None:
    """A call begun before an edit cannot leave its result in the next interval."""
    event = _event(settings)
    log = Path(event["transcript_path"])
    stamp = settings.stat().st_ctime
    prefix = json.loads(_message("private-undated", stamp))
    del prefix["timestamp"]
    call = json.loads(_message("", stamp - 1))
    call.update(
        type="assistant",
        message=dict(
            role="assistant",
            id="msg",
            model="private-model",
            stop_reason="tool_use",
            content=[dict(type="tool_use", id="t", name="Read", input={})],
        ),
    )
    result = json.loads(_message("", stamp + 1))
    result["message"]["content"] = [
        dict(type="tool_result", tool_use_id="t", content="private-result")
    ]
    log.write_text(
        "".join(json.dumps(line) + "\n" for line in (prefix, call, result))
        + _message("public", stamp + 2)
    )
    upload(event)
    assert len(calls) == 1
    assert b"private" not in calls[0].content
    assert [s["message"] for s in json.loads(calls[0].content)["steps"]] == ["public"]


def test_settings_flip_while_sender_waits(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued hook cannot send under the address it saw before a settings edit."""
    event = _event(settings)
    path = Path(event["transcript_path"])
    path.write_text(_message("old", settings.stat().st_ctime - 1))

    def edit(seconds: float) -> None:
        """Replace the credential and address during coalescing."""
        data = json.loads(settings.read_text())
        data.update(api_url=URL + "/new", api_key=SAVED)
        state.write_state(settings, data)

    with monkeypatch.context() as patch:
        patch.setattr(time, "sleep", edit)
        upload(event)
    assert not calls
    with path.open("a") as stream:
        stream.write(_message("new", settings.stat().st_ctime + 2))
    upload(event)
    assert [str(r.url) for r in calls] == [f"{URL}/new/workflows/{WORKFLOW}/batches"]
    assert calls[0].headers["Authorization"] == f"Bearer {SAVED}"
    assert [s["message"] for s in json.loads(calls[0].content)["steps"]] == ["new"]


@pytest.fixture(params=["claude-code", "codex", "antigravity", "pi", "grok"])
def cli_file(
    settings: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, Path]:
    """Place a single inline key at the selected CLI's documented location."""
    homes = {
        "claude-code": "claude",
        "codex": "codex",
        "antigravity": ".gemini/config",
        "pi": "pi",
        "grok": "grok",
    }
    monkeypatch.setenv("GROK_HOME", str(Path.home() / "grok"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(Path.home() / "pi"))
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(Path.home() / "logs"))
    cli = request.param
    file = Path.home() / homes[cli] / settings.name
    file.parent.mkdir(parents=True, exist_ok=True)
    settings.rename(file)
    return cli, file


def test_each_cli_connect(
    cli_file: tuple[str, Path], calls: list[httpx.Request]
) -> None:
    """Connect writes the default beside this CLI's settings without a project file."""
    cli, file = cli_file
    file.unlink()
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    result = CliRunner().invoke(
        app,
        [
            "workflow",
            "connect",
            WORKFLOW,
            "--cli",
            cli,
            "--all-projects",
            "--key-stdin",
        ],
        input=SAVED,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(file.read_text()) == dict(
        enabled=True, workflow_id=WORKFLOW, agent_id=cli, api_url=URL
    )
    assert not Path(".se/workflow.json").exists()
    assert [r.headers["Authorization"] for r in calls] == [f"Bearer {SAVED}"]


def test_each_cli_status(cli_file: tuple[str, Path]) -> None:
    """The CLI selector reports an enabled default with its source and no secret."""
    cli, file = cli_file
    result = CliRunner().invoke(app, ["workflow", "status", "--cli", cli])
    assert result.exit_code == 0, result.output
    assert str(file) in result.output and "Sending: on" in result.output
    assert INLINE not in result.output


def test_each_cli_off(cli_file: tuple[str, Path]) -> None:
    """Project off works with the CLI file alone and leaves that default intact."""
    cli, file = cli_file
    before = file.read_bytes()
    runner = CliRunner()
    result = runner.invoke(app, ["workflow", "off"])
    assert result.exit_code == 0, result.output
    assert file.read_bytes() == before
    assert (
        "Sending: off"
        in runner.invoke(app, ["workflow", "status", "--cli", cli]).output
    )


def test_each_cli_session(
    cli_file: tuple[str, Path],
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deliver a session to the worker without a project, login or saved key."""
    import io
    import sys

    from ge_cli._workflow_upload import main

    cli, file = cli_file
    home = file.parent
    sid = "66749dd3-84e3-4016-aa8f-c48cfe8ab500"
    stamp = math.ceil(file.stat().st_ctime) + 1
    now = datetime.fromtimestamp(stamp, UTC).isoformat()

    def deliver(**event: Any) -> None:
        """Run the worker's stdin entry point."""
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        main(cli)

    if cli == "claude-code":
        event = _event(file)
        Path(event["transcript_path"]).write_text(_message("hello", stamp))
        deliver(**event)
    elif cli == "grok":
        deliver(
            sessionId=sid,
            hookEventName="user_prompt_submit",
            prompt="hello",
            timestamp=now,
        )
        path = home / "agent-host/projects/p/agent-transcripts" / sid / f"{sid}.jsonl"
        path.parent.mkdir(parents=True)
        message = dict(content=[dict(type="text", text="hello")])
        path.write_text(json.dumps(dict(role="user", message=message)) + "\n")
        deliver(
            sessionId=sid,
            hookEventName="stop",
            reason="end_turn",
            transcriptPath=str(path),
            timestamp=datetime.fromtimestamp(stamp + 1, UTC).isoformat(),
        )
    elif cli == "antigravity":
        path = (
            Path.home()
            / ".gemini/antigravity-cli/brain"
            / sid
            / ".system_generated/logs/transcript_full.jsonl"
        )
        path.parent.mkdir(parents=True)
        row = dict(
            type="USER_INPUT",
            created_at=now,
            content="hello",
            status="DONE",
            step_index=1,
            source="fixture",
        )
        path.write_text(json.dumps(row) + "\n")
        deliver(
            conversationId=sid,
            rootConversationId=sid,
            hookEventName="PostInvocation",
            transcriptPath=str(path),
            cwd=str(Path.cwd()),
        )
    elif cli == "pi":
        path = Path.home() / "logs" / f"2026-12-22T10-52-09-957Z_{sid}.jsonl"
        path.parent.mkdir()
        header = dict(
            type="session", version=3, id=sid, cwd=str(Path.cwd()), timestamp=now
        )
        row = dict(
            type="message",
            id="e1",
            parentId=None,
            timestamp=now,
            message=dict(role="user", content=[dict(type="text", text="hello")]),
        )
        path.write_text(json.dumps(header) + "\n" + json.dumps(row) + "\n")
        deliver(session_id=sid, event="turn_end", session_file=str(path))
    else:
        path = home / "sessions/2026/12/22" / f"rollout-2026-12-22T10-05-16-{sid}.jsonl"
        path.parent.mkdir(parents=True)
        meta = dict(id=sid, session_id=sid, cli_version="0.179.0")
        item = dict(
            type="message",
            role="user",
            content=[dict(type="input_text", text="hello")],
        )
        path.write_text(
            "".join(
                json.dumps(dict(timestamp=now, ordinal=i, type=kind, payload=data))
                + "\n"
                for i, (kind, data) in enumerate(
                    [
                        ("session_meta", meta),
                        ("event_msg", {"type": "task_started"}),
                        ("response_item", item),
                    ]
                )
            )
        )
        deliver(session_id=sid, hook_event_name="Stop", transcript_path=str(path))
    assert [str(r.url) for r in calls] == [f"{URL}/workflows/{WORKFLOW}/batches"]
    assert calls[0].headers["Authorization"] == f"Bearer {INLINE}"
    body = json.loads(calls[0].content)
    assert (body["cli"], body["seat"]) == (cli, "editor")
    assert body["steps"][0]["message"] == "hello"


@pytest.mark.parametrize("override", [False, True])
def test_grok_masks_cli_and_saved_keys_before_writing(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    override: bool,
) -> None:
    """Grok must mask the file key and selected saved key even before upload."""
    home = Path.home() / "grok"
    monkeypatch.setenv("GROK_HOME", str(home))
    home.mkdir()
    settings.rename(home / settings.name)
    workflow = OTHER if override else WORKFLOW
    state.write_state(Path(".se/workflow.json"), {"workflow_id": workflow})
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    path = state.key_path(workflow)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SAVED)
    upload(
        dict(
            sessionId="session",
            hookEventName="post_tool_use",
            toolUseId="c1",
            toolResult={
                "type": "ReadFile",
                "FileContent": {"content": f"before {INLINE} {SAVED}"},
            },
        ),
        cli="grok",
    )
    [result] = state.home().glob("sessions/*/results/*.json")
    text = json.loads(result.read_text())["content"]
    assert "before" in text and INLINE not in text and SAVED not in text


def test_antigravity_capture_generation_reads_settings_file_without_heavy_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity capture matches settings.periods() with no heavy imports."""
    import os
    import subprocess
    import sys

    project = tmp_path / "project"
    project.mkdir()
    agy_config = tmp_path / ".gemini" / "config"
    agy_config.mkdir(parents=True)
    settings_file = agy_config / "standardenvs.json"
    settings_file.write_text(
        json.dumps(
            dict(
                enabled=True,
                agent_id="agy-seat",
                workflow_id=WORKFLOW,
                api_url=URL,
                api_key=INLINE,
            )
        )
    )
    settings_file.chmod(0o600)
    sid = "conv-settings-gen"
    transcript = (
        tmp_path
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / sid
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            dict(
                type="USER_INPUT",
                created_at=datetime.fromtimestamp(
                    math.ceil(settings_file.stat().st_ctime) + 1, UTC
                ).isoformat(),
                content="hello",
                status="DONE",
                step_index=1,
                source="fixture",
            )
        )
        + "\n"
    )
    payload = json.dumps(
        dict(
            hookEventName="Stop",
            conversationId=sid,
            rootConversationId=sid,
            transcriptPath=str(transcript),
            cwd=str(project),
            fullyIdle=True,
        )
    ).encode("utf-8")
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
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "SE_CONFIG_HOME": str(tmp_path / "config"),
    }
    result = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        input=payload,
        cwd=agy_config,
        env=env,
        capture_output=True,
        check=True,
    )
    report = json.loads(result.stdout.decode("utf-8"))
    assert report["heavy"] == []
    assert report["argv"][report["argv"].index("--generation") + 1] == "2"


def test_pull_command_uses_cli_default_and_disambiguates(
    settings: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`se workflow pull` uses CLI defaults and honors `--cli` when CLIs differ."""
    import hashlib

    run_id = "12345678-1234-4234-8234-123456789abd"
    content = b'{"steps":[]}'
    manifest = json.dumps(
        {
            "lane": "review",
            "folder": "2026-12-23-120000-12345678",
            "seats": [
                {
                    "sessions": [
                        {
                            "atif": "atif/codex/session.json",
                            "sha256": hashlib.sha256(content).hexdigest(),
                        }
                    ]
                }
            ],
        }
    ).encode()
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the saved manifest and ATIF file."""
        seen.append(request)
        return httpx.Response(
            200,
            content=manifest if request.url.path.endswith("run.json") else content,
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(respond))
    )
    runner = CliRunner()
    out_one = tmp_path / "out-one"
    res_one = runner.invoke(app, ["workflow", "pull", run_id, "--root", str(out_one)])
    assert res_one.exit_code == 0, res_one.output
    assert seen[0].headers["Authorization"] == f"Bearer {INLINE}"
    assert (
        str(seen[0].url) == f"{URL}/workflows/{WORKFLOW}/runs/{run_id}/files/run.json"
    )

    codex = Path.home() / "codex" / "standardenvs.json"
    state.write_state(
        codex,
        dict(
            enabled=True,
            workflow_id=OTHER,
            api_key=SAVED,
            api_url=URL + "/other",
        ),
    )
    ambiguous = runner.invoke(
        app, ["workflow", "pull", run_id, "--root", str(tmp_path / "out-ambig")]
    )
    assert ambiguous.exit_code == 1 and "--cli" in ambiguous.output

    seen.clear()
    out_two = tmp_path / "out-two"
    res_two = runner.invoke(
        app,
        ["workflow", "pull", run_id, "--root", str(out_two), "--cli", "codex"],
    )
    assert res_two.exit_code == 0, res_two.output
    assert seen[0].headers["Authorization"] == f"Bearer {SAVED}"
    assert (
        str(seen[0].url)
        == f"{URL}/other/workflows/{OTHER}/runs/{run_id}/files/run.json"
    )


def test_done_requires_cli_when_project_fallback_conflicts_with_inline_settings(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`done` compares the project fallback when another CLI lacks a settings file."""
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    saved = state.key_path(WORKFLOW)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(SAVED)
    state.write_state(
        settings,
        dict(
            enabled=True,
            agent_id="editor",
            workflow_id=WORKFLOW,
            api_url=URL + "/other",
            api_key=INLINE,
        ),
    )
    monkeypatch.setenv("SE_WORKFLOW_RUN", "run")
    runner = CliRunner()

    ambiguous = runner.invoke(app, ["workflow", "done"])
    assert ambiguous.exit_code == 1 and "--cli" in ambiguous.output
    assert not calls

    claude = runner.invoke(app, ["workflow", "done", "--cli", "claude-code"])
    assert claude.exit_code == 0, claude.output
    assert [str(r.url) for r in calls] == [f"{URL}/other/workflows/{WORKFLOW}/end"]
    assert calls[0].headers["Authorization"] == f"Bearer {INLINE}"

    calls.clear()
    codex = runner.invoke(app, ["workflow", "done", "--cli", "codex"])
    assert codex.exit_code == 0, codex.output
    assert [str(r.url) for r in calls] == [f"{URL}/workflows/{WORKFLOW}/end"]
    assert calls[0].headers["Authorization"] == f"Bearer {SAVED}"


def test_done_allows_project_and_inline_matching_same_target(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Matching project and inline workflow, key and address need no `--cli`."""
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    saved = state.key_path(WORKFLOW)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(SAVED)
    state.write_state(
        settings,
        dict(
            enabled=True,
            agent_id="editor",
            workflow_id=WORKFLOW,
            api_url=URL + "/",
            api_key=SAVED,
        ),
    )
    monkeypatch.setenv("SE_WORKFLOW_RUN", "run")
    result = CliRunner().invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert [str(r.url) for r in calls] == [f"{URL}/workflows/{WORKFLOW}/end"]
    assert calls[0].headers["Authorization"] == f"Bearer {SAVED}"


def test_status_reports_sending_off_when_project_connection_refused(
    settings: Path,
) -> None:
    """Signed-out or invalid-URL project connections report Sending: off."""
    settings.unlink()
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    saved = state.key_path(WORKFLOW)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(SAVED)
    runner = CliRunner()

    signed_out = runner.invoke(app, ["workflow", "status"])
    assert signed_out.exit_code == 0, signed_out.output
    assert "Address: not signed in (se auth)" in signed_out.output
    assert "Key: saved by connect" in signed_out.output
    assert "Sending: off (not signed in: run se auth) (default)" in signed_out.output

    login = _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    login.write_text(json.dumps({"url": f"{URL}?bad=1", "key": "login-fixture-value"}))
    bad_url = runner.invoke(app, ["workflow", "status"])
    assert bad_url.exit_code == 0, bad_url.output
    assert "Sending: off (invalid API address) (default)" in bad_url.output


def test_done_cli_filters_sessions_to_selected_cli(
    settings: Path, calls: list[httpx.Request]
) -> None:
    """`se workflow done --cli X` ends X's latest run, not another CLI's newer run."""
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    saved = state.key_path(WORKFLOW)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(SAVED)
    settings.unlink()
    project = str(Path.cwd().resolve())
    for cli_name, run_name, sent_at in (
        ("claude-code", "claude-run", "2026-12-23T10:00:00Z"),
        ("codex", "codex-run", "2026-12-23T10:05:00Z"),
    ):
        state.write_state(
            state.home() / "sessions" / f"{cli_name}.json",
            {
                "project": project,
                "workflow_id": WORKFLOW,
                "cli": cli_name,
                "run": run_name,
                "last_sent_at": sent_at,
            },
        )
    result = CliRunner().invoke(app, ["workflow", "done", "--cli", "claude-code"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert json.loads(calls[0].content) == {**state.RUN_ENDED, "run": "claude-run"}


def test_uploader_records_invalid_workflow_id_for_api_key(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Broken inline `workflow_id` records `last_error` in enqueue and Grok hook."""
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    bad = {"enabled": True, "api_key": INLINE, "api_url": URL}
    state.write_state(settings, bad)
    event = _event(settings)
    Path(event["transcript_path"]).write_text(
        _message("hi", settings.stat().st_ctime + 1)
    )
    upload(event)
    assert not calls
    claude_rows = [
        row
        for _, row in state.sessions(Path.cwd(), WORKFLOW)
        if row.get("cli") == "claude-code"
    ]
    assert len(claude_rows) == 1
    assert claude_rows[0]["last_error"]["message"] == "Invalid workflow_id for api_key"

    grok_home = Path.home() / "grok"
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    state.write_state(grok_home / "standardenvs.json", bad)
    upload(
        dict(
            sessionId="grok-bad",
            hookEventName="post_tool_use",
            toolUseId="c1",
            toolResult={"type": "ReadFile", "FileContent": {"content": "hello"}},
        ),
        cli="grok",
    )
    grok_rows = [
        row
        for _, row in state.sessions(Path.cwd(), WORKFLOW)
        if row.get("cli") == "grok"
    ]
    assert len(grok_rows) == 1
    assert grok_rows[0]["last_error"]["message"] == "Invalid workflow_id for api_key"


def test_upload_skips_quietly_when_inline_key_names_another_workflow(
    settings: Path, calls: list[httpx.Request]
) -> None:
    """An inline key for workflow A does not wake uploads for unconnected workflow B."""
    codex_cfg = Path.home() / "codex" / "standardenvs.json"
    state.write_state(
        codex_cfg,
        dict(enabled=True, workflow_id=OTHER, api_key=INLINE, api_url=URL),
    )
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    sid = "66749dd3-84e3-4016-aa8f-c48cfe8ab500"
    rollout = (
        codex_cfg.parent
        / "sessions/2026/12/23"
        / f"rollout-2026-12-23T10-00-00-{sid}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text("{}\n")
    upload(
        dict(session_id=sid, hook_event_name="Stop", transcript_path=str(rollout)),
        cli="codex",
    )
    assert not calls
    assert state.sessions(Path.cwd(), WORKFLOW) == []


def test_antigravity_delayed_stop_across_settings_edit_loses_stale_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Stop captured before a second settings edit cannot clear the post-edit hold."""
    import io
    import os
    import subprocess
    import sys

    from ge_cli import _workflow_upload

    project = tmp_path / "project"
    project.mkdir()
    agy_config = tmp_path / ".gemini" / "config"
    agy_config.mkdir(parents=True)
    cfg = agy_config / "standardenvs.json"
    base_data = dict(
        enabled=True,
        agent_id="agy-1",
        workflow_id=WORKFLOW,
        api_url=URL,
        api_key=INLINE,
    )
    cfg.write_text(json.dumps(base_data))
    cfg.chmod(0o600)
    t1 = cfg.stat().st_ctime

    sid = "conv-repeat-edit"
    transcript = (
        tmp_path
        / ".gemini/antigravity-cli/brain"
        / sid
        / ".system_generated/logs/transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            dict(
                type="USER_INPUT",
                created_at=datetime.fromtimestamp(t1 + 0.1, UTC).isoformat(),
                content="turn-1",
                status="DONE",
                step_index=1,
                source="fixture",
            )
        )
        + "\n"
    )
    payload = json.dumps(
        dict(
            hookEventName="Stop",
            conversationId=sid,
            rootConversationId=sid,
            transcriptPath=str(transcript),
            cwd=str(project),
            fullyIdle=True,
        )
    ).encode("utf-8")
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
            "print(json.dumps({'argv': seen[0]}))",
        ]
    )
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "SE_CONFIG_HOME": str(tmp_path / "config"),
    }
    res = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        input=payload,
        cwd=agy_config,
        env=env,
        capture_output=True,
        check=True,
    )
    argv = json.loads(res.stdout.decode("utf-8"))["argv"]
    assert "--reset" in argv

    # Edit standardenvs.json so ctime advances (still len == 2, different reset_time)
    while time.time() <= t1 + 0.05:
        time.sleep(0.01)
    tmp_cfg = cfg.with_suffix(".tmp")
    tmp_cfg.write_text(json.dumps({**base_data, "agent_id": "agy-2"}))
    tmp_cfg.chmod(0o600)
    tmp_cfg.replace(cfg)
    assert cfg.stat().st_ctime > t1

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        _workflow_upload,
        "_enqueue",
        lambda adapter, path, accepted, *args, **kw: captured.append(
            dict(accepted.wake)
        ),
    )
    cli_arg, wait_flag, pos_arg, gen_arg, reset_arg, at_arg = (
        _workflow_upload._parse_argv(argv[argv.index("ge_cli._workflow_upload") + 1 :])
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload.decode("utf-8")))
    _workflow_upload.main(
        cli_arg,
        wait=wait_flag,
        pos=pos_arg,
        generation=gen_arg,
        reset=reset_arg,
        at=at_arg,
    )
    assert len(captured) == 1
    assert captured[0]["generation"] == 0


def test_done_printed_pull_command_includes_cli_when_passed(
    settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`done` appends `--cli <cli>` to the printed pull command only when given."""
    returned = "12345678-1234-4234-8234-123456789abd"

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a valid UUID `run_id` from `/end`."""
        return httpx.Response(200, json={"run_id": returned, "ended_at": "now"})

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(respond))
    )
    monkeypatch.setenv("SE_WORKFLOW_RUN", "run")
    runner = CliRunner()

    plain = runner.invoke(app, ["workflow", "done"])
    assert plain.exit_code == 0, plain.output
    assert f"download it with: se workflow pull {returned}\n" in plain.output

    codex = Path.home() / "codex" / "standardenvs.json"
    state.write_state(
        codex,
        dict(
            enabled=True,
            workflow_id=OTHER,
            api_key=SAVED,
            api_url=URL + "/other",
        ),
    )
    with_cli = runner.invoke(app, ["workflow", "done", "--cli", "codex"])
    assert with_cli.exit_code == 0, with_cli.output
    assert (
        f"download it with: se workflow pull {returned} --cli codex\n"
        in with_cli.output
    )


def test_session_end_completes_when_settings_edited_during_wait(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SessionEnd whose settings change during the wait still ends the run."""
    real_sleep = time.sleep
    event = _event(settings)
    path = Path(event["transcript_path"])
    t0 = settings.stat().st_ctime
    path.write_text(_message("first", t0 + 0.01))
    upload(event)
    assert [str(r.url) for r in calls] == [f"{URL}/workflows/{WORKFLOW}/batches"]
    calls.clear()

    with path.open("a") as stream:
        stream.write(_message("unsent-before-edit", t0 + 0.02))

    def edit(seconds: float) -> None:
        """Edit settings while `_take_wakes` sleeps."""
        while time.time() <= t0 + 0.03:
            real_sleep(0.005)
        data = json.loads(settings.read_text())
        data.update(agent_id="new-seat", api_url=URL + "/new", api_key=SAVED)
        state.write_state(settings, data)
        assert settings.stat().st_ctime > t0 + 0.02

    with monkeypatch.context() as patch:
        patch.setattr(time, "sleep", edit)
        upload({**event, "hook_event_name": "SessionEnd"})
    assert [str(r.url) for r in calls] == [f"{URL}/new/workflows/{WORKFLOW}/end"]
    assert calls[0].headers["Authorization"] == f"Bearer {SAVED}"
    assert not any(b"unsent-before-edit" in r.content for r in calls)


def test_first_read_uses_updated_seat_when_settings_edited_during_wait(
    settings: Path, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unstarted session picks up a seat edited during the coalescing wait."""
    event = _event(settings)
    path = Path(event["transcript_path"])
    path.write_text(_message("before-edit", settings.stat().st_ctime - 1))

    def edit(seconds: float) -> None:
        """Rename `agent_id` and append a post-edit message during the wait."""
        data = json.loads(settings.read_text())
        data["agent_id"] = "renamed-seat"
        state.write_state(settings, data)
        with path.open("a") as stream:
            stream.write(_message("after-edit", settings.stat().st_ctime + 2))

    with monkeypatch.context() as patch:
        patch.setattr(time, "sleep", edit)
        upload(event)
    assert [str(r.url) for r in calls] == [f"{URL}/workflows/{WORKFLOW}/batches"]
    body = json.loads(calls[0].content)
    assert body["seat"] == "renamed-seat"
    assert [s["message"] for s in body["steps"]] == ["after-edit"]


@pytest.mark.parametrize("change", [{"workflow_id": OTHER}, {"enabled": False}])
def test_settings_edit_during_wait_to_other_workflow_or_disabled_sends_nothing(
    settings: Path,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    """Switching to another workflow or disabling during the wait sends nothing."""
    event = _event(settings)
    path = Path(event["transcript_path"])
    path.write_text(_message("first", settings.stat().st_ctime + 1))
    upload(event)
    assert len(calls) == 1
    calls.clear()

    def edit(seconds: float) -> None:
        """Apply a workflow change or pause during the wait."""
        data = json.loads(settings.read_text())
        data.update(change)
        state.write_state(settings, data)

    with monkeypatch.context() as patch:
        patch.setattr(time, "sleep", edit)
        upload({**event, "hook_event_name": "SessionEnd"})
    assert calls == []


def test_status_cli_filters_sessions_on_project_fallback(settings: Path) -> None:
    """`status --cli codex` hides Claude's batch/error on project fallback."""
    settings.unlink()
    state.write_state(Path(".se/workflow.json"), {"workflow_id": WORKFLOW})
    _push.save_login(_push.Login(url=URL, key="login-fixture-value"))
    saved = state.key_path(WORKFLOW)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(SAVED)
    state.write_state(
        state.home() / "sessions" / "claude-only.json",
        {
            "project": str(Path.cwd().resolve()),
            "workflow_id": WORKFLOW,
            "cli": "claude-code",
            "run": "claude-run",
            "last_batch": 7,
            "last_sent_at": "2026-12-23T10:00:00Z",
            "last_error": {"at": "2026-12-23T10:01:00Z", "message": "claude failure"},
        },
    )
    runner = CliRunner()

    codex = runner.invoke(app, ["workflow", "status", "--cli", "codex"])
    assert codex.exit_code == 0, codex.output
    assert "Last batch: none" in codex.output
    assert "Last error: none" in codex.output
    assert "claude failure" not in codex.output

    shared = runner.invoke(app, ["workflow", "status"])
    assert shared.exit_code == 0, shared.output
    assert "Last batch: 7 at 2026-12-23T10:00:00Z" in shared.output
    assert "Last error: claude failure" in shared.output
