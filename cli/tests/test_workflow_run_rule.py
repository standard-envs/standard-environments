"""Tests for the SessionStart run-end instruction across all five CLIs."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ge_cli import _entry, _push
from ge_cli import _workflow_state as state

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
OTHER_WORKFLOW = "87654321-4321-4321-8321-cba987654321"


def _make_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point all CLI homes and SE config under *tmp_path* with a connected project."""
    project = tmp_path / "project"
    (project / ".se").mkdir(parents=True)
    (project / ".se" / "workflow.json").write_text(
        json.dumps({"workflow_id": WORKFLOW})
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "se-config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / ".pi" / "agent"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / ".grok"))
    monkeypatch.delenv("SE_WORKFLOW_ID", raising=False)
    monkeypatch.delenv("SE_WORKFLOW_RUN", raising=False)
    monkeypatch.delenv("SE_WORKFLOW_LANE", raising=False)
    monkeypatch.delenv("SE_WORKFLOW_SEAT", raising=False)
    monkeypatch.chdir(project)
    key_file = state.key_path(WORKFLOW)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("made-up-workflow-key\n")
    _push.save_login(_push.Login(url="https://example.test/api/ge", key="login-key"))
    return project


def _payload(cli: str, tmp_path: Path, *, subagent: bool = False) -> dict[str, Any]:
    """Return a minimal valid lead or sub-agent SessionStart payload for *cli*."""
    if cli == "claude-code":
        transcript = tmp_path / ".claude" / "projects" / "proj" / "lead-1.jsonl"
        data: dict[str, Any] = {
            "hook_event_name": "SessionStart",
            "session_id": "lead-1",
            "transcript_path": str(transcript),
        }
        if subagent:
            data["agent_id"] = "child-1"
        return data
    if cli == "codex":
        owner = "child-1" if subagent else "lead-1"
        transcript = (
            tmp_path
            / ".codex"
            / "sessions"
            / f"rollout-2026-12-22T00-00-00-{owner}.jsonl"
        )
        data = {
            "hook_event_name": "SessionStart",
            "session_id": "lead-1",
            "transcript_path": str(transcript),
        }
        if subagent:
            data["agent_id"] = "child-1"
        return data
    if cli == "antigravity":
        conv = "child-1" if subagent else "lead-1"
        transcript = (
            tmp_path
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / conv
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        return {
            "hookEventName": "SessionStart",
            "conversationId": conv,
            "rootConversationId": "lead-1",
            "transcriptPath": str(transcript),
            "cwd": str(tmp_path / "project"),
        }
    if cli == "pi":
        session_file = (
            tmp_path
            / ".pi"
            / "agent"
            / "sessions"
            / "--proj--"
            / "2026-12-22_lead-1.jsonl"
        )
        return {
            "event": "session_start",
            "session_id": "lead-1",
            "session_file": str(session_file),
            "reason": "startup",
        }
    raise AssertionError(f"unexpected cli {cli}")


def _capture_spawn(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Replace subprocess.Popen for the uploader only, capturing piped stdin bytes."""
    seen: list[bytes] = []
    real_popen = subprocess.Popen

    class Pipe(io.BytesIO):
        """The uploader's stdin, saved when the hook closes it."""

        def close(self) -> None:
            """Keep what was written before the buffer goes away."""
            seen.append(self.getvalue())
            super().close()

    def fake_popen(args: list[str], **kwargs: Any) -> Any:
        """Give uploader launches a recording pipe and pass ps checks through."""
        if "ge_cli._workflow_upload" not in args:
            return real_popen(args, **kwargs)
        assert kwargs["stdin"] == subprocess.PIPE
        return SimpleNamespace(stdin=Pipe())

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return seen


def _run_hook(
    cli: str,
    raw: bytes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[str, list[bytes]]:
    """Invoke launch_hook in session-start mode with *raw* stdin and capture outputs."""
    seen = _capture_spawn(monkeypatch)
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
    )
    _entry.launch_hook(cli, session_start=True)
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out, seen


def _expected_instruction(cli: str) -> str:
    """Give the lead a command scoped to the CLI that started it."""
    return (
        "A workflow run is one piece of work. When it is finished, or the user says "
        f"to stop, run `se workflow done --cli {cli}`. Do not run it before the work "
        "is done, and do not run it after every answer. If SE_WORKFLOW_RUN is set in "
        "your shell, others share the run: do not end it unless you are asked to."
    )


@pytest.mark.parametrize("cli", ["claude-code", "codex", "antigravity", "pi"])
def test_session_start_emits_exact_json_when_connected_and_on(
    cli: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Emit each CLI's exact JSON shape with the shared run-end words on lead start."""
    _make_home(tmp_path, monkeypatch)
    raw = json.dumps(_payload(cli, tmp_path)).encode("utf-8")
    out, seen = _run_hook(cli, raw, monkeypatch, capsys)
    words = _expected_instruction(cli)
    parsed = json.loads(out)
    if cli in ("claude-code", "codex"):
        assert parsed == {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": words,
            }
        }
        assert seen == [raw]
    elif cli == "antigravity":
        assert parsed == {"injectSteps": [{"systemMessage": {"systemMessage": words}}]}
        assert seen == [raw]
    else:
        assert parsed == {
            "message": {
                "customType": "se-workflow",
                "content": words,
                "display": False,
            }
        }
        assert seen == []


@pytest.mark.parametrize("cli", ["claude-code", "codex", "antigravity", "pi"])
def test_session_start_prints_nothing_for_named_run(
    cli: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A session in a named run is shared, so never tell it to run done."""
    _make_home(tmp_path, monkeypatch)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "team-run-1")
    if cli in _entry.SHARED_SERVERS:
        monkeypatch.setattr(_entry, "_in_own_terminal", lambda server: True)
    raw = json.dumps(_payload(cli, tmp_path)).encode("utf-8")
    out, seen = _run_hook(cli, raw, monkeypatch, capsys)
    assert out == ""
    assert seen == ([] if cli == "pi" else [raw])


def test_codex_shared_daemon_drops_named_run_and_still_emits_instruction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Shared-daemon Codex ignores SE_WORKFLOW_RUN and therefore gets told."""
    _make_home(tmp_path, monkeypatch)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "other-terminal-run")
    monkeypatch.setattr(_entry, "_in_own_terminal", lambda server: None)
    raw = json.dumps(_payload("codex", tmp_path)).encode("utf-8")
    out, seen = _run_hook("codex", raw, monkeypatch, capsys)
    assert "SE_WORKFLOW_RUN" not in os.environ
    assert json.loads(out) == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": _expected_instruction("codex"),
        }
    }
    assert seen == [raw]


@pytest.mark.parametrize("cli", ["claude-code", "codex", "antigravity"])
def test_session_start_prints_nothing_for_subagent(
    cli: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sub-agent must never be told to end the lead conversation's run."""
    _make_home(tmp_path, monkeypatch)
    raw = json.dumps(_payload(cli, tmp_path, subagent=True)).encode("utf-8")
    out, seen = _run_hook(cli, raw, monkeypatch, capsys)
    assert out == ""
    assert seen == [raw]


@pytest.mark.parametrize("cli", ["claude-code", "codex", "antigravity", "pi"])
def test_session_start_prints_nothing_when_tracing_is_off(
    cli: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Project tracing switched off prints nothing while still waking the uploader."""
    project = _make_home(tmp_path, monkeypatch)
    with state.tracing_switch(project, off=True):
        pass
    raw = json.dumps(_payload(cli, tmp_path)).encode("utf-8")
    out, seen = _run_hook(cli, raw, monkeypatch, capsys)
    assert out == ""
    assert seen == ([] if cli == "pi" else [raw])


def test_session_start_prints_nothing_for_bad_payload_and_forwards_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Malformed hook input prints nothing and still reaches the detached uploader."""
    _make_home(tmp_path, monkeypatch)
    raw = b"{not-json"
    out, seen = _run_hook("claude-code", raw, monkeypatch, capsys)
    assert out == ""
    assert seen == [raw]


def test_session_start_prints_nothing_when_unconnected_or_missing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No output without a connection or key; no output for Grok."""
    project = _make_home(tmp_path, monkeypatch)
    key_file = state.key_path(WORKFLOW)
    key_file.unlink()
    raw = json.dumps(_payload("claude-code", tmp_path)).encode("utf-8")
    out, _ = _run_hook("claude-code", raw, monkeypatch, capsys)
    assert out == ""

    (project / ".se" / "workflow.json").unlink()
    key_file.write_text("made-up-workflow-key\n")
    out, _ = _run_hook("claude-code", raw, monkeypatch, capsys)
    assert out == ""

    (project / ".se" / "workflow.json").write_text(
        json.dumps({"workflow_id": WORKFLOW})
    )
    out, _ = _run_hook("grok", raw, monkeypatch, capsys)
    assert out == ""


def test_session_start_prints_nothing_when_cli_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A CLI settings file with enabled=false suppresses the session-start rule."""
    _make_home(tmp_path, monkeypatch)
    settings_file = tmp_path / ".claude" / "standardenvs.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps({"enabled": False}))
    raw = json.dumps(_payload("claude-code", tmp_path)).encode("utf-8")
    out, seen = _run_hook("claude-code", raw, monkeypatch, capsys)
    assert out == ""
    assert seen == [raw]


def test_session_start_replaces_existing_entry_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconnecting updates an older SessionStart hook to --session-start in place."""
    from ge_cli import _workflow_cli

    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    hooks_file = codex_home / "hooks.json"
    prior_command = _workflow_cli.hook_command("codex")
    hooks_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {"hooks": [{"type": "command", "command": prior_command}]}
                    ]
                }
            }
        )
    )
    _, content = _workflow_cli.WORKFLOW_CLIS["codex"].add_hooks()  # type: ignore[misc]
    saved = json.loads(content)
    assert saved["hooks"]["SessionStart"] == [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": f"{prior_command} --session-start",
                    "timeout": 5,
                }
            ]
        }
    ]


@pytest.mark.parametrize(
    ("key_for", "told"), [(WORKFLOW, True), (OTHER_WORKFLOW, False)]
)
def test_inline_key_counts_only_for_the_connected_workflow(
    key_for: str,
    told: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A CLI default's key for another workflow cannot send this project's run."""
    _make_home(tmp_path, monkeypatch)
    state.key_path(WORKFLOW).unlink()
    settings_file = tmp_path / ".claude" / "standardenvs.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(
        json.dumps({"workflow_id": key_for, "api_key": "made-up-inline-key"})
    )
    raw = json.dumps(_payload("claude-code", tmp_path)).encode("utf-8")
    out, seen = _run_hook("claude-code", raw, monkeypatch, capsys)
    assert ("se workflow done --cli claude-code" in out) is told
    assert seen == [raw]


@pytest.mark.parametrize("cli", ["claude-code", "codex", "antigravity", "pi"])
def test_a_machine_with_only_the_variables_is_told(
    cli: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The environment's key counts with no login, saved key or project file."""
    _make_home(tmp_path, monkeypatch)
    state.key_path(WORKFLOW).unlink()
    _push.config_path().unlink()
    Path(".se/workflow.json").unlink()
    monkeypatch.setattr(_entry, "_in_own_terminal", lambda server: False)
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    monkeypatch.setenv("SE_WORKFLOW_URL", "https://environment.test/api/ge")
    monkeypatch.setenv("SE_WORKFLOW_KEY", "made-up-environment-key")
    raw = json.dumps(_payload(cli, tmp_path)).encode("utf-8")
    out, _ = _run_hook(cli, raw, monkeypatch, capsys)
    assert f"se workflow done --cli {cli}" in out
    assert "made-up-environment-key" not in out


def test_antigravity_finds_the_project_named_in_the_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Antigravity runs hooks beside hooks.json, so the event names the project."""
    _make_home(tmp_path, monkeypatch)
    elsewhere = tmp_path / ".gemini" / "config"
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(elsewhere)
    raw = json.dumps(_payload("antigravity", tmp_path)).encode("utf-8")
    out, seen = _run_hook("antigravity", raw, monkeypatch, capsys)
    assert "se workflow done --cli antigravity" in out
    assert seen == [raw]


def test_pi_start_call_wakes_no_uploader_in_an_unconnected_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pi's own session_start event already woke it, whatever this call finds."""
    project = _make_home(tmp_path, monkeypatch)
    (project / ".se" / "workflow.json").unlink()
    raw = json.dumps(_payload("pi", tmp_path)).encode("utf-8")
    out, seen = _run_hook("pi", raw, monkeypatch, capsys)
    assert out == ""
    assert seen == []
