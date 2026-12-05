"""Pin hosted fixture configuration and isolation admission without cloud calls."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.trace_studio_spike import cloud_sandbox, phase2


def _settings():
    """Build synthetic authority without any real identity or secrets."""
    return phase2.Settings.from_environment(
        {
            "TRACE_SPIKE_RELAY_ORIGIN": "https://sta279-test.a.run.app",
            "TRACE_SPIKE_SESSION": "sta279-test",
            "TRACE_SPIKE_LAUNCHER_TOKEN": "synthetic-launcher",
            "TRACE_SPIKE_BOOTSTRAP_TOKEN": "synthetic-browser",
        },
        relay=True,
    )


async def test_failed_admission_does_not_construct_terminal(monkeypatch, tmp_path):
    """The provider isolation proof must precede any browser-visible terminal."""
    sandbox = Mock(
        start=AsyncMock(side_effect=RuntimeError("denied")), close=AsyncMock()
    )
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=sandbox))
    terminal = Mock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    with pytest.raises(RuntimeError, match="denied"):
        await phase2.run_job(_settings(), tmp_path)
    terminal.assert_not_called()
    sandbox.close.assert_awaited_once()


@pytest.mark.parametrize("reason", ["command_failed", "shape_invalid", "checks_failed"])
async def test_isolation_refusal_logs_only_reason_and_boolean_checks(
    monkeypatch, tmp_path, capsys, reason
):
    """Refusal logs contain only fixed categories and check IDs before cleanup."""
    checks = (
        {key: key != "non_root" for key in cloud_sandbox.PROOF_KEYS}
        if reason == "checks_failed"
        else {}
    )
    refusal = cloud_sandbox.SandboxIsolationRefused(reason, checks)
    sandbox = Mock(start=AsyncMock(side_effect=refusal), close=AsyncMock())
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=sandbox))
    terminal = Mock()
    launcher = AsyncMock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    monkeypatch.setattr(phase2, "run_launcher", launcher)
    with pytest.raises(cloud_sandbox.SandboxIsolationRefused):
        await phase2.run_job(_settings(), tmp_path)
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {
            "fixture": "isolation_refused",
            "reason": reason,
            "checks": checks,
            "stage": "exec" if reason == "command_failed" else "probe",
            "errno": None,
        },
        {"fixture": "sandbox_cleanup_completed"},
    ]
    terminal.assert_not_called()
    launcher.assert_not_awaited()
    sandbox.close.assert_awaited_once()


@pytest.mark.parametrize("final_cleanup_code", [0, 1])
async def test_job_reports_refusal_and_cleanup_failure_separately(
    monkeypatch, tmp_path, capsys, final_cleanup_code
):
    """Delete failure keeps refusal checks and reports only proven cleanup success."""
    checks = {key: key != "non_root" for key in cloud_sandbox.PROOF_KEYS}
    runner = AsyncMock(
        side_effect=[
            cloud_sandbox.CommandResult(0, b""),
            cloud_sandbox.CommandResult(0, json.dumps(checks).encode()),
            cloud_sandbox.CommandResult(1, b"provider-secret /private/path KEY=value"),
            cloud_sandbox.CommandResult(final_cleanup_code, b"provider-secret"),
        ]
    )
    sandbox = cloud_sandbox.NamedCloudSandbox(
        "sta279-test",
        relay_origin="https://sta279-test.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=sandbox))
    terminal = Mock()
    launcher = AsyncMock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    monkeypatch.setattr(phase2, "run_launcher", launcher)
    with pytest.raises(cloud_sandbox.SandboxIsolationRefused) as refusal:
        await phase2.run_job(_settings(), tmp_path)
    assert refusal.value.checks == checks
    output = capsys.readouterr()
    assert output.err == ""
    assert [json.loads(line) for line in output.out.splitlines()] == [
        {
            "fixture": "isolation_refused",
            "reason": "checks_failed",
            "checks": checks,
            "stage": "probe",
            "errno": None,
        },
        {"fixture": "sandbox_cleanup_failed"},
        *([{"fixture": "sandbox_cleanup_completed"}] if not final_cleanup_code else []),
    ]
    terminal.assert_not_called()
    launcher.assert_not_awaited()
    assert runner.await_count == 4


async def test_job_cleans_sandbox_when_launcher_fails(monkeypatch, tmp_path, capsys):
    """A failed launcher cannot leave an owned sandbox running."""
    sandbox = Mock(start=AsyncMock(), close=AsyncMock(), proof={"non_root": True})
    sandbox.pty_argv.return_value = ("fixed-fixture",)
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=sandbox))
    terminal = Mock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    launcher = AsyncMock(side_effect=RuntimeError("disconnected"))
    monkeypatch.setattr(phase2, "run_launcher", launcher)
    with pytest.raises(RuntimeError, match="disconnected"):
        await phase2.run_job(_settings(), tmp_path)
    assert terminal.call_args.kwargs["env"] == {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "TERM": "xterm-256color",
        "LANG": "C.UTF-8",
    }
    assert terminal.call_args.kwargs["cwd"] == Path("/opt/trace-studio")
    sandbox.close.assert_awaited_once()
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"fixture": "isolation_admitted", "checks": {"non_root": True}},
        {"fixture": "sandbox_cleanup_completed"},
    ]


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"x-forwarded-proto", b"http")],
        [(b"x-forwarded-proto", b"https"), (b"x-forwarded-proto", b"http")],
    ],
)
async def test_cloud_frontend_missing_or_ambiguous_tls_is_not_promoted(headers):
    """Forwarded transport headers must be an exact HTTPS assertion."""
    app = AsyncMock()
    await phase2.CloudRunTls(app)(
        {"type": "websocket", "scheme": "ws", "headers": headers}, Mock(), Mock()
    )
    assert app.await_args is not None
    assert app.await_args.args[0]["scheme"] == "ws"


async def test_cloud_frontend_promotes_only_scheme():
    """TLS termination may change the scheme, never the requested authority."""
    app = AsyncMock()
    scope = {
        "type": "websocket",
        "scheme": "ws",
        "headers": [(b"x-forwarded-proto", b"https"), (b"host", b"unapproved.invalid")],
    }
    await phase2.CloudRunTls(app)(scope, Mock(), Mock())
    assert app.await_args is not None
    forwarded = app.await_args.args[0]
    assert forwarded["scheme"] == "wss"
    assert forwarded["headers"] == scope["headers"]
    assert scope["scheme"] == "ws"


@pytest.mark.parametrize(
    "stage",
    [
        "credential_check",
        "setgroups",
        "setgid",
        "setuid",
        "identity_assert",
        "env",
        "fds",
        "home",
        "probe",
        "exec",
    ],
)
async def test_refusal_stage_errno_logs_never_construct_terminal(
    monkeypatch, tmp_path, capsys, stage
):
    """Fixed child stage and errno remain diagnostic and never admit the fixture."""
    refusal = cloud_sandbox.SandboxIsolationRefused(
        "command_failed", stage=stage, errno_name="EPERM"
    )
    fixture = Mock(start=AsyncMock(side_effect=refusal), close=AsyncMock())
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=fixture))
    terminal = Mock()
    launcher = AsyncMock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    monkeypatch.setattr(phase2, "run_launcher", launcher)
    with pytest.raises(cloud_sandbox.SandboxIsolationRefused):
        await phase2.run_job(_settings(), tmp_path)
    output = capsys.readouterr()
    assert output.err == ""
    assert [json.loads(line) for line in output.out.splitlines()] == [
        {
            "fixture": "isolation_refused",
            "reason": "command_failed",
            "checks": {},
            "stage": stage,
            "errno": "EPERM",
        },
        {"fixture": "sandbox_cleanup_completed"},
    ]
    terminal.assert_not_called()
    launcher.assert_not_awaited()


def test_hosted_relay_uses_event_driven_server(monkeypatch):
    """The hosted relay must not start uvicorn's recurring shutdown tick."""
    monkeypatch.setattr(phase2.sys, "argv", ["phase2", "relay"])
    monkeypatch.setenv("K_SERVICE", "synthetic")
    monkeypatch.setenv("PORT", "8080")
    monkeypatch.setattr(
        phase2.Settings, "from_environment", Mock(return_value=_settings())
    )
    instances = []

    def capture(server):
        """Record the selected server without binding a listener."""
        instances.append(server)
        server.started = True

    monkeypatch.setattr(phase2.uvicorn.Server, "run", capture)
    phase2.main()
    assert len(instances) == 1
    server = instances[0]
    assert type(server).main_loop is not phase2.uvicorn.Server.main_loop
    assert (
        type(server)._wait_tasks_to_complete
        is not phase2.uvicorn.Server._wait_tasks_to_complete
    )
    assert server.config.host == "0.0.0.0" and server.config.port == 8080
    assert server.config.proxy_headers is False and server.config.access_log is False


