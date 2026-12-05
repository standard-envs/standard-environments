"""Exercise named sandbox admission and its fixed synthetic dashboard bridge."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.trace_studio_spike import cloud_sandbox as sandbox


def _runner(*, denied: bool = True, credentials_absent: bool = True):
    """Return fixed provider responses without starting a process or network."""
    proof = {
        "non_root": True,
        "isolated_home": True,
        "credentials_absent": credentials_absent,
        "metadata_denied": True,
        "egress_denied": denied,
    }
    return AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            sandbox.CommandResult(0, json.dumps(proof).encode()),
            sandbox.CommandResult(0, b'"ready"'),
            sandbox.CommandResult(0, b""),
        ]
    )


@pytest.mark.parametrize("failure", sorted(sandbox.PROOF_KEYS) + ["all"])
async def test_failed_security_probe_refuses_terminal_and_deletes_owned_name(failure):
    """Every false check stays visible while the dashboard and PTY remain closed."""
    proof = {key: failure not in {key, "all"} for key in sandbox.PROOF_KEYS}
    runner = AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            sandbox.CommandResult(0, json.dumps(proof).encode()),
            sandbox.CommandResult(0, b""),
        ]
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        await fixture.start()
    assert refusal.value.reason == "checks_failed"
    assert refusal.value.checks == proof
    assert fixture.proof == {}
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3
    assert runner.await_args.args[0] == (
        sandbox.SANDBOX_BINARY,
        "delete",
        "--force",
        fixture.name,
    )


@pytest.mark.parametrize(
    ("returncode", "output", "reason"),
    [
        (1, b"provider-secret /private/path KEY=value", "command_failed"),
        (
            1,
            json.dumps(dict.fromkeys(sandbox.PROOF_KEYS, True)).encode(),
            "command_failed",
        ),
        (0, b"provider-secret /private/path KEY=value", "shape_invalid"),
        (0, b"\xff", "shape_invalid"),
        (0, b"[]", "shape_invalid"),
        (0, b"{}", "shape_invalid"),
        (0, b'{"provider-secret /private/path KEY=value":true}', "shape_invalid"),
        *[
            (
                0,
                json.dumps(
                    {**dict.fromkeys(sandbox.PROOF_KEYS, True), "non_root": value}
                ).encode(),
                "shape_invalid",
            )
            for value in (1, "provider-secret /private/path KEY=value", None)
        ],
    ],
)
async def test_invalid_probe_has_sanitized_refusal_and_never_starts_dashboard(
    returncode, output, reason
):
    """Command and malformed-proof refusals discard untrusted provider output."""
    runner = AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            sandbox.CommandResult(returncode, output),
            sandbox.CommandResult(0, b""),
        ]
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        await fixture.start()
    assert refusal.value.reason == reason
    assert refusal.value.checks == {}
    assert str(refusal.value) == "Sandbox isolation proof failed."
    assert "provider-secret" not in repr(refusal.value)
    assert fixture.proof == {}
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3
    assert runner.await_args.args[0] == (
        sandbox.SANDBOX_BINARY,
        "delete",
        "--force",
        fixture.name,
    )


@pytest.mark.parametrize(
    "cleanup_result",
    [
        sandbox.CommandResult(1, b"provider-secret /private/path KEY=value"),
        RuntimeError("provider-secret /private/path KEY=value"),
    ],
)
async def test_isolation_refusal_survives_cleanup_failure(cleanup_result):
    """A failed owned deletion cannot erase the original safe check evidence."""
    proof = {key: key != "non_root" for key in sandbox.PROOF_KEYS}
    runner = AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            sandbox.CommandResult(0, json.dumps(proof).encode()),
            cleanup_result,
        ]
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        await fixture.start()
    assert refusal.value.reason == "checks_failed"
    assert refusal.value.checks == proof
    assert refusal.value.cleanup_failed is True
    assert "provider-secret" not in str(refusal.value)
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3


@pytest.mark.parametrize("error_type", [OSError, TimeoutError, asyncio.CancelledError])
async def test_probe_command_exception_is_sanitized_without_swallowing_cancellation(
    error_type,
):
    """Expected command errors become safe refusals while cancellation propagates."""
    runner = AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            error_type("provider-secret /private/path KEY=value"),
            sandbox.CommandResult(0, b""),
        ]
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    if error_type is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await fixture.start()
    else:
        with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
            await fixture.start()
        assert refusal.value.reason == "command_failed"
        assert refusal.value.checks == {}
        assert refusal.value.__suppress_context__ is True
        assert "provider-secret" not in str(refusal.value)
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3
    assert runner.await_args.args[0] == (
        sandbox.SANDBOX_BINARY,
        "delete",
        "--force",
        fixture.name,
    )


async def test_admitted_fixture_uses_one_named_egress_off_sandbox():
    """Every fixed exec command shares the created session without host secrets."""
    runner = _runner()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    await fixture.start()
    argv = fixture.pty_argv()
    assert argv == (sandbox.PYTHON, "-m", sandbox.MODULE, "terminal-host", fixture.name)
    for entry in runner.await_args_list:
        assert "--allow-egress" not in entry.args[0]
        assert all(
            not part.startswith(("--mount", "--rootfs", "--template", "--import"))
            for part in entry.args[0]
        )
    await fixture.close()
    await fixture.close()
    assert runner.await_count == 4


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "https://outside.invalid/"),
        ("GET", "//outside.invalid/"),
        ("GET", "/api/state?x=1"),
        ("GET", "/%61pi/state"),
        ("POST", "/api/state"),
        ("GET", "/api/spike-write"),
        ("POST", "/api/review/synthetic"),
    ],
)
async def test_off_list_dashboard_request_never_reaches_provider(method, path):
    """Exact method and path pairs prevent the bridge becoming a generic proxy."""
    runner = _runner()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    await fixture.start()
    response = await fixture.request(
        {
            "id": "synthetic",
            "method": method,
            "path": path,
            "headers": {"origin": fixture.relay_origin},
        }
    )
    assert response["status"] == 400
    assert runner.await_count == 3


async def test_bridge_preserves_review_token_and_removes_ambient_credentials():
    """Only dashboard authority crosses the channel as stdin, never shell flags."""
    runner = _runner()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    await fixture.start()
    runner.side_effect = [
        sandbox.CommandResult(0, b'{"status":200,"headers":{},"body":"e30="}')
    ]
    response = await fixture.request(
        {
            "id": "synthetic",
            "method": "POST",
            "path": "/api/spike-write",
            "headers": {
                "Origin": fixture.relay_origin,
                "X-Review-Token": "synthetic-review-token",
                "Authorization": "synthetic-browser-only",
                "Cookie": "synthetic-cookie",
            },
            "body": base64.b64encode(b'{"value":"echo"}').decode(),
        }
    )
    assert response["status"] == 200
    payload = json.loads(runner.await_args.kwargs["stdin"])
    assert payload["headers"] == {
        "origin": sandbox.DASHBOARD_ORIGIN,
        "x-review-token": "synthetic-review-token",
    }
    assert "synthetic-review-token" not in " ".join(runner.await_args.args[0])


async def test_write_provider_failure_is_not_retried():
    """A failed command channel leaves synthetic write outcome explicitly unknown."""
    runner = _runner()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    await fixture.start()
    runner.side_effect = [sandbox.CommandResult(1, b"")]
    result = await fixture.request(
        {
            "id": "synthetic",
            "method": "POST",
            "path": "/api/spike-write",
            "headers": {"origin": fixture.relay_origin},
            "body": "e30=",
        }
    )
    assert result["status"] == 502
    assert result["error"] == "write_outcome_unknown"
    assert runner.await_count == 4


async def test_unowned_collision_is_never_deleted():
    """A provider creation refusal cannot authorize deletion of another sandbox."""
    runner = AsyncMock(return_value=sandbox.CommandResult(1, b""))
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises(sandbox.SandboxUnavailable):
        await fixture.start()
    await fixture.close()
    assert runner.await_count == 1


@pytest.mark.parametrize(
    "extra_env",
    [
        {"GE_GATEWAY_KEY": "benign-synthetic-marker"},
        {"BROKER_CAPABILITY": "benign-synthetic-marker"},
    ],
)
def test_probe_reports_credential_presence_without_reading_or_returning_values(
    monkeypatch, tmp_path, extra_env
):
    """A forbidden environment key fails the real probe with boolean evidence only."""
    from io import StringIO

    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(sandbox, "HOME", str(home))
    monkeypatch.setattr(sandbox.os, "getuid", lambda: home.stat().st_uid)
    monkeypatch.setattr(sandbox.os, "geteuid", lambda: home.stat().st_uid)
    monkeypatch.setattr(
        sandbox.os, "environ", {**sandbox.CHILD_ENV, "HOME": str(home), **extra_env}
    )
    monkeypatch.setattr(sandbox.sys, "stdin", StringIO('{"relay_ip":"192.0.2.1"}'))
    denied = Mock(return_value=True)
    monkeypatch.setattr(sandbox, "_connection_denied", denied)
    proof = sandbox._probe()
    assert proof["credentials_absent"] is False
    assert set(proof) == {
        "non_root",
        "isolated_home",
        "credentials_absent",
        "metadata_denied",
        "egress_denied",
    }
    assert all(type(value) is bool for value in proof.values())
    assert "benign-synthetic-marker" not in json.dumps(proof)
    assert denied.call_args_list[1].args == ("192.0.2.1", 443)


def test_terminal_starts_only_echo_and_disables_tmux_command_keys(monkeypatch):
    """User input cannot invoke a shell through tmux's default command bindings."""

    class ExecDone(Exception):
        """Stop the mocked child at its exec boundary."""

    execute = Mock(side_effect=ExecDone)
    monkeypatch.setattr(sandbox.pty, "fork", lambda: (0, 17))
    monkeypatch.setattr(sandbox.os, "chdir", Mock())
    monkeypatch.setattr(sandbox.os, "execve", execute)
    with pytest.raises(ExecDone):
        sandbox._terminal()
    binary, argv, env = execute.call_args.args
    assert binary == "/usr/bin/tmux"
    assert argv[9:13] == (sandbox.PYTHON, "-m", sandbox.MODULE, "echo")
    assert "/bin/sh" not in argv
    assert argv[16:18] == ("prefix", "None")
    assert "unbind-key" in argv
    assert "allow-passthrough" in argv
    assert set(env) == {"PATH", "HOME", "PYTHONPATH", "TERM", "LANG"}


