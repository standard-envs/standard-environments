"""Workflow connection is project-local and credentials stay private."""

import json
from pathlib import Path
from uuid import UUID

import pytest
from typer.testing import CliRunner

from ge_cli.main import app

WORKFLOW_ID = "12345678-1234-4234-8234-123456789abc"
PULLED_RUN_ID = "87654321-4321-4321-8321-876543210abc"
API_URL = "https://example.test/api/ge"


@pytest.fixture(autouse=True)
def _agent_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep workflow lookups inside the test's own CLI homes."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))


def _stub_connect_api(
    monkeypatch,
    *,
    url: str = API_URL,
    save: bool = True,
    name: str = "Demo",
) -> None:
    """Provide a CLI login and stub `GET /workflows/{id}` to return *name*."""
    import httpx

    from ge_cli import _push

    login = _push.Login(url=url, key="login-secret")
    if save:
        _push.save_login(login)
    else:
        monkeypatch.setattr(_push, "load_login", lambda: login)

    def handler(_request):
        """Return verified metadata for the test workflow."""
        return httpx.Response(200, json={"workflow_id": WORKFLOW_ID, "name": name})

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_connect_keeps_key_out_of_project(tmp_path, monkeypatch):
    """A committed project file carries only the ID; the key stays in user config."""
    project = tmp_path / "project"
    config = tmp_path / "config"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(config))
    _stub_connect_api(monkeypatch)
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID], input="private-key\n"
    )
    assert result.exit_code == 0, result.output
    assert "Demo" in result.output and API_URL in result.output
    assert json.loads((project / ".se" / "workflow.json").read_text()) == {
        "workflow_id": str(UUID(WORKFLOW_ID))
    }
    assert "private-key" not in result.output
    assert all(
        "private-key" not in path.read_text()
        for path in project.rglob("*")
        if path.is_file()
    )
    keyfiles = [
        path
        for path in config.rglob("*")
        if path.is_file() and "private-key" in path.read_text()
    ]
    assert len(keyfiles) == 1
    assert keyfiles[0].stat().st_mode & 0o777 == 0o600


