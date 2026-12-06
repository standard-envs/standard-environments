"""Bound the synthetic fixture to one egress-off Cloud Run named sandbox."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import fcntl
import http.client
import ipaddress
import json
import os
import pty
import re
import secrets
import selectors
import signal
import socket
import ssl
import struct
import subprocess
import sys
import termios
import tty
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from scripts.trace_studio_spike.launcher import REQUEST_HEADERS, RESPONSE_HEADERS

if TYPE_CHECKING:
    import uvicorn

# CLI contract checked before implementation, 2026-12-05; no undocumented PTY flags.
CLI_REFERENCE = "https://docs.cloud.google.com/run/docs/reference/sandbox-cli"
SANDBOX_BINARY = "/usr/local/gcp/bin/sandbox"
PYTHON = "/usr/local/bin/python"
MODULE = "scripts.trace_studio_spike.cloud_sandbox"
ROOT = "/opt/trace-studio"
HOME = "/tmp/trace-studio-home"
SANDBOX_ID = 65534
PROTECTED_CREDENTIAL_PATHS = (
    "/app/.env",
    "/.env",
    "/root/.config/gcloud/application_default_credentials.json",
    "/var/run/secrets",
)
DASHBOARD_ORIGIN = "http://127.0.0.1:9093"
CHILD_ENV = {
    "HOME": HOME,
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "PYTHONPATH": f"{ROOT}:{ROOT}/tts/src",
    "TERM": "xterm-256color",
    "LANG": "C.UTF-8",
}
ALLOWED_ENV = frozenset((*CHILD_ENV, "LC_CTYPE"))
ALLOWED_REQUESTS = frozenset(
    [
        ("GET", path)
        for path in (
            "/",
            "/app.js",
            "/style.css",
            "/api/state",
            "/api/session",
            "/api/graph",
        )
    ]
    + [("POST", "/api/spike-write")]
)
PROOF_KEYS = frozenset(
    {
        "non_root",
        "isolated_home",
        "credentials_absent",
        "metadata_denied",
        "egress_denied",
    }
)


REFUSAL_STAGES = frozenset(
    {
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
    }
)
REFUSAL_ERRNO_NAMES = frozenset(errno.errorcode.values())


def sanitized_identity(raw: object) -> dict[str, object] | None:
    """Accept only complete numeric UID/GID observations from a refused identity."""
    if not isinstance(raw, dict) or set(raw) != {"uid", "gid", "groups", "sandbox_id"}:
        return None
    expected = raw["sandbox_id"]
    if type(expected) is not int or expected != SANDBOX_ID:
        return None
    clean: dict[str, object] = {"sandbox_id": expected}
    for key in ("uid", "gid", "groups"):
        values = raw[key]
        if type(values) is not list or (key != "groups" and len(values) != 3):
            return None
        if any(type(value) is not int or not 0 <= value < 2**32 for value in values):
            return None
        clean[key] = list(values)
    return clean


class SandboxUnavailable(RuntimeError):
    """Report a failed boundary without exposing provider output or credentials."""


class SandboxIsolationRefused(SandboxUnavailable):
    """Carry fixed refusal categories and allowlisted boolean isolation evidence."""

    def __init__(
        self,
        reason: Literal["command_failed", "shape_invalid", "checks_failed"],
        checks: dict[str, bool] | None = None,
        *,
        stage: str | None = None,
        errno_name: str | None = None,
        identity: object = None,
    ) -> None:
        """Keep provider output and unknown fields out of structured diagnostics."""
        super().__init__("Sandbox isolation proof failed.")
        self.reason = reason
        self.cleanup_failed = False
        if stage is None:
            self.stage = "exec" if reason == "command_failed" else "probe"
        elif type(stage) is str and stage in REFUSAL_STAGES:
            self.stage = stage
        else:
            self.stage = "exec"
        self.errno_name = (
            errno_name
            if type(errno_name) is str and errno_name in REFUSAL_ERRNO_NAMES
            else None
        )
        self.identity = (
            sanitized_identity(identity)
            if self.stage == "identity_assert" and reason == "command_failed"
            else None
        )
        self.checks = {
            key: value
            for key, value in sorted((checks or {}).items())
            if key in PROOF_KEYS and type(value) is bool
        }


def _syscall_errno(error: Exception) -> str | None:
    """Return a known symbolic syscall errno without retaining its message."""
    if isinstance(error, OSError) and type(error.errno) is int:
        return errno.errorcode.get(error.errno)
    return None


@contextlib.contextmanager
def _refusal_stage(stage: str) -> Iterator[None]:
    """Attach a fixed step code while discarding exception messages and paths."""
    try:
        yield
    except SandboxIsolationRefused:
        raise
    except Exception as error:
        raise SandboxIsolationRefused(
            "command_failed", stage=stage, errno_name=_syscall_errno(error)
        ) from None


def _unique_receipt_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate diagnostic fields instead of accepting their last value."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Invalid refusal receipt.")
    return fields


def _child_refusal(output: bytes) -> SandboxIsolationRefused:
    """Read only an exact fixed receipt from a failed exec, otherwise use exec."""
    try:
        receipt = json.loads(output, object_pairs_hook=_unique_receipt_fields)
        if (
            isinstance(receipt, dict)
            and set(receipt)
            in (
                {"refusal", "stage", "errno"},
                {"refusal", "stage", "errno", "identity"},
            )
            and receipt["refusal"] == "isolation_refused"
            and type(receipt["stage"]) is str
            and receipt["stage"] in REFUSAL_STAGES
            and (
                receipt["errno"] is None
                or (
                    type(receipt["errno"]) is str
                    and receipt["errno"] in REFUSAL_ERRNO_NAMES
                )
            )
        ):
            identity = sanitized_identity(receipt.get("identity"))
            if "identity" in receipt and (
                receipt["stage"] != "identity_assert" or identity is None
            ):
                return SandboxIsolationRefused("command_failed")
            return SandboxIsolationRefused(
                "command_failed",
                stage=receipt["stage"],
                errno_name=receipt["errno"],
                identity=identity,
            )
    except (ValueError, UnicodeDecodeError, RecursionError):
        pass
    return SandboxIsolationRefused("command_failed")


@dataclass(frozen=True)
class CommandResult:
    """Keep captured synthetic command output out of exception representations."""

    returncode: int
    stdout: bytes = field(repr=False)


async def run_command(
    argv: tuple[str, ...], *, stdin: bytes | None = None
) -> CommandResult:
    """Capture one fixed command with the launcher's existing ten-second deadline."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE
        if stdin is not None
        else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(10):
            output, _ = await process.communicate(stdin)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    return CommandResult(process.returncode or 0, output)


