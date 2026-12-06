"""Exercise named sandbox admission and its fixed synthetic dashboard bridge."""

import asyncio
import base64
import errno
import json
from typing import Any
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
    assert refusal.value.stage == "probe"
    assert refusal.value.checks == proof
    assert fixture.proof == {}
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3
    assert runner.await_args is not None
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
    assert refusal.value.stage == ("exec" if returncode else "probe")
    assert refusal.value.checks == {}
    assert str(refusal.value) == "Sandbox isolation proof failed."
    assert "provider-secret" not in repr(refusal.value)
    assert fixture.proof == {}
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3
    assert runner.await_args is not None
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
    assert runner.await_args is not None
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
    with pytest.raises(sandbox.SandboxUnavailable, match="ownership unconfirmed"):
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


def test_terminal_starts_only_echo_and_disables_tmux_command_keys(
    monkeypatch, identity_boundary
):
    """User input cannot invoke a shell through tmux's default command bindings."""

    class ExecDone(Exception):
        """Stop the mocked child at its exec boundary."""

    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    identity_boundary.update(uid=(65534,) * 3, gid=(65534,) * 3, groups=[])
    execute = Mock(side_effect=ExecDone)
    monkeypatch.setattr(sandbox.pty, "fork", lambda: (0, 17))
    monkeypatch.setattr(sandbox.os, "chdir", Mock())
    monkeypatch.setattr(sandbox.os, "execve", execute)
    with pytest.raises(ExecDone):
        sandbox._terminal()
    binary, argv, env = execute.call_args.args
    assert binary == "/usr/bin/tmux"
    assert argv[9:20] == (
        "/usr/bin/env",
        "-i",
        *(f"{key}={value}" for key, value in sandbox.CHILD_ENV.items()),
        sandbox.PYTHON,
        "-m",
        sandbox.MODULE,
        "echo",
    )
    assert "/bin/sh" not in argv
    assert argv[23:25] == ("prefix", "None")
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


@pytest.fixture
def identity_boundary(monkeypatch):
    """Model Linux identity syscalls without changing the test process identity."""
    from types import SimpleNamespace

    state: dict[str, Any] = {
        "uid": (0, 0, 0),
        "gid": (0, 0, 0),
        "groups": [0],
        "events": [],
    }
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    monkeypatch.setattr(sandbox.os, "getuid", lambda: state["uid"][0])
    monkeypatch.setattr(sandbox.os, "geteuid", lambda: state["uid"][1])
    monkeypatch.setattr(sandbox.os, "getgid", lambda: state["gid"][0])
    monkeypatch.setattr(sandbox.os, "getegid", lambda: state["gid"][1])
    monkeypatch.setattr(sandbox.os, "getresuid", lambda: state["uid"], raising=False)
    monkeypatch.setattr(sandbox.os, "getresgid", lambda: state["gid"], raising=False)
    monkeypatch.setattr(sandbox.os, "getgroups", lambda: state["groups"])

    def setgroups(groups):
        """Record supplementary group removal."""
        state["events"].append("groups")
        state["groups"] = groups

    def setresgid(*ids):
        """Record the complete GID transition."""
        state["events"].append("gid")
        state["gid"] = ids

    def setresuid(*ids):
        """Record the complete UID transition."""
        state["events"].append("uid")
        state["uid"] = ids

    def stat(path, **kwargs):
        """Deny root credential traversal after drop and permit owned scratch HOME."""
        path = str(path)
        state["events"].append(path)
        if path == sandbox.HOME:
            return SimpleNamespace(st_uid=65534, st_mode=0o40700)
        if path.startswith("/root/") and state["uid"][0] != 0:
            raise PermissionError("root-only credential path")
        raise FileNotFoundError(path)

    monkeypatch.setattr(sandbox.os, "setgroups", setgroups)
    monkeypatch.setattr(sandbox.os, "setresgid", setresgid, raising=False)
    monkeypatch.setattr(sandbox.os, "setresuid", setresuid, raising=False)
    monkeypatch.setattr(sandbox.os, "listdir", Mock(return_value=["0", "1", "2", "8"]))
    monkeypatch.setattr(
        sandbox.os, "close", lambda fd: state["events"].append(("close", fd))
    )
    monkeypatch.setattr(sandbox.Path, "stat", stat)
    monkeypatch.setattr(sandbox.Path, "is_symlink", Mock(return_value=False))
    state["mkdir"] = Mock()
    monkeypatch.setattr(sandbox.Path, "mkdir", state["mkdir"])
    return state


