"""The SSH settings for `*.sandbox` hosts, and the WebSocket ProxyCommand relay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from ge_cli import COMMAND, COMMAND_NAMES, _push, _workflow_state

#: The comment above the Include that `setup ssh` adds to ~/.ssh/config.
_MARK = f"# Added by `{COMMAND} sandbox setup ssh`"

# macOS sockaddr_un.sun_path is 104 bytes including NUL (measured 2026-12-09).
_MAX_SOCKET_BYTES = 103
_AGENT_KEY_LIFETIME = "240"
_RELAY_CHUNK_BYTES = 65536
# SIGKILL leaves `se-ssh-*` key folders on disk until swept (measured 2026-12-23).
_STALE_KEY_DIR_AGE_SECONDS = 3600
_PID_RE = re.compile(r"SSH_AGENT_PID=(\d+);")

# Review: "a line break in the host passes the `Match`". True, and left open (ADR-0090):
# it takes tcsh and an OpenSSH before 9.6 without the backported check, a pattern cannot
# name a line break, and `ProxyCommand` has no safer token for the host.

#: `ssh` takes the first value it reads, so these win over the person's own. A
#: `ProxyCommand` turns off every later `ProxyJump`, so `%C` is `SHA1(%l%h%p%r)`.
_CONFIG = """\
Host *.sandbox
    User sandbox

Match originalhost "!*'*,*.sandbox" user sandbox
    Port 22
    ProxyCommand {command}
    IdentityAgent "{socket_folder}/%C.agent"
    IdentityFile none
    IdentitiesOnly no
    UserKnownHostsFile "{folder}/%C.known_hosts"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking yes
    ForwardAgent no
    ForwardX11 no
"""


def folder() -> Path:
    """Where our SSH config, host keys and locks live, as an absolute path."""
    return _push.config_path().parent.absolute() / "ssh"


def _quoted(path: object) -> str:
    """*path* as `ssh` reads it between double quotes, where a `%` starts a token."""
    return str(path).replace("%", "%%").replace("\\", r"\\").replace('"', r"\"")


def _pattern(path: object) -> str:
    """*path* for an Include, which takes a file pattern: `?` is any one character, as
    older OpenSSH reads `%%` and a doubled backslash differently here."""
    return re.sub(r"[\\%\[]", "?", str(path)).replace('"', r"\"")


def _word(path: object) -> str:
    """*path* as one word of our `ProxyCommand`. `ssh` counts the quotes on that line
    before a shell does, and skips one after a backslash, so that stands outside."""
    return shlex.quote(str(path)).replace("\\", r"'\\'").replace("%", "%%")


def _token_hash(host: str, port: int, user: str) -> str:
    """OpenSSH's `%C` hash without a jump host: `SHA1(%l%h%p%r)`."""
    # Review: "`%l` has the domain, `gethostname()` may not". `ssh` takes `%l` from
    # `gethostname()` too: same hash with a domain set, on 8.4, 9.2, 9.6 and 10.0.
    raw = f"{socket.gethostname()}{host}{port}{user}".encode()
    return hashlib.sha1(raw).hexdigest()


def _fits_socket(directory: Path) -> bool:
    """True when a `%C.agent` path under *directory* fits in `sun_path`."""
    return len(str(directory / f"{'0' * 40}.agent").encode()) <= _MAX_SOCKET_BYTES


def _socket_folder(ssh_dir: Path) -> Path:
    """Use *ssh_dir* when a `%C.agent` socket fits, else a short per-user directory."""
    if _fits_socket(ssh_dir):
        return ssh_dir
    tag = hashlib.sha256(str(ssh_dir).encode()).hexdigest()[:8]
    if xdg := os.environ.get("XDG_RUNTIME_DIR"):
        candidate = Path(xdg).absolute() / f"se-ssh-{tag}"
        if _fits_socket(candidate):
            return candidate
    return Path("/tmp") / f"se-ssh-{os.getuid()}-{tag}"


def _active_config_home() -> Path | None:
    """The configured `*_CONFIG_HOME` override if one is set in the environment."""
    for name in COMMAND_NAMES:
        if value := os.environ.get(f"{name.upper()}_CONFIG_HOME"):
            return Path(value).absolute()
    return None


