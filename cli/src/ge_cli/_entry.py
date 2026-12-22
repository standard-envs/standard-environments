"""Dispatch the workflow hook before importing the rest of the CLI."""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import suppress

#: CLIs that can run every terminal's hooks in one shared server, with the variables of
#: the terminal that started it, and the first argument that server is started with.
#: Review #4352 (5018645374): its tools run there too, so a variable only another
#: terminal has never reaches their output.
SHARED_SERVERS = {"codex": "app-server", "antigravity": "server"}
_SHELLS = frozenset({"bash", "dash", "fish", "ksh", "sh", "zsh"})


def _in_own_terminal(server: str) -> bool:
    """Whether the first caller that is not a shell has a terminal and is no *server*.
    A caller that cannot be read is not: its variables may be another session's."""
    pid, program = str(os.getppid()), "sh"
    try:
        while os.path.basename(program).lstrip("-") in _SHELLS:
            # By full path, as PATH can put a project's folder first. The wait is short
            # because Codex waits for this hook, at its exit for three seconds at most.
            found = subprocess.run(
                ["/bin/ps", "-ww", "-o", "ppid=,tty=,args=", "-p", pid],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=0.5,
                check=True,
            )
            pid, tty, program, *arguments = found.stdout.split()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    # Review, shown invalid: "a headless codex exec loses its named run". It is meant to
    # (STA-1146): a helper started from a seat's shell must not show as that seat, and
    # the guide says so. With no terminal, `ps` prints ? on Linux and ?? on macOS.
    return not tty.startswith("?") and arguments[:1] != [server]


def launch_hook(cli: str | None = None, *, wait: bool = False) -> None:
    """Detach the uploader for *cli* with the original hook input and no output."""
    with suppress(Exception):
        server = SHARED_SERVERS.get(cli or "")
        if server and not _in_own_terminal(server):
            for name in list(os.environ):
                if name.startswith("SE_WORKFLOW_"):
                    del os.environ[name]
        proc = subprocess.Popen(
            [
                sys.executable,
                "-PE",
                "-m",
                "ge_cli._workflow_upload",
                *([cli] if cli else []),
                *(["--wait"] if wait else []),
            ],
            stdin=None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if wait:
            proc.wait()


def main() -> None:
    """Run the fast hook path or load the ordinary CLI."""
    match sys.argv[1:]:
        case ["workflow", "hook"]:
            return launch_hook()
        case ["workflow", "hook", cli] if not cli.startswith("-"):
            return launch_hook(cli)
        case ["workflow", "hook", cli, "--wait"] if not cli.startswith("-"):
            return launch_hook(cli, wait=True)
    from ge_cli.main import app

    app()