def test_off_preserves_project_and_connect_reenables(tmp_path, monkeypatch):
    """Turning tracing off keeps the shared config and reconnect turns it on."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
        ).exit_code
        == 0
    )
    config = project / ".se" / "workflow.json"
    before = config.read_bytes()
    assert runner.invoke(app, ["workflow", "off"]).exit_code == 0
    assert config.read_bytes() == before
    assert "Sending: off" in runner.invoke(app, ["workflow", "status"]).output
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
        ).exit_code
        == 0
    )
    assert "Sending: on" in runner.invoke(app, ["workflow", "status"]).output


def test_connect_refuses_a_key_file_symlink(tmp_path, monkeypatch):
    """An existing key symlink cannot overwrite its target."""
    from ge_cli import _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch)
    target = tmp_path / "target"
    target.write_text("untouched")
    path = _workflow_state.key_path(WORKFLOW_ID)
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
    )
    assert result.exit_code != 0
    assert target.read_text() == "untouched"
    assert not (tmp_path / ".se" / "workflow.json").exists()


def test_done_uses_last_sent_session_and_workflow_key(tmp_path, monkeypatch):
    """The end request uses this project's latest run and its dedicated key."""
    import httpx

    from ge_cli import _push, _workflow_state

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SE_WORKFLOW_RUN", raising=False)
    _stub_connect_api(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="workflow-secret\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test/api/ge", key="login-secret"))
    for name, run, ended in [
        ("old", "old", True),
        ("new", "new", False),
    ]:
        _workflow_state.write_state(
            _workflow_state.home() / "leads" / f"{name}.json",
            {
                "project": str(project),
                "workflow_id": WORKFLOW_ID,
                "cli": "claude-code",
                "session": name,
                "run": run,
                "ended": ended,
            },
        )
    requests = []

    def handler(request):
        """Capture the real request without contacting a server."""
        requests.append(request)
        return httpx.Response(
            200,
            json={"run_id": PULLED_RUN_ID, "ended_at": "2026-02-01T00:00:00Z"},
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert len(requests) == 1
    assert (
        str(requests[0].url)
        == f"https://example.test/api/ge/workflows/{WORKFLOW_ID}/end"
    )
    assert requests[0].headers["Authorization"] == "Bearer workflow-secret"
    assert json.loads(requests[0].content) == {
        **_workflow_state.RUN_ENDED,
        "run": "new",
    }
    assert "Ended run new" in result.output
    assert (
        "Once the site has saved it, download it with: "
        f"se workflow pull {PULLED_RUN_ID}" in result.output
    )


def test_done_prints_server_run_id_for_named_run(tmp_path, monkeypatch):
    """A named successful end prints the server run ID for pull."""
    import httpx

    from ge_cli import _push, _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_RUN", "explicit")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "team-lane")
    _stub_connect_api(monkeypatch, url="https://example.test")
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="key\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test", key="login"))
    requests = []

    def handler(request):
        """Return the server's end-receipt shape for the named run."""
        requests.append(request)
        return httpx.Response(
            200,
            json={"run_id": PULLED_RUN_ID, "ended_at": "2026-02-01T00:00:00Z"},
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert json.loads(requests[0].content) == {
        **_workflow_state.RUN_ENDED,
        "run": "explicit",
        "lane": "team-lane",
    }
    assert "Ended run explicit" in result.output
    assert (
        "Once the site has saved it, download it with: "
        f"se workflow pull {PULLED_RUN_ID}" in result.output
    )


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"not json", id="not-json"),
        pytest.param(b"[]", id="non-object"),
        pytest.param(b"{}", id="missing-run-id"),
        pytest.param(b'{"run_id":"not-a-uuid"}', id="invalid-run-id"),
    ],
)
def test_done_succeeds_when_receipt_has_no_parseable_run_id(
    tmp_path, monkeypatch, body
):
    """An unreadable run ID does not undo a successful end."""
    import httpx

    from ge_cli import _push

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_RUN", "explicit")
    _stub_connect_api(monkeypatch, url="https://example.test")
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="key\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test", key="login"))

    def handler(_request):
        """Return the selected malformed or incomplete end receipt."""
        return httpx.Response(200, content=body)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert "Ended run explicit" in result.output
    assert "download it with:" not in result.output


