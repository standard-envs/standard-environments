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
    """Model the fixed image identity without changing the test process identity."""
    from types import SimpleNamespace

    state: dict[str, Any] = {
        "uid": (65534,) * 3,
        "gid": (65534,) * 3,
        "groups": [],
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

    def stat(path, **kwargs):
        """Model the absent-root image layout and owned scratch HOME."""
        path = str(path)
        state["events"].append(path)
        if path == sandbox.HOME:
            return SimpleNamespace(st_uid=65534, st_mode=0o40700)
        raise FileNotFoundError(errno.ENOENT, "absent", path)

    state["privilege_changes"] = {}
    for name in (
        "setgroups",
        "setgid",
        "setegid",
        "setregid",
        "setresgid",
        "setuid",
        "seteuid",
        "setreuid",
        "setresuid",
    ):
        change = Mock(side_effect=AssertionError("Runtime privilege change forbidden."))
        state["privilege_changes"][name] = change
        monkeypatch.setattr(sandbox.os, name, change, raising=False)
    monkeypatch.setattr(sandbox.os, "listdir", Mock(return_value=["0", "1", "2", "8"]))
    monkeypatch.setattr(
        sandbox.os, "close", lambda fd: state["events"].append(("close", fd))
    )
    monkeypatch.setattr(sandbox.Path, "stat", stat)
    monkeypatch.setattr(sandbox.Path, "lstat", stat)
    monkeypatch.setattr(sandbox.Path, "is_symlink", Mock(return_value=False))
    state["mkdir"] = Mock()
    monkeypatch.setattr(sandbox.Path, "mkdir", state["mkdir"])
    return state


@pytest.mark.parametrize("groups", [[], [65534]])
def test_fixed_nonroot_boundary_checks_all_paths_and_full_probe_passes(
    monkeypatch, identity_boundary, capsys, groups
):
    """The image identity passes every actual absence predicate without changing IDs."""
    from io import StringIO

    identity_boundary["groups"] = groups

    class NonrootInput(StringIO):
        """Require the fixed image identity before parsing user input."""

        def read(self, *args):
            """Reject a privileged read."""
            assert identity_boundary["uid"] == (65534,) * 3
            assert identity_boundary["gid"] == (65534,) * 3
            assert identity_boundary["groups"] == groups
            return super().read(*args)

    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, "probe"])
    monkeypatch.setattr(sandbox.sys, "stdin", NonrootInput('{"relay_ip":"192.0.2.1"}'))
    denied = Mock(return_value=True)
    monkeypatch.setattr(sandbox, "_connection_denied", denied)
    sandbox._main()
    assert json.loads(capsys.readouterr().out) == dict.fromkeys(
        sandbox.PROOF_KEYS, True
    )
    events = identity_boundary["events"]
    for path in (
        "/app/.env",
        "/.env",
        "/root/.config/gcloud/application_default_credentials.json",
        "/var/run/secrets",
        f"{sandbox.HOME}/.config/gcloud/application_default_credentials.json",
    ):
        assert path in events
    for change in identity_boundary["privilege_changes"].values():
        change.assert_not_called()
    assert ("close", 8) in events
    assert not any(("close", fd) in events for fd in (0, 1, 2))
    assert dict(sandbox.os.environ) == sandbox.CHILD_ENV
    assert denied.call_args_list[1].args == ("192.0.2.1", 443)


@pytest.mark.parametrize(
    ("field", "identities"),
    [
        ("uid", (0, 0, 0)),
        ("gid", (0, 0, 0)),
        ("uid", (0, 65534, 65534)),
        ("uid", (65534, 0, 65534)),
        ("uid", (65534, 65534, 0)),
        ("gid", (0, 65534, 65534)),
        ("gid", (65534, 0, 65534)),
        ("gid", (65534, 65534, 0)),
        ("uid", (1234, 1234, 1234)),
        ("gid", (1234, 1234, 1234)),
        ("groups", [0]),
        ("groups", [65534, 4]),
    ],
)
def test_unexpected_image_identity_refuses_without_runtime_privilege_change(
    monkeypatch, identity_boundary, field, identities
):
    """Root or unexpected image IDs/groups refuse before credentials or user actions."""
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    identity_boundary[field] = identities
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        sandbox._enter_sandbox()
    assert refusal.value.stage == "identity_assert"
    assert identity_boundary["events"] == []
    identity_boundary["mkdir"].assert_not_called()
    for change in identity_boundary["privilege_changes"].values():
        change.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    ["present", "inaccessible", "environment", "env_value", "locale", "fd_close"],
)
def test_boundary_refuses_credential_or_descriptor_failures(
    monkeypatch, identity_boundary, failure
):
    """Credential and descriptor failures refuse without reading values."""
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    original = sandbox.Path.lstat

    def stat(path, **kwargs):
        """Simulate a present or inaccessible protected credential."""
        if str(path) == "/root/.config/gcloud/application_default_credentials.json":
            if failure == "present":
                return Mock()
            raise PermissionError("secret")
        return original(path, **kwargs)

    if failure in {"present", "inaccessible"}:
        monkeypatch.setattr(sandbox.Path, "lstat", stat)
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


