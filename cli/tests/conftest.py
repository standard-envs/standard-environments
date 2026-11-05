"""Shared fixtures for the CLI tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _private_login_folder(tmp_path, monkeypatch):
    """Point `SE_CONFIG_HOME` and `GE_CONFIG_HOME` at a temp folder, so no test reads
    or writes the real `~/.config` login, whichever name the code reads."""
    for name in ("SE_CONFIG_HOME", "GE_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "config"))