def test_hook_launches_detached_uploader_with_inherited_stdin(monkeypatch):
    """The hook leaves stdin untouched and isolates the background process."""
    import subprocess
    import sys

    from ge_cli import _entry

    calls = []
    monkeypatch.setattr(
        subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    monkeypatch.setattr(_entry.time, "time", lambda: 7.5)
    _entry.launch_hook()
    assert calls == [
        (
            ([sys.executable, "-PE", "-m", "ge_cli._workflow_upload", "--at=7.5"],),
            {
                "stdin": None,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "start_new_session": True,
            },
        )
    ]


def test_hook_swallows_spawn_failure(monkeypatch):
    """An unavailable uploader never breaks the agent using the hook."""
    import subprocess

    from ge_cli import _entry

    def fail(*args, **kwargs):
        """Simulate a failed process launch."""
        raise OSError("unavailable")

    monkeypatch.setattr(subprocess, "Popen", fail)
    _entry.launch_hook()


def _installed_se(folder: Path, uploader: str) -> list[str]:
    """Install our entry point with a stand-in *uploader*; the start of its command."""
    import shutil
    import sys

    from ge_cli import _entry

    name = f"python{sys.version_info.major}.{sys.version_info.minor}"
    package = folder / "lib" / name / "site-packages" / "ge_cli"
    package.mkdir(parents=True)
    for module in ("__init__.py", "_entry.py"):
        shutil.copyfile(Path(_entry.__file__).with_name(module), package / module)
    (package / "_workflow_upload.py").write_text(uploader)
    base = Path(sys.executable).resolve()
    (folder / "pyvenv.cfg").write_text(f"home = {base.parent}\n")
    (folder / "bin").mkdir()
    (folder / "bin" / "python").symlink_to(base)
    se = Path(sys.executable).with_name("se")
    return [str(folder / "bin" / "python"), "-PE", str(se), "workflow", "hook"]


def test_hook_passes_large_payload_unchanged_to_detached_child(tmp_path):
    """A payload larger than a pipe buffer is consumed by the uploader itself."""
    import os
    import select
    import subprocess

    capture = tmp_path / "capture"
    signal = tmp_path / "signal"
    os.mkfifo(signal)
    command = _installed_se(
        tmp_path / "installed",
        "import os, sys\n"
        f"open({str(capture)!r}, 'wb').write(sys.stdin.buffer.read())\n"
        f"fd = os.open({str(signal)!r}, os.O_WRONLY)\n"
        "os.write(fd, b'1')\nos.close(fd)\n",
    )
    reader = os.open(signal, os.O_RDONLY | os.O_NONBLOCK)
    try:
        payload = b'{"resume":"' + b"x" * 200000 + b'"}'
        result = subprocess.run(
            command,
            input=payload,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0
        assert select.select([reader], [], [], 10)[0]
        assert os.read(reader, 1) == b"1"
        assert capture.read_bytes() == payload
    finally:
        os.close(reader)


def test_done_missing_run_never_contacts_server(tmp_path, monkeypatch):
    """A project with no sent session has no default run to end."""
    import httpx

    from ge_cli import _push

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SE_WORKFLOW_RUN", raising=False)
    _stub_connect_api(monkeypatch, url="https://example.test")
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test", key="login"))
    requests = []

    def handler(request):
        """Record an unexpected request to the platform."""
        requests.append(request)
        return httpx.Response(500)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 1
    assert "no run to end" in result.output
    assert requests == []


def test_project_lookup_does_not_escape_git_root(tmp_path):
    """A repository never inherits a workflow from a parent directory."""
    from ge_cli import _workflow_state

    outside = tmp_path / ".se" / "workflow.json"
    outside.parent.mkdir()
    outside.write_text('{"workflow_id":"other"}')
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    child = repo / "child"
    child.mkdir()
    assert _workflow_state.project_config(child) == repo / ".se" / "workflow.json"


def test_status_does_not_print_workflow_key_from_error(tmp_path, monkeypatch):
    """Even an uploader error containing the key cannot reveal it in status."""
    from ge_cli import _workflow_state

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="secret-key-value\n"
        ).exit_code
        == 0
    )
    _workflow_state.write_state(
        _workflow_state.home() / "sessions" / "session.json",
        {
            "project": str(project),
            "workflow_id": WORKFLOW_ID,
            "last_error": {
                "at": "2026-01-01T00:00:00Z",
                "status": 401,
                "message": "error for secret-key-value",
            },
        },
    )
    result = runner.invoke(app, ["workflow", "status"])
    assert result.exit_code == 0
    assert "secret-key-value" not in result.output
    assert "error for" in result.output


def test_entry_dispatches_other_commands_to_existing_cli(monkeypatch):
    """The fast hook dispatch leaves ordinary CLI commands on the main app."""
    import sys

    from ge_cli import _entry, main

    called = []
    monkeypatch.setattr(sys, "argv", ["se", "--help"])
    monkeypatch.setattr(main, "app", lambda: called.append("ordinary command"))
    _entry.main()
    assert called == ["ordinary command"]


def test_status_reports_project_without_saved_key(tmp_path, monkeypatch):
    """A cloned project without its user's workflow key is not sending."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"workflow_id": WORKFLOW_ID}))
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 0
    assert "Sending: off" in result.output
    assert "no key" in result.output.lower()


def test_status_reports_invalid_project_id(tmp_path, monkeypatch):
    """A malformed checked-in workflow ID produces a useful error, not a crash."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    config.write_text('{"workflow_id": 42}')
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 1
    assert "no workflow connected" in result.output