def test_fixed_boundary_checks_root_paths_before_dropping_and_full_probe_passes(
    monkeypatch, identity_boundary, capsys
):
    """The actual probe dispatch does no input, HOME creation or network as root."""
    from io import StringIO

    class DroppedInput(StringIO):
        """Require complete privilege removal before parsing user input."""

        def read(self, *args):
            """Reject a privileged read."""
            assert identity_boundary["uid"] == (65534,) * 3
            assert identity_boundary["gid"] == (65534,) * 3
            assert identity_boundary["groups"] == []
            return super().read(*args)

    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, "probe"])
    monkeypatch.setattr(sandbox.sys, "stdin", DroppedInput('{"relay_ip":"192.0.2.1"}'))
    denied = Mock(return_value=True)
    monkeypatch.setattr(sandbox, "_connection_denied", denied)
    sandbox._main()
    assert json.loads(capsys.readouterr().out) == dict.fromkeys(
        sandbox.PROOF_KEYS, True
    )
    events = identity_boundary["events"]
    assert events.index(
        "/root/.config/gcloud/application_default_credentials.json"
    ) < events.index("uid")
    assert events.index(
        f"{sandbox.HOME}/.config/gcloud/application_default_credentials.json"
    ) > events.index("uid")
    assert ("close", 8) in events
    assert not any(("close", fd) in events for fd in (0, 1, 2))
    assert dict(sandbox.os.environ) == sandbox.CHILD_ENV
    assert denied.call_args_list[1].args == ("192.0.2.1", 443)


@pytest.mark.parametrize(
    "failure",
    [
        "setgroups",
        "setresgid",
        "setresuid",
        "ineffective",
        "saved_uid",
        "saved_gid",
        "groups",
    ],
)
def test_failed_or_ineffective_drop_refuses(monkeypatch, identity_boundary, failure):
    """A failed syscall or retained privileged identity never reaches user actions."""
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    if failure.startswith("set"):
        monkeypatch.setattr(
            sandbox.os, failure, Mock(side_effect=PermissionError("secret"))
        )
    elif failure == "ineffective":
        monkeypatch.setattr(sandbox.os, "setresuid", Mock())
    elif failure == "saved_uid":
        monkeypatch.setattr(sandbox.os, "getresuid", lambda: (65534, 65534, 0))
    elif failure == "saved_gid":
        monkeypatch.setattr(sandbox.os, "getresgid", lambda: (65534, 65534, 0))
    else:
        monkeypatch.setattr(sandbox.os, "getgroups", lambda: [0])
    with pytest.raises(sandbox.SandboxUnavailable) as error:
        sandbox._enter_sandbox()
    assert "secret" not in str(error.value)
    identity_boundary["mkdir"].assert_not_called()


@pytest.mark.parametrize(
    "failure",
    ["present", "inaccessible", "environment", "env_value", "locale", "fd_close"],
)
def test_boundary_refuses_credential_or_descriptor_failures(
    monkeypatch, identity_boundary, failure
):
    """Credential and descriptor failures refuse without reading values."""
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    original = sandbox.Path.stat

    def stat(path, **kwargs):
        """Simulate a present or inaccessible protected credential."""
        if str(path) == "/root/.config/gcloud/application_default_credentials.json":
            if failure == "present":
                return Mock()
            raise PermissionError("secret")
        return original(path, **kwargs)

    if failure in {"present", "inaccessible"}:
        monkeypatch.setattr(sandbox.Path, "stat", stat)
    elif failure == "environment":
        sandbox.os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = "secret"
    elif failure == "env_value":
        sandbox.os.environ["PATH"] = "secret"
    elif failure == "locale":
        sandbox.os.environ["LC_CTYPE"] = "secret"
    else:
        monkeypatch.setattr(
            sandbox.os, "close", Mock(side_effect=PermissionError("secret"))
        )
    with pytest.raises(sandbox.SandboxUnavailable) as error:
        sandbox._enter_sandbox()
    assert "secret" not in str(error.value)
    identity_boundary["mkdir"].assert_not_called()


