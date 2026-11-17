"""The fixture every test that reads the polling parser requests."""

from __future__ import annotations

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
    run = subprocess.run

    def guarded(command, *args, **kwargs):
        """Refuse the worker launch of a test that did not request parser_setup."""
        starts_worker = isinstance(command, list) and str(javascript._WORKER) in command
        if starts_worker and "parser_setup" not in request.fixturenames:
            pytest.fail(f"{request.node.name} starts the parser without parser_setup")
        return run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded)