@pytest.mark.parametrize("number", [None, errno.EACCES, errno.ENOTDIR])
def test_credential_absence_requires_actual_enoent(monkeypatch, number):
    """Only a genuine missing-path errno proves credential absence."""
    monkeypatch.setattr(
        sandbox.Path, "lstat", Mock(side_effect=FileNotFoundError(number, "secret"))
    )
    with pytest.raises(FileNotFoundError):
        sandbox._credential_absent(
            "/root/.config/gcloud/application_default_credentials.json"
        )


@pytest.mark.parametrize("reader", ["getuid", "geteuid", "getgid", "getegid"])
def test_real_effective_readers_must_match_saved_image_identity(
    monkeypatch, identity_boundary, reader
):
    """Matching saved IDs cannot hide a root real or effective identity."""
    monkeypatch.setattr(sandbox.os, "environ", dict(sandbox.CHILD_ENV))
    monkeypatch.setattr(sandbox.os, reader, lambda: 0)
    with pytest.raises(sandbox.SandboxIsolationRefused) as refusal:
        sandbox._enter_sandbox()
    assert refusal.value.stage == "identity_assert"
    assert identity_boundary["events"] == []
    for change in identity_boundary["privilege_changes"].values():
        change.assert_not_called()


def test_dangling_protected_credential_link_is_not_absent(monkeypatch):
    """A dangling link remains a filesystem entry and must refuse admission."""
    monkeypatch.setattr(
        sandbox.Path,
        "stat",
        Mock(side_effect=FileNotFoundError(errno.ENOENT, "missing")),
    )
    monkeypatch.setattr(sandbox.Path, "lstat", Mock(return_value=Mock()))
    assert not sandbox._credential_absent(
        "/root/.config/gcloud/application_default_credentials.json"
    )


def test_identity_refusal_reports_observed_numbers_without_admission(
    monkeypatch, identity_boundary, capsys
):
    """A mismapped runtime reports numeric IDs but refuses before actions."""
    monkeypatch.setattr(sandbox.sys, "argv", [sandbox.MODULE, "probe"])
    identity_boundary.update(uid=(0, 1, 2), gid=(3, 4, 5), groups=[0, 4])
    with pytest.raises(SystemExit) as stopped:
        sandbox._main()
    assert stopped.value.code == 1
    assert json.loads(capsys.readouterr().out) == {
        "refusal": "isolation_refused",
        "stage": "identity_assert",
        "errno": None,
        "identity": {
            "uid": [0, 1, 2],
            "gid": [3, 4, 5],
            "groups": [0, 4],
            "sandbox_id": 65534,
        },
    }
    assert identity_boundary["events"] == []
    identity_boundary["mkdir"].assert_not_called()


@pytest.mark.parametrize(
    "change", [None, "bool", "text", "extra", "short", "expected", "stage"]
)
def test_numeric_identity_receipt_is_exact_and_diagnostic_only(change):
    """Malformed or foreign-stage identity data never survives the parser."""
    identity = {"uid": [0, 0, 0], "gid": [1, 1, 1], "groups": [0], "sandbox_id": 65534}
    receipt = {
        "refusal": "isolation_refused",
        "stage": "identity_assert",
        "errno": None,
        "identity": identity,
    }
    if change == "bool":
        identity["uid"] = [True, 0, 0]
    elif change == "text":
        identity["groups"] = ["secret"]
    elif change == "extra":
        identity["extra"] = 3
    elif change == "short":
        identity["gid"] = [1, 1]
    elif change == "expected":
        identity["sandbox_id"] = 1
    elif change == "stage":
        receipt["stage"] = "home"
    refusal = sandbox._child_refusal(json.dumps(receipt).encode())
    assert refusal.reason == "command_failed" and refusal.checks == {}
    if change is None:
        assert refusal.stage == "identity_assert" and refusal.identity == identity
    else:
        assert refusal.stage == "exec" and refusal.identity is None
