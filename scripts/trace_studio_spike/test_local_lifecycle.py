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
    app_port: int = 30103,
    relay_port: int = 30102,
) -> SimpleNamespace:
    """Replace every loopback, server, terminal, and subprocess boundary."""
    events: list[str] = []
    server_entries: list[str] = []
    server_exits: list[str] = []
    socket_exits: list[str] = []
    ports = {
        "TRACE_SPIKE_DASHBOARD_PORT": 30101,
        "TRACE_SPIKE_RELAY_PORT": relay_port,
        "TRACE_SPIKE_APP_PORT": app_port,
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
    trusted_path = Mock(side_effect=lambda path, _root: Path("/trusted") / path.name)
    monkeypatch.setattr(local, "_trusted_path", trusted_path)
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
        trusted_path=trusted_path,
    )


@pytest.mark.parametrize(
    ("app_port", "relay_port"), [(30103, 30102), (80, 30102), (30103, 80)]
)
async def test_local_studio_wires_one_site_to_browser_and_numeric_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_port: int, relay_port: int
) -> None:
    """Pass canonical browser origins and the bound numeric port to each owner."""
    harness = _install_fakes(
        monkeypatch,
        socket_exists=False,
        tmux_status=0,
        app_port=app_port,
        relay_port=relay_port,
    )
    site = "0123456789abcdef0123456789abcdef.localhost"
    site_token = Mock(return_value=site.removesuffix(".localhost"))
    monkeypatch.setattr(local.secrets, "token_hex", site_token)
    configs: list[local.LauncherConfig] = []

    async def run_launcher(config: local.LauncherConfig, pty: object) -> None:
        """Capture trusted launcher configuration and release on revocation."""
        assert pty is harness.pty
        configs.append(config)
        harness.relay.launcher_connected.set()
        await harness.relay.revoked.wait()

    monkeypatch.setattr(local, "run_launcher", run_launcher)
    app_origin = f"http://app.{site}" + (f":{app_port}" if app_port != 80 else "")
    relay_origin = f"http://relay.{site}" + (
        f":{relay_port}" if relay_port != 80 else ""
    )
    async with asyncio.timeout(0.2):
        async with local.local_studio(
            tmp_path, xterm_js=tmp_path / "xterm.js", xterm_css=tmp_path / "xterm.css"
        ) as studio:
            site_token.assert_called_once_with(16)
            assert studio.app_origin == app_origin
            assert studio.relay_origin == relay_origin
            assert studio.browser_url.startswith(f"{app_origin}/#bootstrap=")
            relay_args = local.LocalRelay.call_args.kwargs
            assert relay_args["app_origin"] == app_origin
            assert relay_args["relay_origin"] == relay_origin
            assert configs[0].relay_origin == relay_origin
            assert configs[0].relay_url == (
                f"ws://127.0.0.1:{relay_port}/launcher/local-session/1"
            )
            assert configs[0].dashboard_origin == "http://127.0.0.1:30101"
            assert configs[0].token == relay_args["launcher_token"]
            assert local.create_relay.call_args.args == (harness.relay,)
            assert local.create_page_app.call_args.args == (harness.relay,)
            assert local.create_page_app.call_args.kwargs["xterm_js"] == Path(
                "/trusted/xterm.js"
            )
            assert local.create_page_app.call_args.kwargs["xterm_css"] == Path(
                "/trusted/xterm.css"
            )
            assert harness.trusted_path.call_count == 2

    _assert_owned_contexts_closed(harness)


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


@pytest.mark.parametrize("launcher_fails", [False, True], ids=["shutdown", "both"])
async def test_failed_tmux_kill_signals_terminal_stopped_and_preserves_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher_fails: bool
) -> None:
    """Signal completion and retain the launcher failure when shutdown also fails."""
    harness = _install_fakes(monkeypatch, socket_exists=True, tmux_status=17)
    launcher_error = ValueError("synthetic launcher failure")
    shutdown_message = "Private tmux shutdown exited with status 17."

    async def run_launcher(_config, _pty) -> None:
        """Pair the launcher and wait until the fixture revokes it."""
        harness.events.append("launcher-paired")
        harness.relay.launcher_connected.set()
        try:
            await harness.relay.revoked.wait()
            if launcher_fails:
                raise launcher_error
        finally:
            harness.events.append("launcher-joined")

    monkeypatch.setattr(local, "run_launcher", run_launcher)
    with pytest.raises((RuntimeError, ValueError)) as caught:
        async with local.local_studio(
            tmp_path,
            xterm_js=tmp_path / "xterm.js",
            xterm_css=tmp_path / "xterm.css",
        ) as studio:
            assert not studio.terminal_stopped.is_set()

    if launcher_fails:
        assert caught.value is launcher_error
        assert caught.value.__notes__ == [shutdown_message]
    else:
        assert type(caught.value) is RuntimeError
        assert str(caught.value) == shutdown_message
    assert harness.relay.revoke_count == 1
    assert studio.terminal_stopped.is_set()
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


