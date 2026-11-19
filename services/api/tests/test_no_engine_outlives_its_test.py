"""A finished test leaves no engine behind, so a long suite's memory stays flat."""

import asyncio
import gc
import importlib
import os
import shutil
import subprocess
import sys
import threading
import weakref
from importlib import metadata
from pathlib import Path
from uuid import uuid4

import anyio.to_thread
import httpx
import pytest
import sqlalchemy as sa
from anyio import lowlevel
from anyio._backends import _asyncio as asyncio_backend
from fastapi import Depends, FastAPI
from packaging.version import Version
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api import testing
from ge_api.adapters.harbor_roster import load_native_agent_definitions
from ge_api.db import background
from ge_api.db import session as db_session
from ge_api.services import analyze_rebuild, score_drain
from ge_core.harbor import import_environment
from ge_core.harbor.import_environment import serialized_harbor_imports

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


def _finished_root_task() -> weakref.ref[asyncio.Task[int]]:
    """Run a task that used anyio's thread pool on a loop it closes; return a ref."""
    threads = set(threading.enumerate())
    loop = asyncio.new_event_loop()
    try:
        # sniffio detects asyncio from asyncio.current_task, which is set while the
        # loop runs this task, so run_sync needs no anyio.run.
        task = loop.create_task(anyio.to_thread.run_sync(int))
        loop.run_until_complete(task)
    finally:
        loop.close()
    # A worker thread holds its root task until it exits; wait for the ones it started.
    for worker in set(threading.enumerate()) - threads:
        worker.join(timeout=5)
    return weakref.ref(task)


def test_a_finished_loops_root_task_is_freed_in_its_tests_teardown() -> None:
    """A task that used anyio's thread pool is freed once its test is torn down."""
    freed = _finished_root_task()
    _tear_down()
    gc.collect()

    assert freed() is None


@pytest.mark.parametrize(
    ("module", "name"), [(lowlevel, "_run_vars"), (asyncio_backend, "_root_task")]
)
def test_the_root_task_step_fails_when_an_anyio_internal_is_gone(
    module: object, name: str
) -> None:
    """A renamed anyio internal breaks every test's teardown, never a silent no-op."""
    with pytest.MonkeyPatch.context() as patch:
        patch.delattr(module, name)

        with pytest.raises(AttributeError, match=name):
            _tear_down()


def test_the_root_task_step_goes_when_anyio_frees_the_root_task_itself() -> None:
    """Goes red once the pinned anyio is 4.15 or later, when the step is dead."""
    assert Version(metadata.version("anyio")).release[:2] < (4, 15), (
        "anyio 4.15+ frees a finished run's root task itself (anyio#1203): delete "
        "_release_anyio_root_tasks from ge_api/testing.py, this test and "
        "test_the_root_task_step_fails_when_an_anyio_internal_is_gone; keep "
        "test_a_finished_loops_root_task_is_freed_in_its_tests_teardown, which then "
        "checks anyio's own release."
    )


def _discover_from_frame(module_name: str, tmp_path: Path) -> weakref.ref[_Cycle]:
    """Import `fabric` and a chained-error module while holding a caller local."""
    held = _Cycle()
    load_native_agent_definitions()
    with serialized_harbor_imports():
        sys.path.insert(0, str(tmp_path))
        try:
            importlib.import_module(module_name)
        finally:
            sys.path.remove(str(tmp_path))
    return weakref.ref(held)