def test_done_uses_named_run_and_404_is_finished(tmp_path, monkeypatch):
    """An explicit run takes precedence and a missing run needs no further end."""
    import httpx

    from ge_cli import _push, _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_RUN", "explicit")
    monkeypatch.setenv("SE_WORKFLOW_LANE", "team-lane")
    _stub_connect_api(monkeypatch, url="https://example.test")
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="key\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test", key="login"))
    path = _workflow_state.home() / "sessions" / "session.json"
    original = {
        "project": str(tmp_path),
        "workflow_id": WORKFLOW_ID,
        "run": "other",
        "last_sent_at": "2026-01-01T00:00:00Z",
    }
    _workflow_state.write_state(path, original)
    requests = []

    def handler(request):
        """Return a missing run from the fake platform."""
        requests.append(request)
        return httpx.Response(404)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert "No run to end" in result.output
    assert json.loads(requests[0].content) == {
        **_workflow_state.RUN_ENDED,
        "run": "explicit",
        "lane": "team-lane",
    }
    assert json.loads(path.read_text()) == original


def test_connect_refuses_linked_project_directory_before_writing(tmp_path, monkeypatch):
    """A repository cannot redirect project configuration via a .se symlink."""
    project = tmp_path / "project"
    project.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (project / ".se").symlink_to(target, target_is_directory=True)
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch, save=False)
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
    )
    assert result.exit_code == 1
    assert ".se" in result.output and "symlink" in result.output
    assert not (target / "workflow.json").exists()
    assert not (tmp_path / "config").exists()


def test_connect_refuses_linked_project_file_before_writing(tmp_path, monkeypatch):
    """A repository cannot redirect its workflow file to another target."""
    project = tmp_path / "project"
    (project / ".se").mkdir(parents=True)
    target = tmp_path / "target"
    target.write_text("untouched")
    (project / ".se" / "workflow.json").symlink_to(target)
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch, save=False)
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
    )
    assert result.exit_code == 1
    assert "workflow.json" in result.output and "symlink" in result.output
    assert target.read_text() == "untouched"
    assert not (tmp_path / "config").exists()


def test_done_sends_lane_for_latest_session(tmp_path, monkeypatch):
    """The last sent run is ended in the lane where it was sent."""
    import httpx

    from ge_cli import _push, _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SE_WORKFLOW_RUN", raising=False)
    monkeypatch.delenv("SE_WORKFLOW_LANE", raising=False)
    _stub_connect_api(monkeypatch, url="https://example.test")
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="key\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test", key="login"))
    _workflow_state.write_state(
        _workflow_state.home() / "leads" / "session.json",
        {
            "project": str(tmp_path),
            "workflow_id": WORKFLOW_ID,
            "cli": "claude-code",
            "session": "latest",
            "run": "latest",
            "lane": "builder",
        },
    )
    requests = []

    def handler(request):
        """Capture the end request."""
        requests.append(request)
        return httpx.Response(
            200, json={"run_id": "id", "ended_at": "2026-01-01T00:00:00Z"}
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["workflow", "done"])
    assert result.exit_code == 0, result.output
    assert json.loads(requests[0].content) == {
        **_workflow_state.RUN_ENDED,
        "run": "latest",
        "lane": "builder",
    }


def test_connect_reads_key_from_stdin_without_prompt(tmp_path, monkeypatch):
    """A noninteractive lane can connect without printing the supplied key."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch)
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID, "--key-stdin"], input="secret-value\n"
    )
    assert result.exit_code == 0, result.output
    assert "secret-value" not in result.output
    assert "Workflow API key" not in result.output
    assert json.loads((tmp_path / ".se" / "workflow.json").read_text()) == {
        "workflow_id": WORKFLOW_ID
    }


def test_environment_workflow_overrides_project_and_off_still_wins(
    tmp_path, monkeypatch
):
    """The environment can connect worktrees without a project file."""
    from ge_cli import _push, _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW_ID)
    _push.save_login(_push.Login(url=API_URL, key="login-token"))
    key = _workflow_state.key_path(WORKFLOW_ID)
    key.parent.mkdir(parents=True)
    key.write_text("secret")
    runner = CliRunner()
    result = runner.invoke(app, ["workflow", "status"])
    assert result.exit_code == 0 and WORKFLOW_ID in result.output
    assert "Sending: on" in result.output
    assert runner.invoke(app, ["workflow", "off"]).exit_code == 0
    assert "Sending: off" in runner.invoke(app, ["workflow", "status"]).output
    assert not (tmp_path / ".se" / "workflow.json").exists()


def test_invalid_environment_workflow_does_not_fall_back(tmp_path, monkeypatch):
    """An invalid override is reported even if the project file is valid."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", "not-a-uuid")
    path = tmp_path / ".se" / "workflow.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"workflow_id": WORKFLOW_ID}))
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 1
    assert "workflow" in result.output.lower()