async def test_external_revoke_joins_inflight_terminal_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Owner exit must join cleanup after revocation clears the pairing event."""
    harness = _install_fakes(monkeypatch, socket_exists=True, tmux_status=0)
    cleaning = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    original_revoke = harness.relay.revoke

    async def revoke() -> None:
        """Match the real relay's clearing of the live pairing event."""
        harness.relay.launcher_connected.clear()
        await original_revoke()

    async def run_launcher(_config, _pty) -> None:
        """Pause terminal cleanup until the owner has started its exit."""
        harness.relay.launcher_connected.set()
        try:
            await harness.relay.revoked.wait()
        finally:
            cleaning.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            harness.events.append("pty-cleaned")

    monkeypatch.setattr(harness.relay, "revoke", revoke)
    monkeypatch.setattr(local, "run_launcher", run_launcher)
    context = local.local_studio(
        tmp_path, xterm_js=tmp_path / "xterm.js", xterm_css=tmp_path / "xterm.css"
    )
    async with asyncio.timeout(0.2):
        studio = await context.__aenter__()
        await studio.relay.revoke()
        await cleaning.wait()
        exit_task = asyncio.create_task(context.__aexit__(None, None, None))
        try:
            await asyncio.sleep(0)
            assert not exit_task.done()
            release.set()
            await exit_task
        finally:
            release.set()
            await asyncio.gather(exit_task, return_exceptions=True)

    assert not cancelled.is_set()
    assert studio.terminal_stopped.is_set()
    assert harness.events.index("pty-cleaned") < harness.events.index("tmux-wait:0")
    _assert_owned_contexts_closed(harness)


async def test_owner_cancel_before_pairing_cancels_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancel an unpaired launcher instead of waiting for a never-completed pair."""
    harness = _install_fakes(monkeypatch, socket_exists=False, tmux_status=0)
    starting = asyncio.Event()
    cancelled = asyncio.Event()

    async def run_launcher(_config, _pty) -> None:
        """Wait before pairing and record the owner's cancellation."""
        starting.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(local, "run_launcher", run_launcher)
    context = local.local_studio(
        tmp_path, xterm_js=tmp_path / "xterm.js", xterm_css=tmp_path / "xterm.css"
    )
    async with asyncio.timeout(0.2):
        owner = asyncio.create_task(context.__aenter__())
        await starting.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

    assert cancelled.is_set()
    _assert_owned_contexts_closed(harness)


async def test_owner_shutdown_cancels_incomplete_request_before_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use Uvicorn's shutdown seam to cancel a request waiting for body bytes."""
    server = local.LocalServer(local.FastAPI())
    entered = asyncio.Event()
    finished = asyncio.Event()
    events: list[str] = []

    async def incomplete_request() -> None:
        """Model an owned HTTP request whose body never completes."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("request-cancelled")
            finished.set()

    async def lifespan_shutdown() -> None:
        """Require request cancellation before application lifespan teardown."""
        await finished.wait()
        events.append("lifespan-stopped")

    async def no_delay(_delay: float) -> None:
        """Avoid Uvicorn's fixed connection-close delay in this unit test."""
        return None

    connection = Mock()
    listener = Mock(wait_closed=AsyncMock())
    server.servers = [listener]
    server.lifespan = SimpleNamespace(shutdown=lifespan_shutdown)
    request = asyncio.create_task(incomplete_request())
    server.server_state.connections.add(connection)
    server.server_state.tasks.add(request)
    log_error = Mock()
    monkeypatch.setattr(local.uvicorn.server.logger, "error", log_error)
    monkeypatch.setattr(local.uvicorn.server.asyncio, "sleep", no_delay)
    await entered.wait()
    try:
        async with asyncio.timeout(0.2):
            await server.shutdown()
        assert request.cancelled()
        assert events == ["request-cancelled", "lifespan-stopped"]
        log_error.assert_not_called()
        listener.close.assert_called_once_with()
        listener.wait_closed.assert_awaited_once_with()
        connection.shutdown.assert_called_once_with()
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