@pytest.mark.parametrize(
    "action",
    ["probe", "terminal", "start-dashboard", "request", "refresh", "echo", "serve"],
)
def test_every_sandbox_entry_refuses_before_any_action(monkeypatch, action):
    """Fixed dispatch guards all sandbox actions before stdin or subprocess use."""
    from io import StringIO

    stdin = Mock(spec=StringIO)
    monkeypatch.setattr(sandbox.sys, "stdin", stdin)
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, action, "8"])
    for handler in (
        "_probe",
        "_terminal",
        "_echo",
        "_serve",
        "_start_dashboard",
        "_dashboard_request",
    ):
        monkeypatch.setattr(sandbox, handler, Mock(return_value={}))
    guard_name = "_assert_non_root" if action in {"echo", "serve"} else "_enter_sandbox"
    guard = Mock(
        side_effect=sandbox.SandboxUnavailable("Sandbox isolation proof failed.")
    )
    monkeypatch.setattr(sandbox, guard_name, guard, raising=False)
    execute = Mock()
    monkeypatch.setattr(sandbox.os, "execve", execute)
    popen = Mock()
    monkeypatch.setattr(sandbox.subprocess, "Popen", popen)
    fork = Mock()
    monkeypatch.setattr(sandbox.pty, "fork", fork)
    expected_error = SystemExit if action == "probe" else sandbox.SandboxUnavailable
    with pytest.raises(expected_error):
        sandbox._main()
    guard.assert_called_once_with()
    stdin.read.assert_not_called()
    execute.assert_not_called()
    popen.assert_not_called()
    fork.assert_not_called()


@pytest.mark.parametrize("change", ["uid", "gid", "groups", "environment"])
def test_child_guard_refuses_identity_or_environment_leaks(
    monkeypatch, identity_boundary, change
):
    """Child exec entries cannot inherit root IDs, groups or extra environment."""
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    identity_boundary.update(uid=(65534,) * 3, gid=(65534,) * 3, groups=[])
    if change in {"uid", "gid"}:
        identity_boundary[change] = (65534, 0, 65534)
    elif change == "groups":
        identity_boundary["groups"] = [0]
    else:
        sandbox.os.environ["BROKER_CAPABILITY"] = "secret"
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox._assert_non_root()


@pytest.mark.parametrize(
    ("stage", "target"),
    [
        ("credential_check", "_credential_absent"),
        ("setgroups", "setgroups"),
        ("setgid", "setresgid"),
        ("setuid", "setresuid"),
        ("identity_assert", "getresuid"),
        ("env", "_environment_is_fixed"),
        ("fds", "listdir"),
        ("home", "home"),
        ("probe", "_probe"),
    ],
)
def test_probe_emits_fixed_stage_and_symbolic_errno_before_nonzero_exit(
    monkeypatch, identity_boundary, capsys, stage, target
):
    """Each failed boundary step emits only a fixed receipt and refuses."""
    import errno

    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, "probe"])
    failure = PermissionError(errno.EPERM, "provider-secret /private/path KEY=value")
    if target == "home":
        original = sandbox._credential_absent

        def absence(path):
            """Fail only the post-drop HOME credential stat."""
            if path.startswith(sandbox.HOME):
                raise failure
            return original(path)

        monkeypatch.setattr(sandbox, "_credential_absent", absence)
    else:
        owner = sandbox if target.startswith("_") else sandbox.os
        monkeypatch.setattr(owner, target, Mock(side_effect=failure), raising=False)
    with pytest.raises(SystemExit) as exit_status:
        sandbox._main()
    assert exit_status.value.code == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {
        "refusal": "isolation_refused",
        "stage": stage,
        "errno": "EPERM",
    }
    assert "provider-secret" not in output.out


