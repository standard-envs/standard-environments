"""The fixture every test that reads the polling parser requests."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.polling_parser_install import ensure_parser_installed

PACKAGE = Path(__file__).resolve().parents[2] / "scripts/polling_guard/parser"


@pytest.fixture(scope="session")
def parser_setup() -> None:
    """Install the parser for a run outside the gate; the gate has already done so."""
    ensure_parser_installed(PACKAGE)