def test_empty_environment_workflow_uses_project_config(tmp_path, monkeypatch):
    """An empty environment override leaves the project connection in effect."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", "")
    path = tmp_path / ".se" / "workflow.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"workflow_id": WORKFLOW_ID}))
    result = CliRunner().invoke(app, ["workflow", "status"])
    assert result.exit_code == 0, result.output
    assert f"Workflow: {WORKFLOW_ID}" in result.output


def test_hook_does_not_import_a_project_shadow_package(tmp_path):
    """The detached child imports its uploader from the trusted environment."""
    import os
    import select
    import subprocess

    project = tmp_path / "project"
    project.mkdir()
    signal = tmp_path / "signal"
    os.mkfifo(signal)
    uploader = (
        "import os\n"
        f"fd = os.open({str(signal)!r}, os.O_WRONLY)\n"
        "os.write(fd, b'1')\nos.close(fd)\n"
    )
    command = _installed_se(tmp_path / "installed", uploader)
    shadow = project / "ge_cli"
    shadow.mkdir()
    marker = tmp_path / "shadow-executed"
    (shadow / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    (shadow / "_workflow_upload.py").write_text(uploader)
    reader = os.open(signal, os.O_RDONLY | os.O_NONBLOCK)
    try:
        result = subprocess.run(
            command,
            cwd=project,
            env={**os.environ, "PYTHONPATH": str(project)},
            input=b"{}",
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0
        assert select.select([reader], [], [], 10)[0]
        assert os.read(reader, 1) == b"1"
        assert not marker.exists()
    finally:
        os.close(reader)


def test_connect_reports_unsupported_dir_fd(tmp_path, monkeypatch):
    """Platforms without dir_fd receive a clear refusal before any write."""
    import os

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(os, "supports_dir_fd", set())
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID], input="secret\n"
    )
    assert result.exit_code == 1
    assert "workflow tracing is not supported on Windows yet" in result.output
    assert not (tmp_path / ".se").exists()


def test_linked_workflow_config_is_refused_for_every_lookup(tmp_path, monkeypatch):
    """Linked configuration cannot escape the project for commands or uploader."""

    from ge_cli import _workflow_state

    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW_ID)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "run")
    runner = CliRunner()
    for kind in ("directory", "file"):
        project = tmp_path / kind
        project.mkdir()
        outside = tmp_path / f"outside-{kind}"
        outside.mkdir()
        (outside / "workflow.json").write_text(json.dumps({"workflow_id": WORKFLOW_ID}))
        if kind == "directory":
            (project / ".se").symlink_to(outside, target_is_directory=True)
        else:
            (project / ".se").mkdir()
            (project / ".se" / "workflow.json").symlink_to(outside / "workflow.json")
        monkeypatch.chdir(project)
        with pytest.raises(ValueError, match="symlink"):
            _workflow_state.connection(project)
        for command in ("status", "off", "done"):
            result = runner.invoke(app, ["workflow", command])
            assert result.exit_code == 1
            assert "symlink" in result.output


def test_every_workflow_command_refuses_unsupported_platform_and_hook_is_quiet(
    tmp_path, monkeypatch, capsys
):
    """All workflow commands share the platform refusal, while the hook stays silent."""
    import os
    import subprocess
    import sys
    from collections.abc import Callable

    from ge_cli import _entry, _workflow, _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SE_WORKFLOW_ID", raising=False)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "run")
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"workflow_id": WORKFLOW_ID}))
    monkeypatch.setattr(os, "supports_dir_fd", set())
    runner = CliRunner()
    assert _workflow.app.registered_commands
    for command in _workflow.app.registered_commands:
        assert command.callback is not None
        name = command.name or command.callback.__name__.replace("_", "-")
        args = ["workflow", name]
        if name == "connect":
            args.append(WORKFLOW_ID)
        result = runner.invoke(app, args, input="secret\n")
        assert result.exit_code == 1, (name, result.output)
        assert "not supported on Windows yet" in result.output
        assert "Traceback" not in result.output
    with pytest.raises(ValueError, match="not supported on Windows yet"):
        _workflow_state.connection(tmp_path)

    def unavailable(*args, **kwargs):
        """Simulate a child process that cannot start."""
        raise OSError("unavailable")

    monkeypatch.setattr(subprocess, "Popen", unavailable)
    monkeypatch.setattr(sys, "argv", ["se", "workflow", "hook"])
    entrypoint: Callable[[], object] = _entry.main
    assert entrypoint() is None
    assert capsys.readouterr() == ("", "")


def test_connect_verifies_with_server(tmp_path, monkeypatch):
    """Connect checks the exact workflow URL with its own key before saving."""
    import httpx

    from ge_cli import _push

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _push.save_login(_push.Login(url=API_URL + "/", key="login-token"))
    requests = []

    def accept(request):
        """Return verified workflow metadata."""
        requests.append(request)
        return httpx.Response(
            200, json={"workflow_id": WORKFLOW_ID, "name": "My Research"}
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID, "--key-stdin"], input="first-key"
    )
    assert result.exit_code == 0, result.output
    assert (
        f"Connected workflow My Research ({WORKFLOW_ID}) at {API_URL}" in result.output
    )
    assert "first-key" not in result.output
    [request] = requests
    assert request.method == "GET"
    assert str(request.url) == f"{API_URL}/workflows/{WORKFLOW_ID}"
    assert request.headers["Authorization"] == "Bearer first-key"


def test_connect_requires_login_before_prompt(tmp_path, monkeypatch):
    """A signed-out first connection asks for sign-in without collecting a key."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    result = CliRunner().invoke(app, ["workflow", "connect", WORKFLOW_ID])
    assert result.exit_code == 1
    assert "se auth --url" in result.stderr
    assert "Workflow API key" not in result.output
    assert not (tmp_path / ".se").exists()
    assert not (tmp_path / "config").exists()


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("signed-out", "se auth --url"),
        ("unreachable", f"Could not reach {API_URL}"),
        (404, "server is too old"),
        (405, "server is too old"),
        (302, "server is too old"),
        ("html", "server is too old"),
        ("wrong-id", "server is too old"),
        ("empty-name", "server is too old"),
        (401, "key was not accepted"),
        (
            403,
            "create a new key for that workflow. "
            "A key made under Settings > API keys belongs to no workflow.",
        ),
        (503, "HTTP 503"),
    ],
    ids=str,
)
def test_connect_refusal_preserves_connection(tmp_path, monkeypatch, case, message):
    """A refused check leaves the prior workflow, key and off interval intact."""
    import httpx

    from ge_cli import _push
    from ge_cli import _workflow_state as state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    previous = "22345678-1234-4234-8234-123456789abc"
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"workflow_id": previous}))
    saved = state.key_path(previous)
    saved.parent.mkdir(parents=True)
    saved.write_text("first-key")
    marker = state.marker(tmp_path)
    state.write_state(marker, {"boundaries": [123]})
    before = {path: path.read_bytes() for path in (config, saved, marker)}
    if case != "signed-out":
        _push.save_login(_push.Login(url=API_URL, key="login-token"))

    def refuse(request):
        """Simulate a network error, incompatible server or rejected request."""
        if case == "unreachable":
            raise httpx.ConnectError("RAW_ERROR")
        if case == "html":
            return httpx.Response(200, html="<html>RAW_HTML</html>")
        if case == "wrong-id":
            return httpx.Response(200, json={"workflow_id": previous, "name": "RAW_ID"})
        if case == "empty-name":
            return httpx.Response(200, json={"workflow_id": WORKFLOW_ID, "name": ""})
        assert isinstance(case, int)
        return httpx.Response(case, text="RAW_BODY", headers={"location": "/login"})

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(refuse))
    )
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID, "--key-stdin"], input="second-key"
    )
    assert result.exit_code == 1, result.output
    assert message in result.stderr
    assert len(result.output.splitlines()) == 1
    if message == "server is too old":
        assert (
            API_URL in result.output
            and "not a Standard Environments API" in result.output
        )
    assert "second-key" not in result.output and "RAW_" not in result.output
    assert {path: path.read_bytes() for path in before} == before
    assert not state.key_path(WORKFLOW_ID).exists()
    assert not marker.with_suffix(".lock").exists()