async def test_pinned_dashboard_startup_graph_uses_exact_read_route():
    """Pinned TTS refresh needs its synthetic graph after reading session and state."""
    runner = _runner()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    await fixture.start()
    runner.side_effect = [
        sandbox.CommandResult(
            0, b'{"status":200,"headers":{},"body":"eyJub2RlcyI6W10sImVkZ2VzIjpbXX0="}'
        )
    ]
    response = await fixture.request(
        {"id": "synthetic", "method": "GET", "path": "/api/graph", "headers": {}}
    )
    assert response["status"] == 200
    assert json.loads(base64.b64decode(response["body"])) == {"nodes": [], "edges": []}
    assert runner.await_count == 4
    assert json.loads(runner.await_args.kwargs["stdin"])["path"] == "/api/graph"


async def test_cleanup_failure_cannot_report_an_owned_sandbox_deleted():
    """A generic provider error is not evidence that the owned resource is absent."""
    runner = _runner()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    await fixture.start()
    runner.side_effect = [sandbox.CommandResult(1, b"")]
    with pytest.raises(sandbox.SandboxUnavailable, match="cleanup failed"):
        await fixture.close()


async def test_inactive_dashboard_returns_failure_without_orphaning_a_response():
    """A request racing cleanup gets a concrete refusal before any provider call."""
    runner = AsyncMock()
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    result = await fixture.request(
        {"id": "synthetic", "method": "GET", "path": "/api/state", "headers": {}}
    )
    assert result["status"] == 503
    assert result["id"] == "synthetic"
    runner.assert_not_awaited()
