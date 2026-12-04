"""Exercise local trace studio startup and teardown with mocked resources."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.trace_studio_spike import local


class _Relay:
    """Track launcher pairing and revocation without opening a relay server."""

    def __init__(self, events: list[str]) -> None:
        """Initialize the synthetic pairing signals."""
        self.events = events
        self.launcher_connected = asyncio.Event()
        self.revoked = asyncio.Event()
        self.revoke_count = 0

    async def revoke(self) -> None:
        """Release a paired launcher as local studio teardown does."""
        self.revoke_count += 1
        self.events.append("revoked")
        self.revoked.set()


class _Process:
    """Return one configured status from the mocked tmux control process."""

    def __init__(self, status: int, events: list[str]) -> None:
        """Keep the subprocess result and its observable wait event."""
        self.status = status
        self.events = events

    async def wait(self) -> int:
        """Report process completion without starting an operating system process."""
        self.events.append(f"tmux-wait:{self.status}")
        return self.status


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    socket_exists: bool,
    tmux_status: int,
) -> SimpleNamespace:
    """Replace every loopback, server, terminal, and subprocess boundary."""
    events: list[str] = []
    server_entries: list[str] = []
    server_exits: list[str] = []
    socket_exits: list[str] = []
    ports = {
        "TRACE_SPIKE_DASHBOARD_PORT": 30101,
        "TRACE_SPIKE_RELAY_PORT": 30102,
        "TRACE_SPIKE_APP_PORT": 30103,
    }
    relay = _Relay(events)
    pty = object()
    apps = {name: name for name in ("dashboard", "relay", "page")}

    @contextmanager
    def bind(setting: str):
        """Yield a socket-shaped mock and record its owning context exit."""
        listener = Mock()
        listener.getsockname.return_value = ("127.0.0.1", ports[setting])
        try:
            yield listener
        finally:
            socket_exits.append(setting)

    @asynccontextmanager
    async def serve(app: str, _listener: Mock):
        """Yield an inert server and record its owning context exit."""
        server_entries.append(app)
        try:
            yield
        finally:
            server_exits.append(app)
            events.append(f"server-exit:{app}")

    real_is_socket = Path.is_socket
    socket_checks: list[Path] = []

    def is_socket(path: Path) -> bool:
        """Expose socket existence only for the fixture's private tmux path."""
        if path.name == "tmux.sock":
            socket_checks.append(path)
            return socket_exists
        return real_is_socket(path)

    process = _Process(tmux_status, events)
    create_process = AsyncMock(return_value=process)
    monkeypatch.setattr(local.shutil, "which", Mock(return_value="/mock/tmux"))
    monkeypatch.setattr(local, "_loopback_socket", bind)
    monkeypatch.setattr(local, "_serve", serve)
    monkeypatch.setattr(local, "LocalRelay", Mock(return_value=relay))
    monkeypatch.setattr(local, "create_dashboard", Mock(return_value=apps["dashboard"]))
    monkeypatch.setattr(local, "create_relay", Mock(return_value=apps["relay"]))
    monkeypatch.setattr(local, "create_page_app", Mock(return_value=apps["page"]))
    monkeypatch.setattr(local, "PtySession", Mock(return_value=pty))
    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(Path, "is_socket", is_socket)
    return SimpleNamespace(
        create_process=create_process,
        events=events,
        pty=pty,
        relay=relay,
        server_entries=server_entries,
        server_exits=server_exits,
        socket_checks=socket_checks,
        socket_exits=socket_exits,
    )


def _assert_owned_contexts_closed(harness: SimpleNamespace) -> None:
    """Require all three server and loopback socket contexts to exit."""
    assert harness.server_entries == ["dashboard", "relay", "page"]
    assert harness.server_exits == ["page", "relay", "dashboard"]
    assert harness.socket_exits == [
        "TRACE_SPIKE_APP_PORT",
        "TRACE_SPIKE_RELAY_PORT",
        "TRACE_SPIKE_DASHBOARD_PORT",
    ]