def test_status_shows_address_or_not_signed_in(tmp_path, monkeypatch):
    """`se workflow status` shows where batches will be sent."""
    from ge_cli import _push

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"workflow_id": WORKFLOW_ID}))
    runner = CliRunner()

    without_login = runner.invoke(app, ["workflow", "status"])
    assert without_login.exit_code == 0, without_login.output
    assert "Address: not signed in" in without_login.output

    _push.save_login(_push.Login(url="https://platform.example/api/ge", key="secret"))
    with_login = runner.invoke(app, ["workflow", "status"])
    assert with_login.exit_code == 0, with_login.output
    assert "Address: https://platform.example/api/ge" in with_login.output


def test_connect_done_and_uploader_refuse_malformed_or_plain_http_urls(
    tmp_path, monkeypatch
):
    """An invalid port or a nonlocal HTTP URL must not cause an upload."""
    from ge_cli import _push, _workflow_batches, _workflow_cli, _workflow_state
    from ge_cli_core.scrubber import Scrubber

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    runner = CliRunner()

    # A nonnumeric port fails during URL parsing, before the mock transport.
    _stub_connect_api(monkeypatch, url="https://example.test:bad/api/ge")
    bad_connect = runner.invoke(
        app,
        ["workflow", "connect", WORKFLOW_ID, "--key-stdin"],
        input="ge-sk-secret.value\n",
    )
    assert bad_connect.exit_code == 1
    assert "Could not reach https://example.test:bad/api/ge." in bad_connect.output
    assert "Traceback" not in bad_connect.output
    assert not (project / ".se" / "workflow.json").exists()

    # Plain HTTP non-loopback URL is refused by shared workflow_url for every caller.
    with pytest.raises(_push.PushRefused, match="https://"):
        _workflow_state.workflow_url("http://example.com/api/ge", WORKFLOW_ID)

    # Connect cleanly first, then swap auth.json to plain HTTP for done.
    _stub_connect_api(monkeypatch)
    assert (
        runner.invoke(
            app,
            ["workflow", "connect", WORKFLOW_ID, "--key-stdin"],
            input="ge-sk-secret.value\n",
        ).exit_code
        == 0
    )
    _workflow_state.write_state(
        _workflow_state.home() / "leads" / "s.json",
        {
            "project": str(project),
            "workflow_id": WORKFLOW_ID,
            "cli": "claude-code",
            "session": "r1",
            "run": "r1",
        },
    )
    _push.save_login(_push.Login(url="http://example.com/api/ge", key="login"))
    bad_done = runner.invoke(app, ["workflow", "done"])
    assert bad_done.exit_code == 1
    assert "https://" in bad_done.output

    with _push.client() as client:
        dest = _workflow_batches.Destination(
            client,
            "https://example.test:bad/api/ge/workflows/" + WORKFLOW_ID,
            "ge-sk-secret.value",
            Scrubber(()),
            project,
            {"run": "r1"},
            _workflow_state.off_periods(project),
            _workflow_cli.WORKFLOW_CLIS[_workflow_cli.DEFAULT_CLI],
        )
        with pytest.raises(_workflow_batches.UploadFailed, match="network error"):
            dest.post("batches", {})