async def test_event_server_signal_wakes_loop_and_joins_active_request(monkeypatch):
    """Exercise the shared listener's actual event and task shutdown methods."""
    import asyncio
    import signal

    servers = []

    def capture(server):
        """Capture the real listener without binding a port."""
        servers.append(server)
        server.started = True

    monkeypatch.setattr(phase2.uvicorn.Server, "run", capture)
    cloud_sandbox.run_event_server(phase2.uvicorn.Config(lambda: None))
    server = servers[0]
    entered, joined = asyncio.Event(), asyncio.Event()

    async def request():
        """Wait for cancellation and record completion of the active request."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            joined.set()

    active = asyncio.create_task(request())
    await entered.wait()
    server.server_state.tasks.add(active)
    listener = Mock(wait_closed=AsyncMock())
    server.servers = [listener]
    main_loop = asyncio.create_task(server.main_loop())
    await asyncio.sleep(0)
    assert not main_loop.done()
    server.handle_exit(signal.SIGTERM, None)
    async with asyncio.timeout(0.2):
        await main_loop
        await server._wait_tasks_to_complete()
    assert active.cancelled() and joined.is_set()
    listener.wait_closed.assert_awaited_once()


async def test_ambiguous_sandbox_create_reports_unverified_cleanup(
    monkeypatch, tmp_path, capsys
):
    """The job must not claim deletion when the create response proved no owner."""
    runner = AsyncMock(return_value=cloud_sandbox.CommandResult(1, b""))
    fixture = cloud_sandbox.NamedCloudSandbox(
        "sta279-test",
        relay_origin="https://sta279-test.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=fixture))
    terminal = Mock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    with pytest.raises(cloud_sandbox.SandboxUnavailable):
        await phase2.run_job(_settings(), tmp_path)
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"fixture": "sandbox_cleanup_failed"}
    ]
    terminal.assert_not_called()
    assert runner.await_count == 1


async def test_identity_refusal_logs_only_numeric_evidence(
    monkeypatch, tmp_path, capsys
):
    """The job preserves the bounded numeric refusal and never creates a terminal."""
    identity = {"uid": [0, 0, 0], "gid": [1, 1, 1], "groups": [0], "sandbox_id": 65534}
    refusal = cloud_sandbox.SandboxIsolationRefused(
        "command_failed", stage="identity_assert", identity=identity
    )
    fixture = Mock(start=AsyncMock(side_effect=refusal), close=AsyncMock())
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=fixture))
    terminal = Mock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    with pytest.raises(cloud_sandbox.SandboxIsolationRefused):
        await phase2.run_job(_settings(), tmp_path)
    record = json.loads(capsys.readouterr().out.splitlines()[0])
    assert record == {
        "fixture": "isolation_refused",
        "reason": "command_failed",
        "stage": "identity_assert",
        "errno": None,
        "checks": {},
        "identity": identity,
    }
    terminal.assert_not_called()
    fixture.close.assert_awaited_once()


async def test_cancel_during_sandbox_deletion_joins_cleanup(
    monkeypatch, tmp_path, capsys
):
    """Cancellation must not cancel a deletion already waiting for its result."""
    import asyncio

    entered = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()

    async def close():
        """Model deletion that finishes only on the completion event."""
        entered.set()
        await release.wait()
        completed.set()

    refusal = cloud_sandbox.SandboxIsolationRefused("command_failed")
    fixture = Mock(
        start=AsyncMock(side_effect=refusal), close=AsyncMock(side_effect=close)
    )
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=fixture))
    task = asyncio.create_task(phase2.run_job(_settings(), tmp_path))
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed.is_set()
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "fixture": "sandbox_cleanup_completed"
    }
