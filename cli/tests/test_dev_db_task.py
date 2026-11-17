"""The `dev:db` task in `mise.toml`, run as bash runs it with `psql` and `uv` stood in."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
#: Stands in for `psql` and `uv`: logs the folder, the call and the migration URL it was
#: given, and answers the task's database check as a database that already exists.
STAND_IN = """
import os, sys
name = os.path.basename(sys.argv[0])
folder = os.path.relpath(os.getcwd(), os.environ["TASK_ROOT"])
migrate = os.environ.get("GE_MIGRATE_DATABASE_URL", "-")
with open(os.environ["RAN_LOG"], "a") as log:
    log.write("\\t".join([folder, name, *sys.argv[1:], migrate]) + "\\n")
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
            **os.environ,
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
    assert [call[:-1] for call in runs] == [
        ["services/api", "uv", "run", "python", "scripts/migrate.py"],
        [".", "uv", "run", "python", "scripts/dev_db.py", runs[0][-1]],
    ]
    migrated = runs[0][-1]
    assert migrated.startswith("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_")
    assert done.stdout.strip().splitlines()[-1] == f"GE_API_DATABASE_URL={migrated}"