def test_connect_accepts_nonbreaking_space_and_joined_emoji_workflow_names(
    tmp_path, monkeypatch
):
    """Mac option-space (U+00A0) and joined emoji (U+200D) connect and sanitize."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch, name="Team\u00a0\U0001f469\u200d\U0001f4bb")
    result = CliRunner().invoke(
        app,
        ["workflow", "connect", WORKFLOW_ID, "--key-stdin"],
        input="ge-sk-secret.value\n",
    )
    assert result.exit_code == 0, result.output
    assert "Team" in result.output and API_URL in result.output
    assert "\u00a0" not in result.output and "\u200d" not in result.output
    assert json.loads((project / ".se" / "workflow.json").read_text()) == {
        "workflow_id": WORKFLOW_ID
    }


def test_connect_hides_a_key_echoed_in_the_workflow_name(tmp_path, monkeypatch):
    """A matching response must not expose the submitted credential in the name."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    _stub_connect_api(monkeypatch, name="Research second-key")
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID, "--key-stdin"], input="second-key"
    )
    assert result.exit_code == 0
    assert "Research" in result.output
    assert "second-key" not in result.output


@pytest.mark.parametrize(
    "case", ["connect", "status", "network", "old", "busy", "http"]
)
def test_workflow_output_omits_url_credentials(tmp_path, monkeypatch, case):
    """Keep the API host and path visible without printing private URL components."""
    import httpx

    from ge_cli import _push

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    scheme = "http" if case == "http" else "https"
    address = f"{scheme}://example.test:8443/api/ge"
    private = f"{scheme}://fixture-user:fixture-pass@example.test:8443/api/ge"
    _push.save_login(_push.Login(url=private, key="login-token"))
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"workflow_id": WORKFLOW_ID}))

    def reply(request):
        """Respond without sending the test URL outside the fixture."""
        if case == "network":
            raise httpx.ConnectError("down")
        if case == "old":
            return httpx.Response(404)
        if case == "busy":
            return httpx.Response(503)
        return httpx.Response(200, json={"workflow_id": WORKFLOW_ID, "name": "Demo"})

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(reply))
    )
    args = ["status"] if case == "status" else ["connect", WORKFLOW_ID, "--key-stdin"]
    result = CliRunner().invoke(app, ["workflow", *args], input="workflow-key")
    assert result.exit_code == (0 if case in ("status", "connect") else 1)
    if "fixture-" in result.output:
        pytest.fail("printed private URL components")
    assert address in result.output


