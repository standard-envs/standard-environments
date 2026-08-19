from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ge_criteria import __main__ as cli


def _channel(path: Path, secret: str) -> Path:
    path.write_text(json.dumps({"env": {"OPENAI_API_KEY": secret}, "unset": []}))
    path.chmod(0o600)
    return path


def test_judge_credentials_come_from_private_file_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-exact\nsecond=line"
    path = _channel(tmp_path / "judge.json", secret)
    observed: dict[str, str] = {}

    def fake_run(*_args: object, **_kwargs: object) -> dict[str, float]:
        observed["secret"] = os.environ["OPENAI_API_KEY"]
        return {}

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["ge-rewardkit", "tests", "--judge-env-file", str(path)],
    )

    cli.main()

    assert observed == {"secret": secret}
    assert path.exists(), "the caller-owned source file is not a one-shot staging file"


def test_legacy_judge_env_value_argument_is_rejected_without_echo(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "sk-visible-legacy-value"
    monkeypatch.setattr(
        sys,
        "argv",
        ["ge-rewardkit", "tests", "--judge-env", f"OPENAI_API_KEY={secret}"],
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--judge-env was removed" in error
    assert secret not in error


def test_supported_judge_env_file_missing_path_keeps_accurate_diagnostic(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["ge-rewardkit", "tests", "--judge-env-file"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "expected one argument" in error
    assert "was removed" not in error


def test_unrecognized_argument_never_echoes_possible_credential(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "sk-unrecognized-command-line-value-778899"
    monkeypatch.setattr(
        sys,
        "argv",
        ["ge-rewardkit", "tests", "--judgeenv", f"OPENAI_API_KEY={secret}"],
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "unrecognized arguments; use --help" in error
    assert secret not in error


def test_deletion_only_force_variable_cannot_be_set_from_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    value = "must-never-become-a-verifier-value"
    path = tmp_path / "judge.json"
    path.write_text(json.dumps({"env": {"CLAUDE_FORCE_OAUTH": value}, "unset": []}))
    path.chmod(0o600)
    monkeypatch.setattr(
        sys,
        "argv",
        ["ge-rewardkit", "tests", "--judge-env-file", str(path)],
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "CLAUDE_FORCE_OAUTH" in error
    assert value not in error


def test_judge_secret_is_absent_from_live_process_command_line(tmp_path: Path) -> None:
    secret = "sk-process-command-line-regression-123456789"
    channel = _channel(tmp_path / "judge.json", secret)
    ready = tmp_path / "ready"
    observed = tmp_path / "observed"
    child = """
import os, sys, time
from pathlib import Path
from ge_criteria import __main__ as cli
ready = Path(sys.argv[1])
channel = sys.argv[2]
observed = Path(sys.argv[3])
def fake_run(*args, **kwargs):
    observed.write_text(os.environ['OPENAI_API_KEY'])
    ready.write_text('ready')
    time.sleep(10)
    return {}
cli.run = fake_run
sys.argv = ['ge-rewardkit', 'tests', '--judge-env-file', channel]
cli.main()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", child, str(ready), str(channel), str(observed)]
    )
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if ready.exists():
                break
            process.poll()
            if process.returncode is not None:
                raise AssertionError(f"child exited early: {process.returncode}")
            time.sleep(0.02)
        assert ready.exists(), "child did not become ready before the deadline"
        try:
            command = subprocess.run(
                ["ps", "-o", "command=", "-p", str(process.pid)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except PermissionError:
            pytest.skip("sandbox forbids process-table inspection")
        assert secret not in command
        assert str(channel) in command
        assert observed.read_text() == secret
    finally:
        process.terminate()
        process.wait(timeout=5)