def _ensure_private_dir(path: Path, *, strict: bool) -> None:
    """Create *path* with mode 0700 and refuse symlinks or wrong ownership."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _push.PushRefused(f"unsafe SSH directory {path}: {exc.strerror}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise _push.PushRefused(f"unsafe SSH directory {path}")
        if (info.st_mode & 0o777) != 0o700:
            if strict:
                raise _push.PushRefused(f"unsafe permissions on {path}")
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def write_config() -> Path:
    """Write our config, readable by the owner only, and return it. Not handled in its
    path: a `${` or a line break, which can stop every `ssh`."""
    program = shutil.which(sys.argv[0]) or shutil.which(COMMAND)
    if program is None:
        raise _push.PushRefused(f"cannot find the `{COMMAND}` program on PATH")
    ssh_dir = folder()
    sock_dir = _socket_folder(ssh_dir)
    path = ssh_dir / "config"
    # The full path, as a desktop app starts with a short PATH; links are kept.
    parts = [
        _word(Path(program).absolute()),
        "sandbox",
        "ssh-connect",
        "--dir",
        _word(ssh_dir),
    ]
    if sock_dir != ssh_dir:
        parts.extend(["--socket-dir", _word(sock_dir)])
    if cfg_home := _active_config_home():
        parts.extend(["--config-home", _word(cfg_home)])
    # Someone else's git link can choose the host and login name, and `ssh` runs this in
    # a shell: so no login name here, and the `Match` skips a host with a quote in it.
    parts.extend(["--port", "%p", "--", "'%h'"])
    text = _CONFIG.format(
        command=" ".join(parts),
        folder=_quoted(ssh_dir),
        socket_folder=_quoted(sock_dir),
    )
    _ensure_private_dir(ssh_dir, strict=False)
    _workflow_state.replace_file(path, text.encode())
    return path


def include(config: Path) -> tuple[Path, bool]:
    """Put our Include of *config* on top of ~/.ssh/config, keeping its link, mode and
    other bytes. Return that file and whether it changed."""
    # Review note: `ssh` reads the account's own home even when HOME differs, so
    # `setup ssh` prints the path that was written.
    path = Path.home() / ".ssh" / "config"
    try:
        target = path.resolve()
        try:
            before, mode = target.read_bytes(), target.stat().st_mode & 0o777
        except FileNotFoundError:
            before, mode = b"", 0o600
        # The first line decides, so once ours is on top the answer stays the same.
        end = b"\r\n" if before.split(b"\n", 1)[0].endswith(b"\r") else b"\n"
        block = end.join(
            [_MARK.encode(), f'Include "{_pattern(config)}"'.encode(), b""]
        )
        if before.startswith(block):
            return path, False
        # A global option above the Include would win over ours, so ours moves up.
        # Review note: an Include of another `se` folder stays below and changes
        # nothing, as `ssh` takes the first value it reads.
        content = block + before.replace(block, b"")
        _workflow_state.replace_file(target, content, mode=mode)
    except (OSError, RuntimeError) as exc:
        # Python 3.12 raises RuntimeError, not OSError, for a loop of links.
        reason = getattr(exc, "strerror", None) or exc
        raise _push.PushRefused(f"cannot write {path}: {reason}") from exc
    return path, True


def run(
    sandbox_id: str,
    command: list[str],
    *,
    join: bool = False,
    tty: bool = True,
) -> int:
    """Run `ssh` on one sandbox with our config alone, and return its exit code."""
    config = str(write_config())
    # Review note: `ssh` keeps reading options after the host and consumes `--` as
    # their end (not as a remote command), so both shell and command modes work.
    argv = ["ssh", "-F", config]
    if not tty:
        argv.append("-T")
    args = [shlex.join(command)] if join else command
    argv.extend([f"{sandbox_id}.sandbox", "--", *args])
    # Review note: only a killed `ssh` gives a negative code, and `se` still ends
    # non-zero on it (-15 becomes 241), so the code is passed on as it is.
    return subprocess.run(argv).returncode


def _load_login(config_home: Path | None) -> _push.Login:
    """Load the login from *config_home* when set and no env override is active."""
    if config_home is not None and _active_config_home() is None:
        path = config_home / _push.CONFIG_NAME
        try:
            raw = json.loads(path.read_text())
            return _push.Login(url=raw["url"], key=raw["key"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise _push.PushRefused(
                f"no login at {path}; run `{COMMAND} auth` first"
            ) from exc
    return _push.load_login()


def _run_quiet(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    start_new_session: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a helper subprocess with stdio detached so nothing corrupts SSH stdout."""
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        start_new_session=start_new_session,
        close_fds=True,
        check=False,
    )