@pytest.mark.parametrize("command", ["connect", "status"])
@pytest.mark.parametrize(
    "url",
    [
        42,
        None,
        {"url": API_URL},
        API_URL + "?token=fixture-query",
        API_URL + "#fixture-fragment",
        API_URL + "?",
        API_URL + "#",
        pytest.param(
            "https://fixture-user:fixture-pass@example.test:8443/api/ge"
            "?token=fixture-query#fixture-fragment",
            id="private-components",
        ),
    ],
)
def test_workflow_invalid_saved_address(tmp_path, monkeypatch, command, url):
    """Refuse a damaged or ambiguous API address before asking for a key."""
    from ge_cli import _push, _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    login = _push.save_login(_push.Login(url=API_URL, key="login-token"))
    login.write_text(json.dumps({"url": url, "key": "login-token"}))
    config = tmp_path / ".se" / "workflow.json"
    config.parent.mkdir()
    original = json.dumps({"workflow_id": WORKFLOW_ID})
    config.write_text(original)
    key = _workflow_state.key_path(WORKFLOW_ID)
    key.parent.mkdir(parents=True)
    key.write_text("original-key")
    monkeypatch.setattr(_push, "client", lambda: pytest.fail("attempted HTTP"))

    args = ["status"] if command == "status" else ["connect", WORKFLOW_ID]
    result = CliRunner().invoke(app, ["workflow", *args])
    if command == "connect":
        assert result.exit_code == 1
        assert result.output.strip() == "error: invalid API address", result.exception
    else:
        assert result.exit_code == 0, result.exception
        assert "Address: invalid API address" in result.output
    assert "fixture-" not in result.output
    assert config.read_text() == original
    assert key.read_text() == "original-key"
