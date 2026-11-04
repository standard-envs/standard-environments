"""A finished test leaves no engine behind, so a long suite's memory stays flat."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import sqlalchemy as sa

from ge_api import testing

REPO = Path(__file__).resolve().parents[3]

REQUESTS = """
from ge_api.testing import as_user


async def test_first(client, users):
    response = await client.get("/runs", headers=as_user("dev-contributor"))
    assert response.status_code == 200


async def test_second(client, users):
    response = await client.get("/runs", headers=as_user("dev-contributor"))
    assert response.status_code == 200


async def test_third(client, users):
    response = await client.get("/runs", headers=as_user("dev-contributor"))
    assert response.status_code == 200
"""

COUNTER = """
import gc

from sqlalchemy.ext.asyncio import AsyncEngine


def pytest_sessionfinish(session):
    gc.collect()
    live = sum(isinstance(o, AsyncEngine) for o in gc.get_objects())
    print(f"LIVE_ENGINES={live}")
"""


def test_three_requests_leave_no_engine_alive(tmp_path: Path) -> None:
    """FastAPI caches every callable it classifies, each test's session override
    among them; the suite empties that cache, so the test's engine can go."""
    shutil.copy(REPO / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "tests").mkdir()
    shutil.copy(REPO / "services/api/tests/conftest.py", tmp_path / "tests")
    (tmp_path / "tests/test_requests.py").write_text(REQUESTS)
    (tmp_path / "engine_count.py").write_text(COUNTER)
    (tmp_path / "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\n")
    base = sa.engine.make_url(testing.test_database_url())
    database = base.set(database=f"{base.database}_engines")
    inherited = {"PYTEST_XDIST_WORKER", "PYTEST_ADDOPTS"}
    environment = {
        key: value for key, value in os.environ.items() if key not in inherited
    } | {
        "GE_API_TEST_DATABASE_URL": database.render_as_string(hide_password=False),
        "PYTHONPATH": str(tmp_path),
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "engine_count", "tests"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "LIVE_ENGINES=0" in result.stdout, result.stdout


def test_a_test_s_garbage_is_collected_in_its_own_teardown() -> None:
    """An earlier test's cyclic garbage must not be finalized during the next test."""
    import gc
    import weakref

    class Cycle:
        """An object that references itself, so only the collector frees it."""

        def __init__(self) -> None:
            """Point at itself."""
            self.me = self

    gc.disable()
    try:
        ref = weakref.ref(Cycle())
        teardown = testing.forget_fastapi_callables.__wrapped__()
        next(teardown)
        next(teardown, None)
        assert ref() is None
    finally:
        gc.enable()