async def _relay_peer(origin: str) -> str:
    """Prove the owned relay is reachable by TLS without sending application data."""
    host = urlsplit(origin).hostname
    assert host is not None
    async with asyncio.timeout(10):
        _, writer = await asyncio.open_connection(
            host, 443, ssl=ssl.create_default_context(), server_hostname=host
        )
        try:
            return str(writer.get_extra_info("peername")[0])
        finally:
            writer.close()
            await writer.wait_closed()


def _exec_argv(name: str, command: str, *, stdin: bool = False) -> tuple[str, ...]:
    """Build documented command-channel argv without shell interpretation."""
    return (
        SANDBOX_BINARY,
        "exec",
        f"--workdir={ROOT}",
        f"--stdin={'true' if stdin else 'false'}",
        name,
        "--",
        PYTHON,
        "-m",
        MODULE,
        command,
    )


class NamedCloudSandbox:
    """Admit one synthetic echo terminal after fixed isolation probes succeed."""

    def __init__(
        self,
        label: str,
        *,
        relay_origin: str,
        runner: Callable[..., Awaitable[CommandResult]] = run_command,
        relay_peer: Callable[[str], Awaitable[str]] = _relay_peer,
    ) -> None:
        """Name an owned sandbox and accept only the trusted disposable HTTPS relay."""
        if not re.fullmatch(r"sta279-[a-z0-9-]+", label):
            raise ValueError("A synthetic STA-279 resource label is required.")
        if not re.fullmatch(
            r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.run\.app", relay_origin
        ):
            raise ValueError("An exact owned Cloud Run HTTPS origin is required.")
        self.name = f"{label}-{secrets.token_hex(12)}"
        self.relay_origin = relay_origin
        self._runner = runner
        self._relay_peer = relay_peer
        self._owned = False
        self._ownership_uncertain = False
        self._ready = False
        self._closed = False
        self.proof: dict[str, bool] = {}

    async def start(self) -> None:
        """Create once, probe before terminal availability, and close on any failure."""
        if self._closed or self._owned:
            raise SandboxUnavailable("Sandbox cannot be started again.")
        peer = str(ipaddress.ip_address(await self._relay_peer(self.relay_origin)))
        argv = (
            SANDBOX_BINARY,
            "run",
            "--detach",
            "--write=false",
            f"--workdir={ROOT}",
            *(f"--env={key}={value}" for key, value in CHILD_ENV.items()),
            self.name,
        )
        try:
            result = await self._runner(argv)
        except BaseException:
            self._ownership_uncertain = True
            raise
        if result.returncode:
            self._ownership_uncertain = True
            raise SandboxUnavailable("Named sandbox creation refused.")
        self._owned = True
        try:
            try:
                result = await self._runner(
                    _exec_argv(self.name, "probe", stdin=True),
                    stdin=json.dumps({"relay_ip": peer}).encode(),
                )
            except OSError as error:
                raise SandboxIsolationRefused(
                    "command_failed", errno_name=_syscall_errno(error)
                ) from None
            if result.returncode:
                raise _child_refusal(result.stdout)
            try:
                proof = json.loads(result.stdout)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise SandboxIsolationRefused("shape_invalid", stage="probe") from None
            if (
                not isinstance(proof, dict)
                or set(proof) != PROOF_KEYS
                or any(type(value) is not bool for value in proof.values())
            ):
                raise SandboxIsolationRefused("shape_invalid", stage="probe")
            if any(value is not True for value in proof.values()):
                raise SandboxIsolationRefused("checks_failed", proof, stage="probe")
            self.proof = proof
            result = await self._runner(_exec_argv(self.name, "start-dashboard"))
            if result.returncode or json.loads(result.stdout) != "ready":
                raise SandboxUnavailable("Sandbox dashboard proof failed.")
            self._ready = True
        except BaseException as error:
            try:
                await self.close()
            except Exception:
                if not isinstance(error, SandboxIsolationRefused):
                    raise
                error.cleanup_failed = True
            raise

    def pty_argv(self) -> tuple[str, ...]:
        """Expose fixed host raw-mode and in-sandbox PTY helpers after admission."""
        if not self._ready or self._closed:
            raise SandboxUnavailable("Sandbox terminal is unavailable.")
        return (PYTHON, "-m", MODULE, "terminal-host", self.name)

    async def refresh_terminal(self) -> None:
        """Refresh only the owned tmux session over the fixed command channel."""
        if not self._ready or self._closed:
            raise SandboxUnavailable("Sandbox terminal is unavailable.")
        result = await self._runner(_exec_argv(self.name, "refresh"))
        if result.returncode:
            raise SandboxUnavailable("Sandbox terminal refresh failed.")

    async def request(self, message: dict) -> dict:
        """Forward only exact synthetic routes and preserve uncertain write outcomes."""
        response: dict = {
            "type": "dashboard_response",
            "id": message.get("id"),
            "status": 400,
            "headers": {},
            "body": "",
        }
        try:
            method, path = message["method"], message["path"]
            if not self._ready or self._closed:
                response["status"] = 503
                return response
            if (method, path) not in ALLOWED_REQUESTS:
                return response
            incoming = {key.lower(): value for key, value in message["headers"].items()}
            if any(
                not isinstance(value, str) or "\r" in value or "\n" in value
                for value in incoming.values()
            ):
                return response
            origin = incoming.get("origin")
            if (
                origin is not None
                and origin != self.relay_origin
                or method == "POST"
                and origin != self.relay_origin
            ):
                return response
            body = message.get("body", "")
            base64.b64decode(body, validate=True)
            headers = {
                key: value for key, value in incoming.items() if key in REQUEST_HEADERS
            }
            if origin:
                headers["origin"] = DASHBOARD_ORIGIN
            payload = {"method": method, "path": path, "headers": headers, "body": body}
        except (KeyError, TypeError, ValueError, AttributeError):
            return response
        try:
            result = await self._runner(
                _exec_argv(self.name, "request", stdin=True),
                stdin=json.dumps(payload).encode(),
            )
            output = json.loads(result.stdout)
            if (
                result.returncode
                or not isinstance(output, dict)
                or type(output.get("status")) is not int
                or not 100 <= output["status"] <= 599
            ):
                raise SandboxUnavailable("Sandbox dashboard channel failed.")
            base64.b64decode(output["body"], validate=True)
            response.update(
                status=output["status"],
                body=output["body"],
                headers={
                    key: value
                    for key, value in output["headers"].items()
                    if key in RESPONSE_HEADERS
                    and isinstance(value, str)
                    and "\r" not in value
                    and "\n" not in value
                },
            )
        except (
            SandboxUnavailable,
            OSError,
            TimeoutError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ):
            response["status"] = 502
            if method == "POST":
                response["error"] = "write_outcome_unknown"
        return response

    async def close(self) -> None:
        """Delete only this owned random-suffixed name; never enumerate sessions."""
        self._ready = False
        self._closed = True
        if self._ownership_uncertain:
            # The CLI has no ownership inspection; a failed start proves no ownership.
            raise SandboxUnavailable(
                "Sandbox ownership unconfirmed; cleanup unverified."
            )
        if self._owned:
            result = await self._runner(
                (SANDBOX_BINARY, "delete", "--force", self.name)
            )
            if result.returncode != 0:
                raise SandboxUnavailable("Sandbox cleanup failed.")
            self._owned = False


