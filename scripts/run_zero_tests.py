"""Run Zero tests against a disposable local migrated database."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DSN = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_zero_gate"


def lane_worker() -> str | None:
    """This process's `gwN` slot, or none when it is not running on a lane."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker or worker == "master":
        return None
    if re.fullmatch(r"gw\d+", worker) is None:
        raise ValueError("Zero tests require a gwN lane identity")
    return worker


def run_tests() -> None:
    """Run the npm suite in the pushed tree and remove its database."""
    worker = lane_worker()
    dsn = os.environ.get("GE_API_TEST_DATABASE_URL", DEFAULT_DSN)
    parsed = urlsplit(dsn)
    if (
        parsed.scheme not in {"postgresql", "postgresql+asyncpg", "postgresql+psycopg"}
        or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"/ge_test[a-z0-9_]*", parsed.path)
    ):
        raise ValueError("Zero tests require a local ge_test database")
    sources = [ROOT / "services" / "api" / "src"]
    sources.extend(sorted(ROOT.glob("packages/*/src")))
    sources.extend(sorted(ROOT.glob("services/*/src")))
    sys.path[:0] = [str(path) for path in sources]
    from ge_api import testing

    if not Path(testing.__file__).resolve().is_relative_to(ROOT / "services/api/src"):
        raise RuntimeError("ge_api.testing is outside the pushed tree")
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
                ["npm", "--prefix", "services/zero", "test"],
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
    run_tests()
