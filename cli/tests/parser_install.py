"""The fixture every test that reads the polling parser requests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts.polling_guard import javascript
from scripts.polling_parser_install import ensure_parser_installed

PACKAGE = Path(__file__).resolve().parents[2] / "scripts/polling_guard/parser"


@pytest.fixture(scope="session")
def parser_setup() -> None:
    """Install the parser for a run outside the gate; the gate has already done so."""
    ensure_parser_installed(PACKAGE)


@pytest.fixture(autouse=True)
def parser_launch_guard(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail a test that starts the parser's Node worker without parser_setup."""
    start = subprocess.Popen.__init__

    def guarded(self, args, *rest, **kwargs):
        """Refuse the worker launch of a test that did not request parser_setup."""
        argv = [args] if isinstance(args, str | bytes | os.PathLike) else args
        # Each argv part (str, bytes or path, or a whole shell string) is decoded first.
        starts_worker = any(
            str(javascript._WORKER) in os.fsdecode(part)
            for part in argv
            if isinstance(part, str | bytes | os.PathLike)
        )
        if starts_worker and "parser_setup" not in request.fixturenames:
            pytest.fail(f"{request.node.name} starts the parser without parser_setup")
        start(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)