@contextmanager
def _file_lock(path: Path, *, nonblocking: bool = False) -> Iterator[bool]:
    """Hold an exclusive flock on *path*, retrying if another holder unlinked it."""
    import fcntl

    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
    fd = -1
    try:
        while True:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, flags)
            except BlockingIOError:
                os.close(fd)
                fd = -1
                yield False
                return
            try:
                if os.fstat(fd).st_ino == os.stat(path).st_ino:
                    break
            except FileNotFoundError:
                pass
            os.close(fd)
            fd = -1
        yield True
    finally:
        if fd >= 0:
            os.close(fd)


def _agent_alive(sock: Path) -> bool:
    """True when an ssh-agent answers on *sock* (exit 0 = loaded, 1 = empty)."""
    result = _run_quiet(
        ["ssh-add", "-l"], env={**os.environ, "SSH_AUTH_SOCK": str(sock)}
    )
    return result.returncode in (0, 1)


def _valid_pid(value: Any) -> int | None:
    """Return *value* when it is a positive integer PID, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _read_meta(meta_path: Path) -> dict[str, Any] | None:
    """Read an agent metadata record as a dict, or None when missing or corrupt."""
    try:
        raw = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _prune_stale_agents(
    ssh_dir: Path, sock_dir: Path, live_ids: set[str], server_url: str
) -> None:
    """Stop managed agents whose sandbox is no longer in the live list."""
    for meta_path in ssh_dir.glob("*.json"):
        stem = meta_path.stem
        lock_path = ssh_dir / f"{stem}.lock"
        try:
            with _file_lock(lock_path, nonblocking=True) as locked:
                if not locked or not meta_path.is_file():
                    continue
                meta = _read_meta(meta_path)
                if meta is None:
                    continue
                if meta.get("url") != server_url or meta.get("sandbox_id") in live_ids:
                    continue
                sock = Path(meta["socket"])
                expected_sock = sock.name == f"{stem}.agent" and sock.parent in (
                    ssh_dir,
                    sock_dir,
                )
                if expected_sock and _agent_alive(sock):
                    pid = _valid_pid(meta.get("pid"))
                    if pid is not None:
                        with suppress(OSError):
                            os.kill(pid, signal.SIGTERM)
                    else:
                        # Review note: no portable Unix socket-to-PID lookup
                        # exists across Linux and macOS, so clear keys and
                        # drop the socket without scanning the process table.
                        _run_quiet(
                            ["ssh-add", "-D"],
                            env={**os.environ, "SSH_AUTH_SOCK": str(sock)},
                        )
                targets = [
                    *([] if not expected_sock else [sock]),
                    ssh_dir / f"{stem}.known_hosts",
                    meta_path,
                    lock_path,
                ]
                for target in targets:
                    with suppress(OSError):
                        target.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError):
            continue


def _prune_stale_key_dirs(ssh_dir: Path) -> None:
    """Remove user-owned `se-ssh-*` key folders older than one hour."""
    cutoff = time.time() - _STALE_KEY_DIR_AGE_SECONDS
    uid = os.getuid()
    for entry in ssh_dir.glob("se-ssh-*"):
        try:
            info = os.lstat(entry)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_mtime < cutoff:
            shutil.rmtree(entry, ignore_errors=True)


def _write_private_text(path: Path, text: str) -> None:
    """Create or replace *path* with mode 0600 before writing secret or cert text."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def _ensure_agent(
    sock: Path, meta_path: Path, sandbox_id: str, server_url: str
) -> None:
    """Own the agent record under lock: reuse, empty on switch, or restart fresh."""
    meta = _read_meta(meta_path)
    if _agent_alive(sock):
        same_sock = meta is not None and meta.get("socket") == str(sock)
        if (
            same_sock
            and meta is not None
            and meta.get("sandbox_id") == sandbox_id
            and meta.get("url") == server_url
        ):
            return
        cleared = _run_quiet(
            ["ssh-add", "-D"], env={**os.environ, "SSH_AUTH_SOCK": str(sock)}
        )
        if cleared.returncode != 0:
            detail = cleared.stderr.strip() or cleared.stdout.strip() or "unknown error"
            raise _push.PushRefused(f"ssh-add -D failed: {detail}")
        pid = _valid_pid(meta.get("pid")) if same_sock and meta is not None else None
        record = {
            "sandbox_id": sandbox_id,
            "pid": pid,
            "socket": str(sock),
            "url": server_url,
        }
        _workflow_state.replace_file(meta_path, json.dumps(record).encode())
        return
    meta_path.unlink(missing_ok=True)
    sock.unlink(missing_ok=True)
    started = _run_quiet(["ssh-agent", "-s", "-a", str(sock)], start_new_session=True)
    if started.returncode != 0:
        detail = started.stderr.strip() or started.stdout.strip() or "unknown error"
        raise _push.PushRefused(f"ssh-agent failed: {detail}")
    match = _PID_RE.search(started.stdout)
    pid = int(match.group(1)) if match else None
    record = {
        "sandbox_id": sandbox_id,
        "pid": pid,
        "socket": str(sock),
        "url": server_url,
    }
    _workflow_state.replace_file(meta_path, json.dumps(record).encode())