@pytest.mark.parametrize("number", [None, -123456, True])
def test_probe_does_not_emit_unknown_errno_values(monkeypatch, capsys, number):
    """Only real known syscall errno names may leave the child."""
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, "probe"])
    monkeypatch.setattr(sandbox, "_enter_sandbox", Mock())
    monkeypatch.setattr(sandbox, "_probe", Mock(side_effect=OSError(number, "secret")))
    with pytest.raises(SystemExit) as exit_status:
        sandbox._main()
    assert exit_status.value.code == 1
    assert json.loads(capsys.readouterr().out) == {
        "refusal": "isolation_refused",
        "stage": "probe",
        "errno": None,
    }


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
async def test_nonzero_fixed_child_receipt_is_diagnostic_only(stage):
    """An exact child receipt preserves its stage without admitting any actions."""
    receipt = {"refusal": "isolation_refused", "stage": stage, "errno": "EPERM"}
    runner = AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            sandbox.CommandResult(1, json.dumps(receipt).encode()),
            sandbox.CommandResult(0, b""),
        ]
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-test",
        relay_origin="https://sta279-test.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        await fixture.start()
    assert refusal.value.reason == "command_failed"
    assert refusal.value.stage == stage
    assert refusal.value.errno_name == "EPERM"
    assert refusal.value.checks == {}
    assert fixture.proof == {}
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3


@pytest.mark.parametrize(
    "output",
    [
        b"",
        b"provider-secret",
        b"\xff",
        b"[]",
        b'{"refusal":"isolation_refused","stage":"setgroups"}',
        b'{"refusal":"isolation_refused","stage":"setgroups","errno":1}',
        b'{"refusal":"isolation_refused","stage":"setgroups","errno":"provider-secret"}',
        b'{"refusal":"isolation_refused","stage":[],"errno":null}',
        b'{"refusal":"isolation_refused","stage":"provider-secret","errno":null}',
        b'{"refusal":"isolation_refused","stage":"setgroups","errno":null,"secret":"value"}',
        b'{"refusal":"isolation_refused","stage":"setgroups","stage":"setuid","errno":null}',
        json.dumps(dict.fromkeys(sandbox.PROOF_KEYS, True)).encode(),
    ],
)
async def test_nonzero_missing_or_malformed_child_receipt_stays_generic(output):
    """Provider text and success-like nonzero output cannot become proof or logs."""
    runner = AsyncMock(
        side_effect=[
            sandbox.CommandResult(0, b""),
            sandbox.CommandResult(1, output),
            sandbox.CommandResult(0, b""),
        ]
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-test",
        relay_origin="https://sta279-test.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        await fixture.start()
    assert refusal.value.reason == "command_failed"
    assert refusal.value.stage == "exec"
    assert refusal.value.errno_name is None
    assert refusal.value.checks == {}
    assert "provider-secret" not in repr(refusal.value)
    assert fixture.proof == {}
    with pytest.raises(sandbox.SandboxUnavailable):
        fixture.pty_argv()
    assert runner.await_count == 3


def test_probe_recheck_of_home_credential_retains_home_stage(
    monkeypatch, identity_boundary, capsys
):
    """A denied HOME recheck stays distinct from later connectivity proof failures."""
    import errno
    from io import StringIO

    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, "probe"])
    monkeypatch.setattr(sandbox.sys, "stdin", StringIO('{"relay_ip":"192.0.2.1"}'))
    original = sandbox._credential_absent
    home_checks = 0

    def absence(path):
        """Deny only the full probe's second scratch credential existence check."""
        nonlocal home_checks
        if path.startswith(sandbox.HOME):
            home_checks += 1
            if home_checks == 2:
                raise PermissionError(errno.EACCES, "provider-secret /private/path")
        return original(path)

    monkeypatch.setattr(sandbox, "_credential_absent", absence)
    denied = Mock()
    monkeypatch.setattr(sandbox, "_connection_denied", denied)
    with pytest.raises(SystemExit) as exit_status:
        sandbox._main()
    assert exit_status.value.code == 1
    assert json.loads(capsys.readouterr().out) == {
        "refusal": "isolation_refused",
        "stage": "home",
        "errno": "EACCES",
    }
    denied.assert_not_called()


