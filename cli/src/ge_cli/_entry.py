"""Dispatch the workflow hook before importing the rest of the CLI."""

from __future__ import annotations

import subprocess
import sys
from contextlib import suppress


def launch_hook() -> None:
    """Detach the uploader with the original hook input and no output streams."""
    with suppress(Exception):
        # STA-1208 supplies the uploader and removes this note.
        subprocess.Popen(
            [sys.executable, "-P", "-m", "ge_cli._workflow_upload"],
            stdin=None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def main() -> None:
    """Run the fast hook path or load the ordinary CLI."""
    if sys.argv[1:] == ["workflow", "hook"]:
        launch_hook()
        return
    from ge_cli.main import app

    app()