def _parse_connection(raw: Any) -> tuple[str, str, str, str]:
    """Extract and validate `(certificate, url, ticket, host_key)` from API JSON."""
    if not isinstance(raw, dict):
        raise _push.PushRefused("invalid connection response from server")
    fields: list[str] = []
    for name in ("certificate", "url", "ticket", "host_key"):
        value = raw.get(name)
        if not isinstance(value, str) or not value.strip():
            raise _push.PushRefused(f"server response missing {name}")
        fields.append(value.strip())
    certificate, url, ticket, host_key = fields
    if "\n" in host_key or "\r" in host_key:
        raise _push.PushRefused("server returned a malformed host key")
    return certificate, url, ticket, host_key


def _set_result(future: asyncio.Future[None]) -> None:
    """Resolve *future* unless it was already cancelled or finished."""
    if not future.done():
        future.set_result(None)


def _set_exception(future: asyncio.Future[None], exc: BaseException) -> None:
    """Fail *future* with *exc* unless it was already cancelled or finished."""
    if not future.done():
        future.set_exception(exc)


def _is_clean_close(exc: BaseException) -> bool:
    """True for a normal close, even if the peer drops TCP before echoing."""
    from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
    from websockets.frames import CloseCode

    if isinstance(exc, ConnectionClosedOK):
        return True
    if not isinstance(exc, ConnectionClosedError):
        return False
    normal = CloseCode.NORMAL_CLOSURE
    sent_ok = exc.sent is not None and exc.sent.code == normal
    rcvd_ok = exc.rcvd is not None and exc.rcvd.code == normal
    return (sent_ok and exc.rcvd is None) or (rcvd_ok and (exc.sent is None or sent_ok))


async def _relay_stream(ws: Any, stdin_fd: int, stdout_fd: int) -> int:
    """Copy binary frames between *ws* and *stdin_fd*/*stdout_fd*; Close ends both."""
    from websockets.exceptions import ConnectionClosed

    loop = asyncio.get_running_loop()
    in_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    in_ready = threading.Event()
    in_ready.set()
    out_queue: queue.Queue[tuple[bytes, asyncio.Future[None]] | None] = queue.Queue()
    stop = threading.Event()

    def read_stdin() -> None:
        """Read raw bytes from stdin without blocking the asyncio event loop."""
        try:
            while not stop.is_set():
                in_ready.wait()
                if stop.is_set():
                    return
                in_ready.clear()
                data = os.read(stdin_fd, _RELAY_CHUNK_BYTES)
                if not data:
                    break
                loop.call_soon_threadsafe(in_queue.put_nowait, data)
        except (OSError, RuntimeError):
            pass  # RuntimeError: the input came after the event loop had closed.
        finally:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(in_queue.put_nowait, None)

    def write_stdout() -> None:
        """Write raw bytes to stdout without blocking ping replies on the loop."""
        while (item := out_queue.get()) is not None:
            data, done = item
            try:
                view = memoryview(data)
                while view:
                    written = os.write(stdout_fd, view)
                    if written <= 0:
                        raise BrokenPipeError("short write to stdout")
                    view = view[written:]
            except BaseException as exc:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_exception, done, exc)
                return
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(_set_result, done)

    threading.Thread(target=read_stdin, daemon=True).start()
    threading.Thread(target=write_stdout, daemon=True).start()

    async def upload() -> None:
        """Forward stdin chunks as binary frames; EOF closes the WebSocket."""
        try:
            while (chunk := await in_queue.get()) is not None:
                await ws.send(chunk)
                in_ready.set()
        except ConnectionClosed:
            # Let download drain any final frames buffered ahead of Close.
            await asyncio.Future[None]()
        await ws.close()

    async def download() -> None:
        """Write incoming binary frames to stdout; reject any text frame."""
        async for message in ws:
            if not isinstance(message, bytes):
                await ws.close(1003, "binary frames only")
                raise _push.PushRefused("server sent a non-binary WebSocket frame")
            done: asyncio.Future[None] = loop.create_future()
            out_queue.put((message, done))
            await done

    tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for result in await asyncio.gather(*done, return_exceptions=True):
            if isinstance(result, BrokenPipeError):
                continue
            if isinstance(result, ConnectionClosed):
                if not _is_clean_close(result):
                    raise _push.PushRefused(f"SSH relay closed: {result}") from result
                continue
            if isinstance(result, BaseException):
                raise result
        return 0
    finally:
        stop.set()
        in_ready.set()
        out_queue.put(None)
        # A stop signal cancels the wait above and leaves both tasks running.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(Exception):
            await ws.close()


