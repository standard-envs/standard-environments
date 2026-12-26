"""Shared fixtures for the CLI tests."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _private_login_folder(tmp_path, monkeypatch):
    """Point `SE_CONFIG_HOME` and `GE_CONFIG_HOME` at a temp folder, so no test reads
    or writes the real `~/.config` login, whichever name the code reads."""
    for name in ("SE_CONFIG_HOME", "GE_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "config"))


@pytest.fixture(autouse=True)
def _gate_without_mise(monkeypatch):
    """Give a copied pre-push hook its interpreter, as the `pre-push` mise task does: a
    synthetic repository has no mise.toml to hand the push to."""
    # Review (pre-push), shown invalid: the hook suites skip the hand-off on purpose, as
    # they fake `uv`; `test_pre_push_mise_task.py` runs it with the real hook and mise.
    monkeypatch.setenv("GE_PRE_PUSH_PYTHON", sys.executable)


@pytest.fixture(autouse=True)
def _clear_workflow_session_env_vars(monkeypatch):
    """Clear every CLI row's session env vars, and a shell's own workflow variables,
    so ambient shells cannot steer done."""
    from ge_cli._workflow_cli import WORKFLOW_CLIS

    for var in (
        "SE_WORKFLOW_KEY",
        "SE_WORKFLOW_URL",
        "SE_WORKFLOW_ID",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(var, raising=False)
    for row in WORKFLOW_CLIS.values():
        for var in row.session_env_vars:
            monkeypatch.delenv(var, raising=False)
