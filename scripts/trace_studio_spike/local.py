"""Run one disposable trace studio entirely on loopback."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import shutil
import signal
import socket
import stat
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from scripts.trace_studio_spike.browser_origins import validate_browser_origins
from scripts.trace_studio_spike.dashboard_fixture import create_dashboard
from scripts.trace_studio_spike.launcher import LauncherConfig, PtySession, run_launcher
from scripts.trace_studio_spike.relay import (
    Binding,
    LocalRelay,
    create_page_app,
    create_relay,
)

LOCAL_TOOL_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def _trusted_path(path: Path, writable_root: Path, *, package: bool = False) -> Path:
    """Resolve trusted startup inputs outside every PTY-writable run directory."""
    try:
        canonical = path.resolve(strict=True)
    except OSError as error:
        raise ValueError("Choose an installed trusted startup input.") from error
    if canonical.is_relative_to(writable_root):
        raise ValueError(
            "Trusted startup inputs must stay outside the writable run tree."
        )
    if package:
        source = canonical / "trace_to_skill"
        if not source.is_dir():
            raise ValueError(
                "Choose a root containing the installed trace_to_skill package."
            )
        if source.is_symlink():
            raise ValueError("The installed TTS package must not contain a symlink.")
        for entry in source.rglob("*"):
            metadata = entry.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError(
                    "The installed TTS package must not contain a symlink."
                )
            # Directory link counts include child directories; only regular files
            # must have a single name before the sandbox's file-link deny applies.
            if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
                raise ValueError(
                    "Installed TTS package files must have one filesystem link."
                )
    elif not canonical.is_file():
        raise ValueError("Choose an installed regular asset file.")
    elif canonical.stat().st_nlink != 1:
        raise ValueError("Installed asset files must have one filesystem link.")
    return canonical


def _sandbox_metadata(paths: tuple[Path, ...]) -> str:
    """Encode literal ancestor metadata rules without expanding file-content reads."""
    parents = sorted({str(parent) for path in paths for parent in path.parents})
    literals = " ".join(
        "(literal " + json.dumps(parent, ensure_ascii=False) + ")" for parent in parents
    )
    return f"(allow file-read-metadata {literals})"


def _sandbox_profile(policy: Path, paths: tuple[Path, ...]) -> str:
    """Append selected ancestor metadata to the trusted sandbox policy."""
    return f"{policy.read_text()}\n{_sandbox_metadata(paths)}"


class LocalServer(uvicorn.Server):
    """Expose Uvicorn startup as an event and leave signals to the fixture."""

    def __init__(self, app: FastAPI) -> None:
        """Serve the app without request or terminal logging."""
        super().__init__(uvicorn.Config(app, access_log=False, log_level="warning"))
        self.ready = asyncio.Event()

    async def _wait_tasks_to_complete(self) -> None:
        """Cancel and join owned requests before Uvicorn shuts down the lifespan."""
        tasks = tuple(self.server_state.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for server in self.servers:
            await server.wait_closed()

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Leave signal handling to the process that owns all three servers."""
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Signal readiness only after Uvicorn starts serving the socket."""
        await super().startup(sockets)
        if self.started:
            self.ready.set()


def _loopback_socket(port_setting: str) -> socket.socket:
    """Bind the configured IPv4 loopback port from the sandbox allowlist."""
    port = int(os.environ[port_setting])
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
    except BaseException:
        listener.close()
        raise
    return listener


@asynccontextmanager
async def _serve(app: FastAPI, listener: socket.socket) -> AsyncIterator[None]:
    """Start a local server and stop it once the owning fixture exits."""
    server = LocalServer(app)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    ready = asyncio.create_task(server.ready.wait())
    try:
        await asyncio.wait({task, ready}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            await task
            raise RuntimeError("The local fixture server stopped before startup.")
        yield
    finally:
        ready.cancel()
        server.should_exit = True
        await asyncio.gather(ready, return_exceptions=True)
        await task


async def _tmux_command(
    tmux: str, address: Path, env: dict[str, str], command: str
) -> int:
    """Run a fixed control command against the fixture's private tmux server."""
    process = await asyncio.create_subprocess_exec(
        tmux,
        "-S",
        str(address),
        command,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return await process.wait()


@dataclass(frozen=True, slots=True)
class LocalStudio:
    """The browser URL and trusted revocation handle of one local fixture."""

    app_origin: str
    browser_url: str
    relay_origin: str
    relay: LocalRelay
    # The isolated browser proof waits for owned terminal teardown.
    terminal_stopped: asyncio.Event


@asynccontextmanager
async def local_studio(
    scratch: Path, *, xterm_js: Path, xterm_css: Path
) -> AsyncIterator[LocalStudio]:
    """Start the local dashboard, relay, browser page and one synthetic shell."""
    writable_root = Path(
        os.environ.get("TRACE_SPIKE_SCRATCH_ROOT", str(scratch.parent.resolve()))
    )
    xterm_js = _trusted_path(xterm_js, writable_root)
    xterm_css = _trusted_path(xterm_css, writable_root)
    tmux = shutil.which("tmux", path=LOCAL_TOOL_PATH)
    if tmux is None:
        raise RuntimeError("Install tmux in a standard Homebrew or system directory.")
    async with AsyncExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=scratch)))
        tmux_socket = home / "tmux.sock"
        temporary = home / "tmp"
        temporary.mkdir()
        child_env = {
            "PATH": LOCAL_TOOL_PATH,
            "TERM": "xterm-256color",
            "TMPDIR": str(temporary),
        }
        dashboard_socket = stack.enter_context(
            _loopback_socket("TRACE_SPIKE_DASHBOARD_PORT")
        )
        relay_socket = stack.enter_context(_loopback_socket("TRACE_SPIKE_RELAY_PORT"))
        app_socket = stack.enter_context(_loopback_socket("TRACE_SPIKE_APP_PORT"))
        dashboard_origin = f"http://127.0.0.1:{dashboard_socket.getsockname()[1]}"
        site = f"{secrets.token_hex(16)}.localhost"
        relay_port = relay_socket.getsockname()[1]
        app_origin, relay_origin = validate_browser_origins(
            f"http://app.{site}:{app_socket.getsockname()[1]}",
            f"http://relay.{site}:{relay_port}",
        )
        binding = Binding(
            user_id="local-owner", session_id="local-session", generation=1
        )
        token = secrets.token_urlsafe()
        bootstrap_token = secrets.token_urlsafe()
        relay = LocalRelay(
            binding=binding,
            app_origin=app_origin,
            relay_origin=relay_origin,
            launcher_token=token,
        )
        await stack.enter_async_context(_serve(create_dashboard(), dashboard_socket))
        await stack.enter_async_context(_serve(create_relay(relay), relay_socket))
        await stack.enter_async_context(
            _serve(
                create_page_app(
                    relay,
                    bootstrap_token=bootstrap_token,
                    xterm_js=xterm_js,
                    xterm_css=xterm_css,
                ),
                app_socket,
            )
        )
        pty = PtySession(
            (
                tmux,
                "-S",
                str(tmux_socket),
                "-f",
                "/dev/null",
                "new-session",
                "-s",
                "studio",
                "/bin/sh",
                "-i",
            ),
            home=home,
            env=child_env,
        )

        async def refresh_terminal() -> None:
            """Ask this fixture's tmux client to redraw its current screen."""
            await _tmux_command(tmux, tmux_socket, child_env, "refresh-client")

        config = LauncherConfig(
            relay_url=(
                f"ws://127.0.0.1:{relay_port}/launcher/"
                f"{binding.session_id}/{binding.generation}"
            ),
            relay_origin=relay_origin,
            dashboard_origin=dashboard_origin,
            token=token,
            refresh_terminal=refresh_terminal,
        )

        terminal_stopped = asyncio.Event()

        async def launch_terminal() -> None:
            """Reap the private tmux server when the launcher ends or is revoked."""
            try:
                await run_launcher(config, pty)
            finally:
                launcher_error = sys.exception()
                try:
                    if tmux_socket.is_socket():
                        status = await _tmux_command(
                            tmux, tmux_socket, child_env, "kill-server"
                        )
                        if status:
                            raise RuntimeError(
                                f"Private tmux shutdown exited with status {status}."
                            )
                except Exception as shutdown_error:
                    if launcher_error is None:
                        raise
                    launcher_error.add_note(str(shutdown_error))
                finally:
                    terminal_stopped.set()

        launcher = asyncio.create_task(launch_terminal())
        ready = asyncio.create_task(relay.launcher_connected.wait())
        paired = False
        try:
            await asyncio.wait({ready, launcher}, return_when=asyncio.FIRST_COMPLETED)
            if launcher.done():
                await launcher
                raise RuntimeError("The local launcher stopped before pairing.")
            paired = True
            yield LocalStudio(
                app_origin=app_origin,
                browser_url=f"{app_origin}/#bootstrap={bootstrap_token}",
                relay_origin=relay_origin,
                relay=relay,
                terminal_stopped=terminal_stopped,
            )
        finally:
            ready.cancel()
            try:
                await relay.revoke()
            finally:
                if not paired:
                    launcher.cancel()
                await asyncio.gather(ready, return_exceptions=True)
                with contextlib.suppress(asyncio.CancelledError):
                    await launcher


async def _run(args: argparse.Namespace) -> None:
    """Print the disposable browser URL and wait for one shutdown signal."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for shutdown_signal in signals:
        loop.add_signal_handler(shutdown_signal, stop.set)
    try:
        async with local_studio(
            args.scratch, xterm_js=args.xterm_js, xterm_css=args.xterm_css
        ) as fixture:
            print(f"Trace studio fixture: {fixture.browser_url}", flush=True)
            await stop.wait()
    finally:
        for shutdown_signal in signals:
            loop.remove_signal_handler(shutdown_signal)


def main() -> None:
    """Start the disposable fixture with installed local xterm assets."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--xterm-js", required=True, type=Path)
    parser.add_argument("--xterm-css", required=True, type=Path)
    asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