def _signals_to_handle() -> list[signal.Signals]:
    """TERM, INT and HUP, without any our caller set to be ignored, as `nohup` does."""
    found = [getattr(signal, name, None) for name in ("SIGTERM", "SIGINT", "SIGHUP")]
    return [s for s in found if s and signal.getsignal(s) != signal.SIG_IGN]


async def _open_and_relay(url: str, ticket: str, stdin_fd: int, stdout_fd: int) -> int:
    """Connect to the sandbox SSH WebSocket and relay until either side closes."""
    import websockets.asyncio.client as ws_client
    from websockets.exceptions import (
        ConnectionClosed,
        InvalidStatus,
        WebSocketException,
    )

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    installed: list[signal.Signals] = []
    for sig in _signals_to_handle():
        if task is not None:
            with suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, task.cancel)
                installed.append(sig)
    try:
        # Review note: the gateway host differs from the API host in hosted
        # runs and local tests use ws://, so the server-issued URL is used as-is.
        async with ws_client.connect(
            url,
            additional_headers={"Authorization": f"Bearer {ticket}"},
            compression=None,
            ping_interval=20,
            ping_timeout=300,
            # Match the ticket's 60 s lifetime so a slow redeem or dial won't burn it.
            open_timeout=60,
            # Gateway sends 64 KiB chunks; disable websockets' arbitrary 1 MiB cap.
            max_size=None,
            proxy=True,
        ) as ws:
            return await _relay_stream(ws, stdin_fd, stdout_fd)
    except asyncio.CancelledError:
        # Review note: `ssh` does not read this code; it ends with 255 by itself.
        return 0
    except ConnectionClosed as exc:
        if _is_clean_close(exc):
            return 0
        raise _push.PushRefused(f"SSH relay failed: {exc}") from exc
    except InvalidStatus as exc:
        if exc.response.status_code == 403:
            raise _push.PushRefused(
                "Could not reach the sandbox over SSH. Try again. (HTTP 403)"
            ) from exc
        raise _push.PushRefused(f"SSH relay failed: {exc}") from exc
    except (WebSocketException, OSError) as exc:
        raise _push.PushRefused(f"SSH relay failed: {exc}") from exc
    finally:
        for sig in installed:
            with suppress(NotImplementedError, ValueError):
                loop.remove_signal_handler(sig)


def _relay_websocket(url: str, ticket: str, stdin_fd: int, stdout_fd: int) -> int:
    """Run the async WebSocket relay on a fresh event loop."""
    return asyncio.run(_open_and_relay(url, ticket, stdin_fd, stdout_fd))