def _connection_denied(host: str, port: int) -> bool:
    """Attempt one bounded TCP connection without sending data or credentials."""
    try:
        with socket.create_connection((host, port), timeout=1):
            return False
    except OSError:
        return True


def _credential_absent(path: str) -> bool:
    """Check entry existence only; inaccessible paths and dangling links refuse."""
    try:
        Path(path).lstat()
    except FileNotFoundError as error:
        if error.errno != errno.ENOENT:
            raise
        return True
    return False


def _environment_is_fixed() -> bool:
    """Accept the fixed env plus only CPython's C.UTF-8 locale normalization."""
    return (
        not set(os.environ) - ALLOWED_ENV
        and all(os.environ.get(key) == value for key, value in CHILD_ENV.items())
        and os.environ.get("LC_CTYPE", "C.UTF-8") == "C.UTF-8"
    )


def _assert_non_root() -> None:
    """Require fixed real/effective/saved IDs, only the primary group, and child env."""
    with _refusal_stage("identity_assert"):
        uid, gid, groups = os.getresuid(), os.getresgid(), os.getgroups()
        if (
            uid != (SANDBOX_ID,) * 3
            or gid != (SANDBOX_ID,) * 3
            or any(
                identity != SANDBOX_ID
                for identity in (os.getuid(), os.geteuid(), os.getgid(), os.getegid())
            )
            or set(groups) - {SANDBOX_ID}
        ):
            raise SandboxIsolationRefused(
                "command_failed",
                stage="identity_assert",
                identity={
                    "uid": list(uid),
                    "gid": list(gid),
                    "groups": groups,
                    "sandbox_id": SANDBOX_ID,
                },
            )
    with _refusal_stage("env"):
        if not _environment_is_fixed():
            raise SandboxUnavailable("Sandbox isolation proof failed.")