async def test_local_studio_revokes_joins_and_exits_owned_contexts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pair once, then revoke and join the launcher before closing owned resources."""
    harness = _install_fakes(monkeypatch, socket_exists=True, tmux_status=0)

    async def run_launcher(_config, pty) -> None:
        """Pair the launcher and wait for teardown to revoke its connection."""
        assert pty is harness.pty
        harness.events.append("launcher-paired")
        harness.relay.launcher_connected.set()
        try:
            await harness.relay.revoked.wait()
        finally:
            harness.events.append("launcher-joined")

    monkeypatch.setattr(local, "run_launcher", run_launcher)
    async with asyncio.timeout(0.2):
        async with local.local_studio(
            tmp_path,
            xterm_js=tmp_path / "xterm.js",
            xterm_css=tmp_path / "xterm.css",
        ) as studio:
            assert studio.browser_url.startswith(f"{studio.app_origin}/#bootstrap=")
            assert not studio.terminal_stopped.is_set()
            assert harness.events == ["launcher-paired"]

    assert harness.relay.revoke_count == 1
    assert studio.terminal_stopped.is_set()
    assert harness.events.index("revoked") < harness.events.index("launcher-joined")
    assert harness.events.index("launcher-joined") < harness.events.index("tmux-wait:0")
    assert harness.events.index("tmux-wait:0") < harness.events.index(
        "server-exit:page"
    )
    harness.create_process.assert_awaited_once()
    assert harness.create_process.await_args.args[3] == "kill-server"
    assert harness.socket_checks[0].name == "tmux.sock"
    # Intel and Apple Silicon lookup use the same explicit path as the child.
    tools_path = local.shutil.which.call_args.kwargs.get("path", "")
    assert {"/opt/homebrew/bin", "/usr/local/bin"} <= set(tools_path.split(":"))
    assert local.PtySession.call_args.kwargs["env"]["PATH"] == tools_path
    _assert_owned_contexts_closed(harness)


async def test_pairing_failure_preserves_error_and_skips_absent_tmux_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Keep an early launcher error and avoid killing a server that never existed."""
    harness = _install_fakes(monkeypatch, socket_exists=False, tmux_status=0)
    pairing_error = RuntimeError("synthetic pairing failure")

    async def fail_before_pairing(_config, _pty) -> None:
        """Model the launcher failing before its PTY creates a tmux server."""
        try:
            raise pairing_error
        finally:
            harness.events.append("launcher-joined")

    monkeypatch.setattr(local, "run_launcher", fail_before_pairing)
    with pytest.raises(RuntimeError) as caught:
        async with local.local_studio(
            tmp_path,
            xterm_js=tmp_path / "xterm.js",
            xterm_css=tmp_path / "xterm.css",
        ):
            pytest.fail("local studio must not yield after launcher failure")

    assert caught.value is pairing_error
    assert harness.relay.revoke_count == 1
    assert len(harness.socket_checks) == 1
    assert harness.events.index("launcher-joined") < harness.events.index(
        "server-exit:page"
    )
    harness.create_process.assert_not_awaited()
    _assert_owned_contexts_closed(harness)


async def test_failed_tmux_kill_propagates_without_signalling_terminal_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Propagate an owned server kill failure without claiming terminal shutdown."""
    harness = _install_fakes(monkeypatch, socket_exists=True, tmux_status=17)

    async def run_launcher(_config, _pty) -> None:
        """Pair the launcher and wait until the fixture revokes it."""
        harness.events.append("launcher-paired")
        harness.relay.launcher_connected.set()
        try:
            await harness.relay.revoked.wait()
        finally:
            harness.events.append("launcher-joined")

    monkeypatch.setattr(local, "run_launcher", run_launcher)
    with pytest.raises(RuntimeError) as caught:
        async with local.local_studio(
            tmp_path,
            xterm_js=tmp_path / "xterm.js",
            xterm_css=tmp_path / "xterm.css",
        ) as studio:
            assert not studio.terminal_stopped.is_set()

    assert str(caught.value) == "Private tmux shutdown exited with status 17."
    assert harness.relay.revoke_count == 1
    assert not studio.terminal_stopped.is_set()
    assert harness.events.index("revoked") < harness.events.index("launcher-joined")
    assert harness.events.index("launcher-joined") < harness.events.index(
        "tmux-wait:17"
    )
    assert harness.events.index("tmux-wait:17") < harness.events.index(
        "server-exit:page"
    )
    harness.create_process.assert_awaited_once()
    assert harness.create_process.await_args.args[3] == "kill-server"
    _assert_owned_contexts_closed(harness)