@pytest.mark.parametrize("failure", [False, True])
async def test_ambiguous_start_cannot_delete_or_report_cleanup_confirmed(failure):
    """Neither a failed response nor a lost response proves session ownership."""
    runner = (
        AsyncMock(side_effect=OSError("lost response"))
        if failure
        else AsyncMock(return_value=sandbox.CommandResult(1, b""))
    )
    fixture = sandbox.NamedCloudSandbox(
        "sta279-synthetic",
        relay_origin="https://sta279-synthetic-abc.a.run.app",
        runner=runner,
        relay_peer=AsyncMock(return_value="192.0.2.1"),
    )
    with pytest.raises((OSError, sandbox.SandboxUnavailable)):
        await fixture.start()
    with pytest.raises(sandbox.SandboxUnavailable, match="ownership unconfirmed"):
        await fixture.close()
    assert runner.await_count == 1


@pytest.mark.parametrize(
    "number,denied",
    [
        (errno.EMFILE, False),
        (errno.ENFILE, False),
        (errno.ENOMEM, False),
        (errno.EINVAL, False),
        (None, False),
        (errno.ECONNREFUSED, False),
        (errno.ETIMEDOUT, False),
        (errno.EACCES, True),
        (errno.EPERM, True),
        (errno.ENETUNREACH, True),
        (errno.EHOSTUNREACH, True),
    ],
)
def test_connection_denial_requires_network_error(monkeypatch, number, denied):
    """Local setup errors cannot masquerade as verified network denial."""
    connect = Mock(side_effect=OSError(number, "synthetic"))
    monkeypatch.setattr(sandbox.socket, "create_connection", connect)
    assert sandbox._connection_denied("192.0.2.1", 443) is denied
    connect.assert_called_once_with(("192.0.2.1", 443), timeout=1)


def test_successful_connection_is_not_denied(monkeypatch):
    """A completed connection never proves isolation."""
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(
        sandbox.socket, "create_connection", Mock(return_value=connection)
    )
    assert sandbox._connection_denied("192.0.2.1", 443) is False
    connection.__exit__.assert_called_once()


def test_sandbox_reuses_launcher_route_registry():
    """The fixed adapter and launcher reference one exact route registry."""
    from scripts.trace_studio_spike import launcher

    assert sandbox.ALLOWED_REQUESTS is launcher.SYNTHETIC_DASHBOARD_ENDPOINTS


async def test_default_command_runner_captures_only_fixed_output(monkeypatch):
    """The runner passes stdin and retains the status and stdout, not stderr."""
    process = Mock(
        returncode=7,
        communicate=AsyncMock(return_value=(b"receipt", None)),
        wait=AsyncMock(),
    )
    spawned = AsyncMock(return_value=process)
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", spawned)
    argv = ("synthetic-cli", "fixed-action")
    assert await sandbox.run_command(argv, stdin=b"input") == sandbox.CommandResult(
        7, b"receipt"
    )
    spawned.assert_awaited_once_with(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    process.communicate.assert_awaited_once_with(b"input")
    process.kill.assert_not_called()
    process.wait.assert_not_awaited()


@pytest.mark.parametrize("failure", ["timeout", "cancel"])
async def test_default_command_runner_kills_and_reaps_failed_child(
    monkeypatch, failure
):
    """A timeout or cancellation joins the actual runner's mocked child."""
    entered = asyncio.Event()
    events = []

    async def communicate(stdin):
        """Block until the runner's deadline or caller cancellation."""
        assert stdin is None
        entered.set()
        await asyncio.Event().wait()

    def kill():
        """Record that the child was killed before waiting."""
        events.append("kill")

    async def wait():
        """Model the reaped child without an OS process."""
        events.append("wait")
        return -9

    process = Mock(
        communicate=AsyncMock(side_effect=communicate),
        kill=Mock(side_effect=kill),
        wait=AsyncMock(side_effect=wait),
    )
    spawned = AsyncMock(return_value=process)
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", spawned)
    if failure == "timeout":
        timeout = asyncio.timeout
        monkeypatch.setattr(sandbox.asyncio, "timeout", lambda _: timeout(0))
    task = asyncio.create_task(sandbox.run_command(("synthetic-cli", "fixed-action")))
    await entered.wait()
    if failure == "cancel":
        task.cancel()
    with pytest.raises(
        TimeoutError if failure == "timeout" else asyncio.CancelledError
    ):
        await task
    assert events == ["kill", "wait"]
    assert spawned.await_args.kwargs["stdin"] == asyncio.subprocess.DEVNULL