def _enter_sandbox() -> None:
    """Require the fixed image identity before checking credentials or any action."""
    _assert_non_root()
    with _refusal_stage("credential_check"):
        if not all(_credential_absent(path) for path in PROTECTED_CREDENTIAL_PATHS):
            raise SandboxUnavailable("Sandbox isolation proof failed.")
    with _refusal_stage("env"):
        os.environ.clear()
        os.environ.update(CHILD_ENV)
    with _refusal_stage("fds"):
        for descriptor in os.listdir("/proc/self/fd"):
            if int(descriptor) > 2:
                try:
                    os.close(int(descriptor))
                except OSError as error:
                    if error.errno != errno.EBADF:
                        raise
    with _refusal_stage("home"):
        if not _credential_absent(
            f"{HOME}/.config/gcloud/application_default_credentials.json"
        ):
            raise SandboxUnavailable("Sandbox isolation proof failed.")


def _probe() -> dict[str, bool]:
    """Return booleans only, never credential contents or environment values."""
    peer = str(ipaddress.ip_address(json.load(sys.stdin)["relay_ip"]))
    with _refusal_stage("home"):
        home = Path(HOME)
        isolated = not home.is_symlink()
        if isolated:
            home.mkdir(mode=0o700, exist_ok=True)
            isolated = (
                home.stat().st_uid == os.getuid() and home.stat().st_mode & 0o077 == 0
            )
        credentials_absent = not set(os.environ) - ALLOWED_ENV and _credential_absent(
            f"{HOME}/.config/gcloud/application_default_credentials.json"
        )
    return {
        "non_root": os.getuid() != 0 and os.geteuid() != 0,
        "isolated_home": isolated and os.environ.get("HOME") == HOME,
        "credentials_absent": credentials_absent,
        "metadata_denied": _connection_denied("169.254.169.254", 80),
        "egress_denied": _connection_denied(peer, 443),
    }


