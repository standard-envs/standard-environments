"""Dispatch the workflow hook before importing the rest of the CLI."""

from __future__ import annotations

import subprocess
import sys
from contextlib import suppress


def launch_hook(cli: str | None = None) -> None:
    """Detach the uploader for *cli* with the original hook input and no output."""
    with suppress(Exception):
        subprocess.Popen(
            [
                sys.executable,
                "-PE",
                "-m",
                "ge_cli._workflow_upload",
                *([cli] if cli else []),
            ],
            stdin=None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def main() -> None:
    """Run the fast hook path or load the ordinary CLI."""
    match sys.argv[1:]:
        case ["workflow", "hook"]:
            return launch_hook()
        case ["workflow", "hook", cli] if not cli.startswith("-"):
            return launch_hook(cli)
    from ge_cli.main import app

    app()
