"""Run the web dev server after its `--before` command, again whenever HEAD moves.

The server's own file watcher has gone deaf after fast-forwards and served old code.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

#: The port `next dev` takes when PORT is unset.
DEFAULT_PORT = 3000
POLL_SECONDS = 2.0
#: The flag that makes this script the guard of a server's process group (see `guard`).
GUARD = "--guard"
STOP_GRACE_SECONDS = 10.0
#: Signals that arrived while a server was being stopped; None when none is.
_held: list[int] | None = None


def checkout_head(cwd: Path) -> str:
    """The commit the checkout holding *cwd* is on, or "" when git cannot say."""
    done = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def port_listeners(port: int) -> dict[int, tuple[int, str]]:
    """Processes listening on TCP *port* at any address: pid -> (group, label).
    None are known where `lsof` cannot run, so the check never blocks a start there."""
    try:
        done = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpgcn"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return {}
    found: dict[int, tuple[int, str]] = {}
    pid = group = 0
    name = ""
    for line in done.stdout.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid, group, name = int(value), 0, ""
        elif field == "g":
            group = int(value)
        elif field == "c":
            name = value
        elif field == "n" and pid:
            label = (
                found[pid][1] + f", {value}"
                if pid in found
                else f"{name} pid {pid} on {value}"
            )
            found[pid] = (group, label)
    return found


def _foreign(
    listeners: dict[int, tuple[int, str]], group: int | None
) -> dict[int, str]:
    """The listeners outside process *group*, the one our own server runs in."""
    return {pid: label for pid, (owner, label) in listeners.items() if owner != group}


def _signal_group(server: subprocess.Popen[bytes], signum: int) -> bool:
    """Send *signum* to the server's process group; False once the group is gone."""
    # Reap the leader first, or the group outlives it as a zombie.
    server.poll()
    try:
        os.killpg(server.pid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS answers EPERM while the group holds only an unreaped zombie.
        return True
    return True


def stop(server: subprocess.Popen[bytes]) -> None:
    """End the server's whole process group, so the next start finds its port free."""
    global _held
    _held = []
    try:
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        alive = _signal_group(server, signal.SIGTERM)
        while alive and time.monotonic() < deadline:
            time.sleep(0.05)
            alive = _signal_group(server, 0)
        if alive:
            _signal_group(server, signal.SIGKILL)
        server.wait()
    finally:
        held, _held = _held, None
    if held:
        raise SystemExit(128 + held[0])


def prepare(before: Sequence[str], cwd: Path) -> None:
    """Run the before command; a failure is reported and the start goes ahead."""
    step = subprocess.Popen(before, cwd=cwd, start_new_session=True)
    try:
        code = step.wait()
    finally:
        # Its own group, ended like the server's: an install leaves scripts behind.
        stop(step)
    if code:
        print(
            f"web dev: `{shlex.join(before)}` failed (exit {code}); "
            "starting with what is already installed",
            flush=True,
        )


def serve(
    command: Sequence[str],
    cwd: Path,
    *,
    before: Sequence[str] | None = None,
    head: Callable[[Path], str] = checkout_head,
    sleep: Callable[[float], None] = time.sleep,
    port: int | None = None,
    listeners: Callable[[int], dict[int, tuple[int, str]]] = port_listeners,
) -> int:
    """Run *command* until it exits on its own, starting it again when HEAD moves.

    A *port* another process already listens on is refused: two servers on one port
    reload every open tab whenever the browser's HMR socket reaches the other one."""
    warned: set[int] = set()
    while True:
        seen = head(cwd)
        if before:
            prepare(before, cwd)
        if port is not None and (taken := _foreign(listeners(port), None)):
            print(
                f"web dev: port {port} is already served by "
                f"{'; '.join(taken.values())}. Stop it or start this server with "
                "another PORT "
                "(okf/runbooks/isolated-worktree-dev-stack.md).",
                flush=True,
            )
            return 1
        # We hold the write end of the guard's stdin; it closes when we die.
        server = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), GUARD, *command],
            cwd=cwd,
            stdin=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            while server.poll() is None:
                sleep(POLL_SECONDS)
                if port is not None:
                    for pid, label in _foreign(listeners(port), server.pid).items():
                        if pid not in warned:
                            warned.add(pid)
                            print(
                                f"web dev: {label} also serves port {port}; open tabs "
                                "will reload whenever they reach the other server",
                                flush=True,
                            )
                now = head(cwd)
                # A start that could not read HEAD takes the first one it can.
                seen = seen or now
                if now and now != seen:
                    print(f"web dev: HEAD moved to {now[:9]}, restarting", flush=True)
                    break
            else:
                return server.returncode
        finally:
            stop(server)


def _end_group(child: subprocess.Popen[bytes]) -> None:
    """SIGTERM this process group, then SIGKILL what is left, this guard included."""
    os.killpg(0, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(STOP_GRACE_SECONDS)
    os.killpg(0, signal.SIGKILL)


def _end_group_at_eof(child: subprocess.Popen[bytes]) -> None:
    """End the group once the wrapper's pipe on our stdin closes, as when it dies."""
    # Raw reads: a thread parked in sys.stdin's buffered reader aborts interpreter exit.
    while os.read(0, 4096):
        pass
    _end_group(child)


def _end_group_after_exit(child: subprocess.Popen[bytes]) -> None:
    """Once the server's leader exits, end what it left holding our relay pipe."""
    child.wait()
    os.killpg(0, signal.SIGTERM)
    time.sleep(STOP_GRACE_SECONDS)
    os.killpg(0, signal.SIGKILL)


def guard(command: Sequence[str]) -> int:
    """Run *command* in this process group, relaying its output, and end the group once
    the wrapper (our stdin) or the log reader (our stdout) has gone."""
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    # Ignored only after the spawn: an ignored SIGTERM passes to the server via exec.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for watch in (_end_group_at_eof, _end_group_after_exit):
        threading.Thread(target=watch, args=(child,), daemon=True).start()
    assert child.stdout is not None
    while chunk := os.read(child.stdout.fileno(), 65536):
        try:
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            _end_group(child)
    return child.wait()


def _leave(signum: int, _frame: object) -> None:
    """Turn a signal into an exit, so the server is stopped first; one that arrives
    during a stop waits for it, since cutting the stop short orphans the server."""
    if _held is not None:
        _held.append(signum)
        return
    raise SystemExit(128 + signum)


def main(argv: Sequence[str]) -> int:
    """Serve the command given on the command line from the current folder."""
    if argv[:1] == [GUARD]:
        return guard(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", help="a command to run ahead of every start")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("no server command given")
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _leave)
    before = shlex.split(args.before) if args.before else None
    port = int(os.environ.get("PORT") or DEFAULT_PORT)
    return serve(args.command, Path.cwd(), before=before, port=port)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