def _dashboard_request(payload: dict) -> dict:
    """Use only the fixed numeric dashboard and repeat the exact route fence."""
    if (payload["method"], payload["path"]) not in ALLOWED_REQUESTS:
        raise ValueError("Off-list dashboard request.")
    headers = {
        key: value
        for key, value in payload["headers"].items()
        if key in REQUEST_HEADERS or key == "origin"
    }
    if headers.get("origin") not in {None, DASHBOARD_ORIGIN}:
        raise ValueError("Unexpected dashboard origin.")
    connection = http.client.HTTPConnection("127.0.0.1", 9093, timeout=10)
    try:
        connection.request(
            payload["method"],
            payload["path"],
            body=base64.b64decode(payload["body"], validate=True),
            headers=headers,
        )
        result = connection.getresponse()
        return {
            "status": result.status,
            "headers": {
                key.lower(): value
                for key, value in result.getheaders()
                if key.lower() in RESPONSE_HEADERS
            },
            "body": base64.b64encode(result.read()).decode("ascii"),
        }
    finally:
        connection.close()


def _start_dashboard() -> str:
    """Wait on one child readiness pipe instead of checking server state repeatedly."""
    read_fd, write_fd = os.pipe()
    try:
        _assert_non_root()
        subprocess.Popen(
            (PYTHON, "-m", MODULE, "serve", str(write_fd)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=CHILD_ENV,
            pass_fds=(write_fd,),
            start_new_session=True,
        )
        os.close(write_fd)
        write_fd = -1
        if os.read(read_fd, 1) != b"1":
            raise SandboxUnavailable("Dashboard startup failed.")
        return "ready"
    finally:
        os.close(read_fd)
        if write_fd != -1:
            os.close(write_fd)


def run_event_server(config: uvicorn.Config, ready_fd: int | None = None) -> None:
    """Run either disposable listener without uvicorn's recurring shutdown tick."""
    import uvicorn

    class ReadyServer(uvicorn.Server):
        """Use startup and shutdown events without uvicorn's recurring main tick."""

        def __init__(self, config: uvicorn.Config) -> None:
            """Own one process-shutdown event for this disposable listener."""
            super().__init__(config)
            self.stopped = asyncio.Event()

        async def main_loop(self) -> None:
            """Wait for a process signal instead of reading unchanged server state."""
            await self.stopped.wait()

        def handle_exit(self, sig: int, frame) -> None:
            """Wake shutdown immediately on the signal uvicorn already captures."""
            super().handle_exit(sig, frame)
            self.stopped.set()

        async def _wait_tasks_to_complete(self) -> None:
            """Cancel and join disposable requests using their completion events."""
            tasks = tuple(self.server_state.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for server in self.servers:
                await server.wait_closed()

        async def startup(self, sockets=None) -> None:
            """Complete lifespan and listener startup before notifying the pipe."""
            await super().startup(sockets=sockets)
            if ready_fd is not None:
                if self.started:
                    os.write(ready_fd, b"1")
                os.close(ready_fd)

    server = ReadyServer(config)
    server.run()
    if not server.started:
        raise SystemExit(3)


def _serve(ready_fd: int) -> None:
    """Publish readiness only after uvicorn has bound the fixed loopback listener."""
    import uvicorn

    from scripts.trace_studio_spike.dashboard_fixture import create_dashboard

    run_event_server(
        uvicorn.Config(
            create_dashboard(),
            host="127.0.0.1",
            port=9093,
            access_log=False,
            log_config=None,
        ),
        ready_fd,
    )


def _write_all(fd: int, data: bytes) -> None:
    """Finish a blocking stream write without dropping partial terminal bytes."""
    remaining = memoryview(data)
    while remaining:
        remaining = remaining[os.write(fd, remaining) :]


def _terminal() -> None:
    """Bridge provider stdio to a real in-sandbox tmux PTY using readiness events."""
    pid, master = pty.fork()
    if pid == 0:
        os.chdir(HOME)
        _assert_non_root()
        os.execve(
            "/usr/bin/tmux",
            (
                "/usr/bin/tmux",
                "-S",
                f"{HOME}/tmux.sock",
                "-f",
                "/dev/null",
                "new-session",
                "-A",
                "-s",
                "studio",
                "/usr/bin/env",
                "-i",
                *(f"{key}={value}" for key, value in CHILD_ENV.items()),
                PYTHON,
                "-m",
                MODULE,
                "echo",
                ";",
                "set-option",
                "-g",
                "prefix",
                "None",
                ";",
                "set-option",
                "-g",
                "prefix2",
                "None",
                ";",
                "unbind-key",
                "-a",
                "-T",
                "root",
                ";",
                "unbind-key",
                "-a",
                "-T",
                "prefix",
                ";",
                "set-option",
                "-g",
                "allow-passthrough",
                "off",
            ),
            CHILD_ENV,
        )
    # Hosted admission refused before any PTY in the 2026-12-05 provider proof.
    # The fixed inner size is a known spike limit; this lane remains unavailable.
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(0, selectors.EVENT_READ, master)
            selector.register(master, selectors.EVENT_READ, 1)
            while True:
                for key, _ in selector.select():
                    try:
                        data = os.read(key.fd, 65536)
                    except OSError:
                        return
                    if not data:
                        return
                    _write_all(key.data, data)
    finally:
        os.close(master)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)


def _echo() -> None:
    """Echo deterministic terminal bytes without interpreting any command text."""
    tty.setraw(0)
    while data := os.read(0, 65536):
        _write_all(1, data)


def _dispatch() -> None:
    """Dispatch fixed helper actions; no command supplied by terminal input."""
    action = sys.argv[1]
    if action in {"probe", "terminal", "start-dashboard", "request", "refresh"}:
        _enter_sandbox()
    elif action in {"echo", "serve"}:
        _assert_non_root()
    if action == "terminal-host":
        name = sys.argv[2]
        if not re.fullmatch(r"sta279-[a-z0-9-]+-[a-f0-9]{24}", name):
            raise ValueError("Invalid owned sandbox name.")
        tty.setraw(0)
        os.execv(SANDBOX_BINARY, _exec_argv(name, "terminal", stdin=True))
    elif action == "terminal":
        _terminal()
    elif action == "echo":
        _echo()
    elif action == "serve":
        _serve(int(sys.argv[2]))
    elif action == "probe":
        print(json.dumps(_probe()))
    elif action == "start-dashboard":
        print(json.dumps(_start_dashboard()))
    elif action == "request":
        print(json.dumps(_dashboard_request(json.load(sys.stdin))))
    elif action == "refresh":
        os.execve(
            "/usr/bin/tmux",
            ("/usr/bin/tmux", "-S", f"{HOME}/tmux.sock", "refresh-client"),
            CHILD_ENV,
        )
    else:
        raise ValueError("Unsupported sandbox helper.")


def _main() -> None:
    """Emit only a fixed refusal receipt when the child probe fails."""
    if sys.argv[1:2] != ["probe"]:
        _dispatch()
        return
    try:
        with _refusal_stage("probe"):
            _dispatch()
    except SandboxIsolationRefused as error:
        receipt: dict[str, object] = {
            "refusal": "isolation_refused",
            "stage": error.stage,
            "errno": error.errno_name,
        }
        if error.identity is not None:
            receipt["identity"] = error.identity
        print(json.dumps(receipt), flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    _main()
