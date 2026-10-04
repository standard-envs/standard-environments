"""Public CLI discovery and validation before durable run creation."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ge_core.plugins.skill2env._upstream import cli


@pytest.mark.parametrize(
    "invalid",
    [
        ["--model", ""],
        ["--codex-version", ""],
        ["--generation-allowed-host", "http://example.com"],
    ],
)
def test_invalid_creator_options_leave_run_retryable(tmp_path, invalid):
    """Bad settings fail clearly before a selected run directory gains queued jobs."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: csv\ndescription: CSV\n---\nProcess CSV."
    )
    run = tmp_path / "run"
    args = [
        "generate",
        "--input-root",
        str(source),
        "--out",
        str(tmp_path / "out"),
        "--run-dir",
        str(run),
        "--auth-json",
        str(tmp_path / "auth.json"),
        *invalid,
    ]
    with pytest.raises(SystemExit, match="invalid generation settings"):
        cli.main(args)
    assert not run.exists()


def test_public_module_cli_help():
    """Installed package imports expose the standalone CLI without private paths."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(cli.__file__).parents[4])
    result = subprocess.run(
        [sys.executable, "-m", "ge_core.plugins.skill2env", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "{generate,submit}" in result.stdout
