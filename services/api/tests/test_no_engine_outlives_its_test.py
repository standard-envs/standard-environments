"""A finished test leaves no engine behind, so a long suite's memory stays flat."""

import gc
import os
import shutil
import subprocess
import sys
import weakref
from pathlib import Path

import httpx
import sqlalchemy as sa
from fastapi import Depends, FastAPI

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
    print(f"LIVE_ENGINES={live} FROZEN={gc.get_freeze_count()}")
"""


def test_three_requests_leave_no_engine_alive(tmp_path: Path) -> None:
    """FastAPI caches each test's session override; the suite empties that cache, so
    the engine can go, and freezes collection's objects, so that collect stays cheap."""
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
    assert "FROZEN=0" not in result.stdout, result.stdout


class _Cycle:
    """An object that references itself, so only the collector frees it."""

    def __init__(self) -> None:
        """Point at itself."""
        self.me = self


def _tear_down() -> None:
    """Run the autouse fixture's teardown, as pytest does after a test."""
    teardown = testing.forget_fastapi_callables.__wrapped__()
    next(teardown)
    next(teardown, None)


async def _run_fastapi() -> None:
    """Build an app whose route has a dependency and request it once, as a test does."""
    app = FastAPI()

    def dependency() -> int:
        """A value the route depends on."""
        return 1

    @app.get("/")
    async def read(value: int = Depends(dependency)) -> int:
        """The dependency's value."""
        return value

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        assert (await http.get("/")).json() == 1


async def test_a_test_that_ran_fastapi_has_its_garbage_collected_in_its_teardown() -> (
    None
):
    """An earlier test's cyclic garbage must not be finalized during the next test,
    and a test that never ran FastAPI pays for no collection."""
    gc.disable()
    try:
        _tear_down()
        ref = weakref.ref(_Cycle())
        _tear_down()
        assert ref() is not None
        await _run_fastapi()
        _tear_down()
        assert ref() is None
    finally:
        gc.enable()
