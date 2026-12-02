"""The `dev:db` task in `mise.toml`, run by bash with `psql` and `uv` stood in."""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from ge_core.config import Settings

ROOT = Path(__file__).resolve().parents[2]
#: Stands in for `psql` and `uv`: logs the folder, the call and the migration URL it was
#: given, and answers the task's database check as a database that already exists.
STAND_IN = """
import os, sys
name = os.path.basename(sys.argv[0])
folder = os.path.relpath(os.getcwd(), os.environ["TASK_ROOT"])
migrate = os.environ.get("GE_MIGRATE_DATABASE_URL", "-")
label = os.environ.get("GE_ENVIRONMENT_NAME", "-")
with open(os.environ["RAN_LOG"], "a") as log:
    log.write("\\t".join([folder, name, *sys.argv[1:], migrate, label]) + "\\n")
if name == "psql" and "-tAc" in sys.argv:
    print(1)
"""


def test_dev_db_seeds_the_database_it_migrated_after_migrating_it(
    tmp_path: Path,
) -> None:
    """Review finding (2026-11-16): no test read the task, so dropping its seed, giving
    it another URL or running it before the migration would stay green."""
    task = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]["dev:db"]
    checkout, stand_ins, log = tmp_path / "checkout", tmp_path / "bin", tmp_path / "log"
    (checkout / "services" / "api").mkdir(parents=True)
    stand_ins.mkdir()
    for name in ("psql", "uv"):
        program = stand_ins / name
        program.write_text(f"#!{sys.executable}\n{STAND_IN}")
        program.chmod(0o755)

    done = subprocess.run(
        ["bash", "-c", task["run"]],
        cwd=checkout,
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if key.casefold() != "ge_environment_name"
            },
            "PATH": f"{stand_ins}{os.pathsep}{os.environ['PATH']}",
            "TASK_ROOT": str(checkout),
            "RAN_LOG": str(log),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    calls = [line.split("\t") for line in log.read_text().splitlines()]
    runs = [call for call in calls if call[1] == "uv"]
    assert [call[:-2] for call in runs] == [
        ["services/api", "uv", "run", "python", "scripts/migrate.py"],
        [".", "uv", "run", "python", "scripts/dev_db.py", runs[0][-2]],
    ]
    assert [call[-1] for call in runs] == ["-", "local"]
    migrated = runs[0][-2]
    assert migrated.startswith("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_")
    assert done.stdout.strip().splitlines()[-1] == f"GE_API_DATABASE_URL={migrated}"


@pytest.mark.parametrize(
    ("configured", "dotenv", "expected"),
    [
        (None, "", "local"),
        (None, "ge_environment_name=staging\n", None),
        (None, "GE_ENVIRONMENT_NAME=\n", None),
        ("prod", "GE_ENVIRONMENT_NAME=staging\n", "prod"),
        ("", "", ""),
    ],
)
def test_dev_launch_only_supplies_local_when_the_label_is_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    dotenv: str,
    expected: str | None,
) -> None:
    """Keep explicit environment and dotenv values, including a refused empty value."""
    monkeypatch.chdir(tmp_path)
    environment = {} if configured is None else {"GE_ENVIRONMENT_NAME": configured}
    monkeypatch.setattr(os, "environ", environment)
    (tmp_path / ".env").write_text(dotenv)
    monkeypatch.setattr(sys, "argv", ["dev_launch.py", "command", "argument"])

    execvp = Mock()
    monkeypatch.setattr(os, "execvp", execvp)
    runpy.run_path(str(ROOT / "scripts/dev_launch.py"), run_name="__main__")
    execvp.assert_called_once_with("command", ["command", "argument"])
    assert environment.get("GE_ENVIRONMENT_NAME") == expected
    if expected != "local":
        with pytest.raises(ValidationError, match="dev_header identity is local-only"):
            Settings(_env_file=tmp_path / ".env")


def test_dev_launch_preserves_a_lowercase_process_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lowercase process label is explicit and is never overwritten."""
    monkeypatch.chdir(tmp_path)
    environment = {
        "ge_environment_name": "prod",
        "GE_IDENTITY__BACKEND": "dev_header",
    }
    monkeypatch.setattr(os, "environ", environment)
    (tmp_path / ".env").write_text("")
    monkeypatch.setattr(sys, "argv", ["dev_launch.py", "command"])
    execvp = Mock()
    monkeypatch.setattr(os, "execvp", execvp)

    runpy.run_path(str(ROOT / "scripts/dev_launch.py"), run_name="__main__")

    assert environment == {
        "ge_environment_name": "prod",
        "GE_IDENTITY__BACKEND": "dev_header",
    }


@pytest.mark.parametrize(
    ("name", "entrypoint"),
    [
        (
            "dev",
            [
                "uvicorn",
                "ge_api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8001",
                "--reload",
                "--reload-dir",
                "services",
                "--reload-dir",
                "packages",
                "--reload-dir",
                "cli",
            ],
        ),
        ("worker", ["python", "-m", "ge_worker.main"]),
        ("orchestrator", ["python", "-m", "ge_orchestrator.main"]),
    ],
)
def test_dev_service_tasks_call_the_local_launcher(tmp_path, name, entrypoint):
    """Read each task through its actual Bash entry point with uv stood in."""
    task = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"][name]
    stand_in = tmp_path / "uv"
    log = tmp_path / "launch"
    stand_in.write_text('#!/bin/bash\nprintf \'%s\\n\' "$@" > "$LAUNCH_LOG"\n')
    stand_in.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", task["run"]],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "LAUNCH_LOG": str(log),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    expected = ["run", "python", "scripts/dev_launch.py", *entrypoint]
    assert log.read_text().splitlines() == expected
