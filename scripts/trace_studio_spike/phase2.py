"""Run the disposable synthetic Cloud Run relay or named-sandbox fixture."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from scripts.trace_studio_spike.browser_origins import SyntheticHttpsProfile
from scripts.trace_studio_spike.cloud_sandbox import (
    NamedCloudSandbox,
    SandboxIsolationRefused,
    SandboxUnavailable,
    run_event_server,
)
from scripts.trace_studio_spike.launcher import LauncherConfig, PtySession, run_launcher
from scripts.trace_studio_spike.relay import Binding, LocalRelay, create_relay


@dataclass(frozen=True, slots=True)
class Settings:
    """Keep the synthetic generation and ephemeral authorities in trusted processes."""

    profile: SyntheticHttpsProfile
    launcher_token: str = field(repr=False)
    bootstrap_token: str | None = field(repr=False)

    @classmethod
    def from_environment(cls, env: Mapping[str, str], *, relay: bool) -> Settings:
        """Require separate credentials and one immutable synthetic session."""
        profile = SyntheticHttpsProfile(
            env["TRACE_SPIKE_RELAY_ORIGIN"], env["TRACE_SPIKE_SESSION"], 1
        )
        launcher_token = env["TRACE_SPIKE_LAUNCHER_TOKEN"]
        bootstrap_token = env.get("TRACE_SPIKE_BOOTSTRAP_TOKEN")
        if (
            not launcher_token
            or (relay and (not bootstrap_token or bootstrap_token == launcher_token))
            or (not relay and bootstrap_token is not None)
        ):
            raise ValueError("Invalid synthetic fixture authority configuration.")
        return cls(profile, launcher_token, bootstrap_token)


class CloudRunTls:
    """Reflect Cloud Run's frontend TLS assertion without trusting host overrides."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap only the disposable Cloud Run ingress application."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Accept only one HTTPS assertion from the managed service ingress."""
        if scope["type"] in {"http", "websocket"} and [
            value for key, value in scope["headers"] if key == b"x-forwarded-proto"
        ] == [b"https"]:
            scope = {**scope, "scheme": "https" if scope["type"] == "http" else "wss"}
        await self.app(scope, receive, send)


def relay_app(settings: Settings) -> ASGIApp:
    """Serve only the narrowly scoped synthetic relay, with no mounted secrets."""
    profile = settings.profile
    if not settings.bootstrap_token:
        raise ValueError("Synthetic browser authority is required.")
    relay = LocalRelay(
        Binding("synthetic-admin", profile.session_id, profile.generation),
        profile.app_origin,
        profile.relay_origin,
        settings.launcher_token,
        https_profile=profile,
    )
    return CloudRunTls(create_relay(relay, bootstrap_token=settings.bootstrap_token))


async def run_job(settings: Settings, scratch: Path) -> None:
    """Admit one proven isolation boundary before starting an echo terminal."""
    profile = settings.profile
    sandbox = NamedCloudSandbox(profile.session_id, relay_origin=profile.relay_origin)
    refusal: SandboxIsolationRefused | None = None
    try:
        try:
            await sandbox.start()
        except SandboxIsolationRefused as error:
            refusal = error
            receipt: dict[str, object] = {
                "fixture": "isolation_refused",
                "reason": refusal.reason,
                "stage": refusal.stage,
                "errno": refusal.errno_name,
                "checks": refusal.checks,
            }
            if refusal.identity is not None:
                receipt["identity"] = refusal.identity
            print(json.dumps(receipt), flush=True)
            raise
        print(
            json.dumps({"fixture": "isolation_admitted", "checks": sandbox.proof}),
            flush=True,
        )
        terminal = PtySession(
            sandbox.pty_argv(),
            home=scratch,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "TERM": "xterm-256color",
                "LANG": "C.UTF-8",
            },
            cwd=Path("/opt/trace-studio"),
        )
        config = LauncherConfig(
            relay_url=profile.launcher_url,
            token=settings.launcher_token,
            dashboard_origin="http://127.0.0.1:9093",
            relay_origin=profile.relay_origin,
            refresh_terminal=sandbox.refresh_terminal,
            https_profile=profile,
            dashboard_request=sandbox.request,
        )
        await run_launcher(config, terminal)
    finally:
        cleanup_failed = refusal is not None and refusal.cleanup_failed
        cleanup_completed = False
        try:
            deletion = asyncio.create_task(sandbox.close())
            cancelled = False
            while True:
                try:
                    await asyncio.shield(deletion)
                    break
                except asyncio.CancelledError:
                    if deletion.cancelled():
                        raise
                    cancelled = True
            cleanup_completed = True
            if cancelled:
                raise asyncio.CancelledError
        except Exception:
            cleanup_failed = True
            if refusal is None:
                raise SandboxUnavailable("Sandbox cleanup failed.") from None
        finally:
            if cleanup_failed:
                print(json.dumps({"fixture": "sandbox_cleanup_failed"}), flush=True)
            if cleanup_completed:
                print(json.dumps({"fixture": "sandbox_cleanup_completed"}), flush=True)


async def _job_until_signal(settings: Settings, scratch: Path) -> None:
    """Let the provider stop signal join the fixture cleanup before exiting."""
    task = asyncio.create_task(run_job(settings, scratch))
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await task
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main() -> None:
    """Select only the fixed hosted entrypoints, never a caller-provided command."""
    if sys.argv[1:] == ["relay"] and os.environ.get("K_SERVICE"):
        settings = Settings.from_environment(os.environ, relay=True)
        run_event_server(
            uvicorn.Config(
                relay_app(settings),
                host="0.0.0.0",
                port=int(os.environ["PORT"]),
                proxy_headers=False,
                access_log=False,
                log_level="warning",
            )
        )
    elif sys.argv[1:] == ["job"] and os.environ.get("CLOUD_RUN_JOB"):
        settings = Settings.from_environment(os.environ, relay=False)
        with tempfile.TemporaryDirectory(prefix="trace-spike-") as scratch:
            asyncio.run(_job_until_signal(settings, Path(scratch)))
    else:
        raise SystemExit("The hosted fixture requires its approved Cloud Run mode.")


if __name__ == "__main__":
    main()