@contextmanager
def _cleanup_on_signal() -> Iterator[Callable[[], None]]:
    """Exit on a signal so keys clean up, ignoring repeat signals once begun."""
    previous: list[tuple[int, Any]] = []

    def ignore_further() -> None:
        """Ignore handled signals so key-folder cleanup finishes undisturbed."""
        for sig_num, _ in previous:
            with suppress(OSError, ValueError):
                signal.signal(sig_num, signal.SIG_IGN)

    def stop(signum: int, _frame: Any) -> None:
        """Ignore further signals and unwind so temporary key folders are removed."""
        ignore_further()
        raise SystemExit(128 + signum)

    for sig in _signals_to_handle():
        with suppress(OSError, ValueError):
            previous.append((int(sig), signal.signal(sig, stop)))
    try:
        yield ignore_further
    finally:
        for sig_num, handler in previous:
            with suppress(OSError, ValueError):
                signal.signal(sig_num, handler)


def connect(
    host: str,
    *,
    ssh_dir: Path | None = None,
    socket_dir: Path | None = None,
    config_home: Path | None = None,
    port: int = 22,
    stdin_fd: int = 0,
    stdout_fd: int = 1,
) -> int:
    """Provision an ephemeral SSH cert and agent, then relay stdio over WebSocket."""
    from ge_cli import _sandbox

    if not host.strip() or "\n" in host or "\r" in host:
        raise _push.PushRefused("invalid sandbox host")
    active_ssh_dir = (ssh_dir or folder()).absolute()
    active_sock_dir = (socket_dir or _socket_folder(active_ssh_dir)).absolute()
    _ensure_private_dir(active_ssh_dir, strict=False)
    # Before pruning, which trusts an agent that answers in this folder.
    _ensure_private_dir(active_sock_dir, strict=active_sock_dir != active_ssh_dir)
    _prune_stale_key_dirs(active_ssh_dir)
    login = _load_login(config_home)
    rows = _sandbox.request("GET", "/sandboxes", login=login)
    row = _sandbox.find(host, rows=rows)
    sandbox_id = str(row["sandbox_id"])
    _prune_stale_agents(
        active_ssh_dir,
        active_sock_dir,
        {str(item["sandbox_id"]) for item in rows},
        login.url,
    )

    key = _token_hash(host, port, "sandbox")
    lock_path = active_ssh_dir / f"{key}.lock"
    known_hosts_path = active_ssh_dir / f"{key}.known_hosts"
    meta_path = active_ssh_dir / f"{key}.json"
    agent_sock = active_sock_dir / f"{key}.agent"
    if len(str(agent_sock).encode()) > _MAX_SOCKET_BYTES:
        raise _push.PushRefused(
            f"SSH agent socket path exceeds {_MAX_SOCKET_BYTES} bytes: {agent_sock}"
        )

    with (
        _cleanup_on_signal() as begin_cleanup,
        tempfile.TemporaryDirectory(prefix="se-ssh-", dir=active_ssh_dir) as raw_tmp,
    ):
        try:
            tmp = Path(raw_tmp)
            os.chmod(tmp, 0o700)
            key_path = tmp / "id_ed25519"
            gen = _run_quiet(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)]
            )
            if gen.returncode != 0:
                detail = gen.stderr.strip() or gen.stdout.strip() or "unknown error"
                raise _push.PushRefused(f"ssh-keygen failed: {detail}")
            public_key = Path(f"{key_path}.pub").read_text().strip()
            conn = _sandbox.request(
                "POST",
                f"/sandboxes/{sandbox_id}/connections",
                login=login,
                json={"public_key": public_key},
            )
            certificate, url, ticket, host_key = _parse_connection(conn)
            _write_private_text(Path(f"{key_path}-cert.pub"), f"{certificate}\n")
            host_entry = f"[{host}]:{port}" if port != 22 else host
            with _file_lock(lock_path):
                _workflow_state.replace_file(
                    known_hosts_path, f"{host_entry} {host_key}\n".encode()
                )
                _ensure_agent(agent_sock, meta_path, sandbox_id, login.url)
                added = _run_quiet(
                    ["ssh-add", "-t", _AGENT_KEY_LIFETIME, str(key_path)],
                    env={**os.environ, "SSH_AUTH_SOCK": str(agent_sock)},
                )
                if added.returncode != 0:
                    detail = (
                        added.stderr.strip() or added.stdout.strip() or "unknown error"
                    )
                    raise _push.PushRefused(f"ssh-add failed: {detail}")
        finally:
            begin_cleanup()

    return _relay_websocket(url, ticket, stdin_fd, stdout_fd)
