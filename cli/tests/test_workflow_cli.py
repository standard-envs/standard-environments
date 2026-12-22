"""Workflow connection is project-local and credentials stay private."""

import json
from pathlib import Path
from uuid import UUID

from typer.testing import CliRunner

from ge_cli.main import app

WORKFLOW_ID = "12345678-1234-4234-8234-123456789abc"


def test_connect_keeps_key_out_of_project(tmp_path, monkeypatch):
    """A committed project file carries only the ID; the key stays in user config."""
    project = tmp_path / "project"
    config = tmp_path / "config"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SE_CONFIG_HOME", str(config))
    result = CliRunner().invoke(
        app, ["workflow", "connect", WORKFLOW_ID], input="private-key\n"
    )
    assert result.exit_code == 0, result.output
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
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="workflow-secret\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test/api/ge", key="login-secret"))
    for name, date, run in [
        ("old", "2026-01-01T00:00:00Z", "old"),
        ("new", "2026-02-01T00:00:00Z", "new"),
    ]:
        _workflow_state.write_state(
            _workflow_state.home() / "sessions" / f"{name}.json",
            {
                "project": str(project),
                "workflow_id": WORKFLOW_ID,
                "run": run,
                "last_sent_at": date,
            },
        )
    requests = []

    def handler(request):
        """Capture the real request without contacting a server."""
        requests.append(request)
        return httpx.Response(
            200, json={"run_id": "id", "ended_at": "2026-02-01T00:00:00Z"}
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
    assert json.loads(requests[0].content) == {"run": "new"}


def test_hook_launches_detached_uploader_with_inherited_stdin(monkeypatch):
    """The hook leaves stdin untouched and isolates the background process."""
    import subprocess
    import sys

    from ge_cli import _entry

    calls = []
    monkeypatch.setattr(
        subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    _entry.launch_hook()
    assert calls == [
        (
            ([sys.executable, "-P", "-m", "ge_cli._workflow_upload"],),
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


def test_hook_passes_large_payload_unchanged_to_detached_child(tmp_path):
    """A payload larger than a pipe buffer is consumed by the uploader itself."""
    import os
    import select
    import subprocess
    import sys

    module_dir = tmp_path / "modules"
    module_dir.mkdir()
    capture = tmp_path / "capture"
    signal = tmp_path / "signal"
    os.mkfifo(signal)
    (tmp_path / "sitecustomize.py").write_text(
        f"import ge_cli\nge_cli.__path__.insert(0, {str(module_dir)!r})\n"
    )
    (module_dir / "_workflow_upload.py").write_text(
        "import os, sys\n"
        f"open({str(capture)!r}, 'wb').write(sys.stdin.buffer.read())\n"
        f"fd = os.open({str(signal)!r}, os.O_WRONLY)\n"
        "os.write(fd, b'1')\nos.close(fd)\n"
    )
    reader = os.open(signal, os.O_RDONLY | os.O_NONBLOCK)
    try:
        payload = b'{"resume":"' + b"x" * 200000 + b'"}'
        env = {**os.environ, "PYTHONPATH": str(tmp_path)}
        result = subprocess.run(
            [str(Path(sys.executable).parent / "se"), "workflow", "hook"],
            input=payload,
            env=env,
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
    assert json.loads(requests[0].content) == {"run": "explicit", "lane": "team-lane"}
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
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["workflow", "connect", WORKFLOW_ID], input="key\n"
        ).exit_code
        == 0
    )
    _push.save_login(_push.Login(url="https://example.test", key="login"))
    _workflow_state.write_state(
        _workflow_state.home() / "sessions" / "session.json",
        {
            "project": str(tmp_path),
            "workflow_id": WORKFLOW_ID,
            "run": "latest",
            "lane": "builder",
            "last_sent_at": "2026-01-01T00:00:00Z",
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
    assert json.loads(requests[0].content) == {"run": "latest", "lane": "builder"}


def test_connect_reads_key_from_stdin_without_prompt(tmp_path, monkeypatch):
    """A noninteractive lane can connect without printing the supplied key."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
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
    from ge_cli import _workflow_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW_ID)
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
    import shutil
    import subprocess
    import sys

    from ge_cli import _entry

    project = tmp_path / "project"
    project.mkdir()
    trusted = tmp_path / "trusted" / "ge_cli"
    trusted.mkdir(parents=True)
    (trusted / "__init__.py").write_text("")
    shutil.copyfile(_entry.__file__, trusted / "_entry.py")
    signal = tmp_path / "signal"
    os.mkfifo(signal)
    uploader = (
        "import os\n"
        f"fd = os.open({str(signal)!r}, os.O_WRONLY)\n"
        "os.write(fd, b'1')\nos.close(fd)\n"
    )
    (trusted / "_workflow_upload.py").write_text(uploader)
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
            [str(Path(sys.executable).parent / "se"), "workflow", "hook"],
            cwd=project,
            env={**os.environ, "PYTHONPATH": str(trusted.parent)},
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
    import pytest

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

    import pytest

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
    assert _entry.main() is None
    assert capsys.readouterr() == ("", "")