def test_a_stored_import_error_during_harbor_discovery_keeps_no_caller_frame(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Module-scoped import errors keep their causes without pinning caller frames."""
    module_name = "_ge_chained_import_error_probe"
    (tmp_path / f"{module_name}.py").write_text(
        "SAVED = None\n"
        "try:\n"
        "    try:\n"
        "        raise OSError('missing shared library')\n"
        "    except OSError as root:\n"
        "        raise ImportError('optional runtime unavailable') from root\n"
        "except ImportError as exc:\n"
        "    SAVED = exc\n"
    )
    monkeypatch.setitem(sys.modules, "nemo_fabric", None)
    monkeypatch.delitem(sys.modules, "harbor.agents.installed.fabric", raising=False)
    monkeypatch.delitem(sys.modules, module_name, raising=False)

    freed = _discover_from_frame(module_name, tmp_path)
    fabric = sys.modules["harbor.agents.installed.fabric"]
    probe = sys.modules[module_name]
    gc.collect()

    assert freed() is None
    assert fabric._FABRIC_IMPORT_ERROR is not None
    assert fabric._FABRIC_IMPORT_ERROR.__traceback__ is None
    assert probe.SAVED.__traceback__ is None
    assert probe.SAVED.__cause__.__traceback__ is None
    assert any("missing shared library" in n for n in probe.SAVED.__cause__.__notes__)


def test_harbor_import_in_except_block_keeps_caller_traceback_and_scans_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nested imports scan once and preserve an outer `except` block's traceback."""
    module_name = "_ge_except_context_probe"
    (tmp_path / f"{module_name}.py").write_text(
        "SAVED = None\ntry:\n    raise ImportError('missing optional')\n"
        "except ImportError as exc:\n    SAVED = exc\n"
    )
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    scans: list[int] = []
    real_drop = import_environment._drop_stored_import_tracebacks

    def count_scans(*args: object) -> None:
        """Record each outermost scan."""
        scans.append(1)
        real_drop(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(
        import_environment, "_drop_stored_import_tracebacks", count_scans
    )
    try:
        raise RuntimeError("caller failure")
    except RuntimeError as active:
        with serialized_harbor_imports(), serialized_harbor_imports():
            importlib.import_module(module_name)
        assert active.__traceback__ is not None
    assert len(scans) == 1
    assert sys.modules[module_name].SAVED.__context__ is None


def test_a_stored_exception_group_during_harbor_discovery_keeps_no_caller_frame(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Module-stored exception groups clear member tracebacks and free caller frames."""
    module_name = "_ge_grouped_import_error_probe"
    (tmp_path / f"{module_name}.py").write_text(
        "errors = []\n"
        "for name in ('first_optional', 'second_optional'):\n"
        "    try:\n"
        "        raise ImportError(f'missing {name}')\n"
        "    except ImportError as member:\n"
        "        errors.append(member)\n"
        "SAVED = ExceptionGroup('optional bundle', errors)\n"
    )
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))

    def load_grouped() -> weakref.ref[_Cycle]:
        """Import the grouped-error module while holding a caller local."""
        held = _Cycle()
        with serialized_harbor_imports():
            importlib.import_module(module_name)
        return weakref.ref(held)

    freed = load_grouped()
    probe = sys.modules[module_name]
    gc.collect()

    assert freed() is None
    assert probe.SAVED.__traceback__ is None
    assert all(m.__traceback__ is None for m in probe.SAVED.exceptions)
    assert all(
        any("imported at" in n for n in m.__notes__) for m in probe.SAVED.exceptions
    )


def test_harbor_import_cleanup_leaves_concurrent_thread_imports_intact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Another thread's concurrent import keeps its stored exception traceback."""
    own_name = "_ge_harbor_own_thread_probe"
    other_name = "_ge_concurrent_other_thread_probe"
    body = (
        "SAVED = None\ntry:\n    raise ImportError('missing')\n"
        "except ImportError as exc:\n    SAVED = exc\n"
    )
    (tmp_path / f"{own_name}.py").write_text(body)
    (tmp_path / f"{other_name}.py").write_text(body)
    monkeypatch.delitem(sys.modules, own_name, raising=False)
    monkeypatch.delitem(sys.modules, other_name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))

    def load_other() -> None:
        """Import an unrelated module on a second thread while Harbor holds its lock."""
        importlib.import_module(other_name)

    with serialized_harbor_imports():
        worker = threading.Thread(target=load_other)
        worker.start()
        worker.join(timeout=5)
        importlib.import_module(own_name)

    assert sys.modules[own_name].SAVED.__traceback__ is None
    assert sys.modules[other_name].SAVED.__traceback__ is not None
    assert not hasattr(sys.modules[other_name].SAVED, "__notes__")


async def _arm_start_passes(
    database_url: str,
) -> weakref.ref[sa.ext.asyncio.AsyncEngine]:
    """Point both start-pass globals at a disposed engine's sessionmaker."""
    eng = create_async_engine(database_url, poolclass=sa.pool.NullPool)
    sessions = async_sessionmaker(eng, expire_on_commit=False)
    done = asyncio.create_task(asyncio.sleep(0))
    analyze_rebuild.ask_owed_beside(sessions, done)
    score_drain.ask_waiting_beside(sessions, done)
    await background.drain_beside()
    await eng.dispose()
    return weakref.ref(eng)


async def test_start_pass_sessions_are_cleared_in_teardown_so_no_engine_stays_alive(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teardown drops start-pass sessionmakers without wiping an active `_starter`."""

    async def keep_starter(_kind: str, _owner_id: object, _done: bool) -> None:
        """Stand in for a starter owned by a wider fixture."""

    monkeypatch.setattr(analyze_rebuild, "_starter", keep_starter)
    gc.disable()
    try:
        _tear_down()
        freed = await _arm_start_passes(migrated_database)
        assert freed() is not None

        _tear_down()

        assert analyze_rebuild._starter is keep_starter
        assert analyze_rebuild._sessions is None
        assert score_drain._sessions is None
        assert freed() is None
    finally:
        gc.enable()


async def test_process_engine_sessionmakers_survive_teardown_while_test_ones_clear(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sessionmakers bound to `db.session._engine` stay wired across test teardown."""
    process_eng = create_async_engine(migrated_database, poolclass=sa.pool.NullPool)
    test_eng = create_async_engine(migrated_database, poolclass=sa.pool.NullPool)
    try:
        process_sessions = async_sessionmaker(process_eng, expire_on_commit=False)
        test_sessions = async_sessionmaker(test_eng, expire_on_commit=False)
        monkeypatch.setattr(db_session, "_engine", process_eng)
        monkeypatch.setattr(analyze_rebuild, "_sessions", process_sessions)
        monkeypatch.setattr(score_drain, "_sessions", test_sessions)

        _tear_down()

        assert analyze_rebuild._sessions is process_sessions
        assert score_drain._sessions is None
    finally:
        await test_eng.dispose()
        await process_eng.dispose()


def _arm_failed_start_retries(
    database_url: str,
) -> weakref.ref[sa.ext.asyncio.AsyncEngine]:
    """Fail both start passes on a per-test loop so `background._retries` holds them."""

    async def fail_rebuild(_kind: str, _owner_id: object, _done: bool) -> None:
        """Simulate Temporal down when starting an Analyze rebuild."""
        raise ConnectionError("temporal down")

    async def fail_drain() -> None:
        """Simulate Temporal down when starting a score drain."""
        raise ConnectionError("temporal down")

    async def body() -> weakref.ref[sa.ext.asyncio.AsyncEngine]:
        """Schedule both retry tasks on the test loop and dispose the test engine."""
        eng = create_async_engine(database_url, poolclass=sa.pool.NullPool)
        sessions = async_sessionmaker(eng, expire_on_commit=False)
        analyze_rebuild._starter = fail_rebuild
        analyze_rebuild._sessions = sessions
        score_drain._starter = fail_drain
        score_drain._sessions = sessions
        analyze_rebuild.start_rebuilds([("benchmark", uuid4())])
        score_drain.start_score_drain()
        for _ in range(3):
            await asyncio.sleep(0)
        assert analyze_rebuild.START_PASS in background._retries
        assert score_drain.START_PASS in background._retries
        await eng.dispose()
        return weakref.ref(eng)

    with asyncio.Runner() as runner:
        return runner.run(body())


def test_a_failed_start_pass_releases_its_retry_and_engine_in_teardown(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed start-pass retries do not retain a finished test's engine in teardown."""
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 3600.0)
    monkeypatch.setattr(analyze_rebuild, "_starter", None)
    monkeypatch.setattr(analyze_rebuild, "_sessions", None)
    monkeypatch.setattr(score_drain, "_starter", None)
    monkeypatch.setattr(score_drain, "_sessions", None)
    gc.disable()
    try:
        _tear_down()
        freed = _arm_failed_start_retries(migrated_database)

        _tear_down()

        assert freed() is None
        assert background._retries == {}
        assert background._running == set()
    finally:
        gc.enable()


@pytest.mark.parametrize("fixture_fn", [testing.engine, testing.isolated_engine])
async def test_engine_fixtures_stop_background_retries_in_teardown(
    fixture_fn: object, migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`engine` and `isolated_engine` cancel pending retries on teardown."""

    async def fail_drain() -> None:
        """Simulate Temporal down so `retry_beside` waits on this loop."""
        raise ConnectionError("temporal down")

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 3600.0)
    monkeypatch.setattr(score_drain, "_starter", fail_drain)
    gen = fixture_fn.__wrapped__(migrated_database)  # type: ignore[attr-defined]
    eng = await anext(gen)
    monkeypatch.setattr(
        score_drain, "_sessions", async_sessionmaker(eng, expire_on_commit=False)
    )
    score_drain.start_score_drain()
    for _ in range(3):
        await asyncio.sleep(0)
    retry = background._retries[score_drain.START_PASS]

    with pytest.raises(StopAsyncIteration):
        await anext(gen)

    try:
        assert retry.done()
        assert score_drain.START_PASS not in background._retries
    finally:
        await background.stop_beside()
