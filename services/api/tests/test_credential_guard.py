"""Tests for the guard that stops any test reaching a real credential source, added
after a failing credentials-import test printed a real Claude token (STA-141)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ge_api.services import credential_import
from ge_api.testing import CredentialGuard, RealCredentialRead

#: A synthetic Claude Code sign-in with the real file's shape.
SIGN_IN = json.dumps(
    {"claudeAiOauth": {"accessToken": "sk-ant-oat01-" + "A9x_Kd3" * 8}}
)


def test_the_guard_covers_the_real_claude_folder(
    credential_guard: CredentialGuard,
) -> None:
    """The real `~/.claude` is guarded with no test pointing the guard at it."""
    assert f"{Path.home() / '.claude'}{os.sep}" in credential_guard.dirs


def test_a_test_reaching_a_real_credential_source_fails_before_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """Running the guarded `security` or opening a file in a guarded folder raises
    before anything is read, and each refusal is recorded for the fixture to fail on."""
    home = tmp_path / "home"
    claude = home / ".claude" / ".credentials.json"
    platform = home / ".codex-platform" / "auth.json"
    for path, content in (
        (claude, SIGN_IN),
        (platform, json.dumps({"OPENAI_API_KEY": "sk-proj-platform-key"})),
    ):
        path.parent.mkdir(parents=True)
        path.write_text(content)
    security = tmp_path / "bin" / "security"
    security.parent.mkdir()
    security.write_text(f"#!/bin/sh\ncat '{claude}'\n")
    security.chmod(0o755)
    monkeypatch.setenv("PATH", f"{security.parent}{os.pathsep}{os.environ['PATH']}")
    folders = tuple(f"{path.parent}{os.sep}" for path in (claude, platform))
    monkeypatch.setattr(credential_guard, "dirs", folders)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude)
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", platform)

    with pytest.raises(RealCredentialRead):
        credential_import._discover_claude()
    monkeypatch.setattr(credential_import.shutil, "which", lambda name: None)
    with pytest.raises(RealCredentialRead):
        credential_import._discover_claude()
    with pytest.raises(RealCredentialRead):
        credential_import._discover_codex()

    refused = [os.path.realpath(security), str(claude), str(platform)]
    assert credential_guard.take() == refused


def test_a_file_outside_the_guarded_folders_still_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """A sibling whose name only starts like a guarded folder is not refused."""
    guarded = tmp_path / ".claude"
    sibling = tmp_path / ".claude-other" / "notes.json"
    sibling.parent.mkdir()
    sibling.write_text("{}")
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))

    assert sibling.read_text() == "{}"
    assert credential_guard.take() == []
