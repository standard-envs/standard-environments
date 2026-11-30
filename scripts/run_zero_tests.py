"""Run Zero tests against a disposable local migrated database."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

if __package__ != "scripts":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.local_test_database import is_local_test_database

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DSN = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_zero_gate"
#: The node suite takes the URL with its driver stripped, so any driver may name it.
SCHEMES = ("postgresql", "postgresql+asyncpg", "postgresql+psycopg")


def lane_worker() -> str | None:
    """This process's `gwN` slot, or none when it is not running on a lane."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker or worker == "master":
        return None
    if re.fullmatch(r"gw\d+", worker) is None:
        raise ValueError("Zero tests require a gwN lane identity")
    return worker


def run_tests(script: str = "test") -> None:
    """Run the npm *script* in the pushed tree and remove its database."""
    worker = lane_worker()
    dsn = os.environ.get("GE_API_TEST_DATABASE_URL", DEFAULT_DSN)
    if not is_local_test_database(dsn, SCHEMES):
        raise ValueError("Zero tests require a local ge_test database")
    sources = [ROOT / "services" / "api" / "src"]
    sources.extend(sorted(ROOT.glob("packages/*/src")))
    sources.extend(sorted(ROOT.glob("services/*/src")))
    sys.path[:0] = [str(path) for path in sources]
    from ge_api import testing

    if not Path(testing.__file__).resolve().is_relative_to(ROOT / "services/api/src"):
        raise RuntimeError("ge_api.testing is outside the pushed tree")
    # Inside a slot this names the slot's database;
    # only its uuid-named sibling is dropped.
    dsn = testing.worker_database_url(dsn, worker)
    previous = os.environ.get("GE_API_CLOUD_SQL_INSTANCE")
    os.environ["GE_API_CLOUD_SQL_INSTANCE"] = ""
    try:
        with testing.temporary_migrated_database(dsn, purpose="zero-node-gate") as url:
            env = os.environ.copy()
            env["ZERO_TEST_DATABASE_URL"] = re.sub(
                r"^postgresql\+[^:]+:", "postgresql:", url
            )
            subprocess.run(
                ["npm", "--prefix", "services/zero", "run", script],
                cwd=ROOT,
                env=env,
                check=True,
            )
    finally:
        if previous is None:
            os.environ.pop("GE_API_CLOUD_SQL_INSTANCE", None)
        else:
            os.environ["GE_API_CLOUD_SQL_INSTANCE"] = previous


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--script", default="test", help="services/zero npm script")
    run_tests(parser.parse_args().script)
