"""138.E: a worker cannot poll against a database behind its code."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import cast

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_worker import main as worker_main
from ge_worker.control_lease import ControlLeaseHeld, ControlLeaseLost
from ge_worker.schema_gate import (
    DatabaseSchemaMismatch,
    DatabaseSchemaUnreadable,
    WorkerFailFast,
    WorkerRestartRequired,
    assert_database_schema_current,
)


async def test_worker_refuses_before_verifier_checks_or_polling(monkeypatch) -> None:
    events: list[str] = []

    async def refuse_schema(_sessionmaker) -> None:
        events.append("schema")
        raise DatabaseSchemaMismatch(("136a1b2c3d4e",))

    async def inspect_verifier(_image: str) -> None:
        events.append("verifier")

    monkeypatch.setattr(worker_main, "assert_database_schema_current", refuse_schema)
    monkeypatch.setattr(worker_main, "assert_verifier_parity", inspect_verifier)
    # Settings need a URL; the replaced schema check means nothing connects to it.
    monkeypatch.setenv(
        "GE_API_DATABASE_URL", "postgresql+asyncpg://ge:ge@localhost:1/ge"
    )

    with pytest.raises(DatabaseSchemaMismatch):
        await worker_main.run()

    assert events == ["schema"]


async def test_startup_refuses_when_the_schema_revision_cannot_be_read() -> None:
    class BrokenSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

        async def scalars(self, _statement):
            raise sa.exc.ProgrammingError(
                "SELECT version_num FROM alembic_version",
                {},
                RuntimeError("relation does not exist"),
            )

    class BrokenSessionmaker:
        def __call__(self):
            return BrokenSession()

    with pytest.raises(DatabaseSchemaUnreadable, match="ProgrammingError"):
        factory = cast(async_sessionmaker[AsyncSession], BrokenSessionmaker())
        await assert_database_schema_current(factory)


def test_entrypoint_logs_one_fail_fast_line_and_exits(monkeypatch, caplog) -> None:
    """Non-schema faults still stop instead of entering automatic recovery."""

    async def refuse() -> None:
        raise WorkerFailFast("control lease lost")

    monkeypatch.setattr(worker_main, "run", refuse)
    monkeypatch.setattr(worker_main.logger, "disabled", False)

    with (
        caplog.at_level(logging.CRITICAL, logger="ge_worker"),
        pytest.raises(SystemExit) as stopped,
    ):
        worker_main.main()

    assert stopped.value.code == 1
    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["worker refused to poll: control lease lost"]


def _wrapped(
    orig: Exception, adapted: type[Exception], *, invalidated: bool
) -> sa.exc.DBAPIError:
    """An asyncpg error as a session raises it: translated by SQLAlchemy's asyncpg
    adapter, then wrapped in its DBAPIError."""
    translated = adapted(f"{type(orig)}: {orig}")
    translated.__cause__ = orig
    return sa.exc.DBAPIError.instance(
        "SELECT 1",
        {},
        translated,
        AsyncAdapt_asyncpg_dbapi.Error,
        connection_invalidated=invalidated,
    )


def _caused_by(error: Exception, cause: Exception) -> Exception:
    """*error* raised `from` *cause*, as a library wraps a lower-level fault."""
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "fault",
    [
        RuntimeError("event loop exploded"),
        # An OSError that is no connection fault, such as a host flock.
        PermissionError(13, "Permission denied"),
        _wrapped(
            asyncpg.exceptions.UniqueViolationError("duplicate key"),
            AsyncAdapt_asyncpg_dbapi.IntegrityError,
            invalidated=False,
        ),
        # Another service's refused connection, wrapped by its client library.
        _caused_by(
            RuntimeError("harness catalog unreachable"),
            ConnectionRefusedError(111, "Connection refused"),
        ),
    ],
)
def test_entrypoint_logs_an_unexpected_crash_at_critical(
    monkeypatch, caplog, fault
) -> None:
    """A crash nobody anticipated reaches the production CRITICAL alert, then exits."""

    async def crash() -> None:
        raise fault

    monkeypatch.setattr(worker_main, "run", crash)
    monkeypatch.setattr(worker_main.logger, "disabled", False)
    monkeypatch.setattr(os, "execv", lambda *_args: pytest.fail("restarted"))

    with (
        caplog.at_level(logging.CRITICAL, logger="ge_worker"),
        pytest.raises(type(fault)),
    ):
        worker_main.main()

    [record] = caplog.records
    assert record.levelno == logging.CRITICAL
    assert record.getMessage() == f"worker crashed: {fault}"
    assert record.exc_info is not None


def test_a_settings_crash_reaches_the_alert_format(tmp_path) -> None:
    """A crash in settings, before run() logs, still carries the CRITICAL token."""
    env = {**os.environ, "GE_WORKER_POLL_INTERVAL_SECONDS": "-1"}
    completed = subprocess.run(
        [sys.executable, "-m", "ge_worker.main"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 1
    assert any(
        line.split()[2:3] == ["CRITICAL"] and "worker crashed" in line
        for line in completed.stderr.splitlines()
    ), completed.stderr[-2000:]


@pytest.mark.parametrize(
    "fault",
    [
        DatabaseSchemaMismatch(("136a1b2c3d4e",)),
        DatabaseSchemaUnreadable(RuntimeError("offline")),
        WorkerRestartRequired("stale connection schema"),
        # A dropped connection loses the lease; its old session may still hold it.
        ControlLeaseLost("control lease for 'local-djb' lost: connection closed"),
        ControlLeaseHeld("local-djb", "pid 4242 on host-a"),
        # Cloud SQL's maintenance restart (2026-12-13) refuses, then drops, connections.
        ConnectionRefusedError(111, "Connect call failed ('10.124.0.3', 3307)"),
        asyncpg.exceptions.ConnectionDoesNotExistError(
            "connection was closed in the middle of operation"
        ),
        asyncpg.exceptions.InterfaceError(
            "cannot perform operation: connection is closed"
        ),
        _wrapped(
            asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed"),
            AsyncAdapt_asyncpg_dbapi.Error,
            invalidated=True,
        ),
        # Postgres refuses connects while it stops or starts, and ends open sessions.
        asyncpg.exceptions.CannotConnectNowError(
            "the database system is shutting down"
        ),
        asyncpg.exceptions.AdminShutdownError(
            "terminating connection due to administrator command"
        ),
        _wrapped(
            asyncpg.exceptions.AdminShutdownError(
                "terminating connection due to administrator command"
            ),
            AsyncAdapt_asyncpg_dbapi.Error,
            invalidated=False,
        ),
    ],
)
def test_restartable_fault_restarts_the_interpreter_after_backoff(
    monkeypatch, fault
) -> None:
    """A schema, control-lease or database-connection fault reloads code with the
    original launch args."""
    sleeps: list[float] = []
    executions: list[tuple[str, list[str]]] = []

    async def refuse() -> None:
        """Stand in for startup or an activity that drained before raising."""
        raise fault

    def restarted(executable: str, argv: list[str]) -> None:
        """Record process replacement without replacing the test runner."""
        executions.append((executable, argv))

    monkeypatch.setenv("GE_WORKER_RESTART_ATTEMPT", "0")
    monkeypatch.setattr(worker_main, "run", refuse)
    monkeypatch.setattr(sys, "orig_argv", [sys.executable, "-m", "ge_worker.main"])
    monkeypatch.setattr("time.sleep", sleeps.append)
    monkeypatch.setattr(os, "execv", restarted)

    for _ in range(6):
        worker_main.main()

    assert sleeps == [5, 10, 20, 30, 30, 30]
    assert (
        executions == [(sys.executable, [sys.executable, "-m", "ge_worker.main"])] * 6
    )


def test_schema_backoff_can_be_interrupted_without_restart(monkeypatch) -> None:
    """An operator can stop a waiting local worker with Ctrl-C."""

    async def refuse() -> None:
        """Refuse all polling while the schema is behind."""
        raise DatabaseSchemaMismatch(("old",))

    def interrupt(_delay: float) -> None:
        """Deliver the default SIGINT behavior during backoff."""
        raise KeyboardInterrupt

    monkeypatch.setenv("GE_WORKER_RESTART_ATTEMPT", "0")
    monkeypatch.setattr(worker_main, "run", refuse)
    monkeypatch.setattr("time.sleep", interrupt)
    monkeypatch.setattr(os, "execv", lambda *_args: pytest.fail("restarted"))
    worker_main.main()


def test_sigterm_during_schema_backoff_stops_and_restores_handler(monkeypatch):
    """PID 1 needs an explicit handler to honor SIGTERM during its wait."""
    previous = signal.getsignal(signal.SIGTERM)

    async def refuse() -> None:
        """Keep the worker behind the schema gate."""
        raise DatabaseSchemaMismatch(("old",))

    def terminate(_delay: float) -> None:
        """Deliver SIGTERM only once an explicit handler makes it safe here."""
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler), "PID 1 drops the default SIGTERM action"
        handler(signal.SIGTERM, None)

    monkeypatch.setenv("GE_WORKER_RESTART_ATTEMPT", "0")
    monkeypatch.setattr(worker_main, "run", refuse)
    monkeypatch.setattr("time.sleep", terminate)
    monkeypatch.setattr(os, "execv", lambda *_args: pytest.fail("restarted"))
    worker_main.main()
    assert signal.getsignal(signal.SIGTERM) == previous


def test_schema_recovery_reexecutes_until_a_fresh_start_succeeds(
    tmp_path: Path,
) -> None:
    """Real exec preserves the PID and reloads startup after each refusal."""
    probe = tmp_path / "restart_probe.py"
    events = tmp_path / "events.txt"
    probe.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "from ge_worker import main as worker\n"
        "from ge_worker.schema_gate import DatabaseSchemaMismatch\n"
        "attempt = int(os.environ.get('GE_WORKER_RESTART_ATTEMPT', '0'))\n"
        "with Path(sys.argv[1]).open('a') as stream:\n"
        "    stream.write(f'{os.getpid()} {attempt}\\n')\n"
        "async def run():\n"
        "    if attempt < 2:\n"
        "        raise DatabaseSchemaMismatch(('old',))\n"
        "worker.run = run\n"
        "worker.time.sleep = lambda delay: None\n"
        "worker.main()\n"
    )
    env = dict(os.environ)
    env.pop("GE_WORKER_RESTART_ATTEMPT", None)
    completed = subprocess.run(
        [sys.executable, str(probe), str(events)],
        env=env,
        capture_output=True,
        text=True,
        # Three interpreter starts, so the 120 s the settings-crash probe above has.
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    rows = [line.split() for line in events.read_text().splitlines()]
    assert [attempt for _pid, attempt in rows] == ["0", "1", "2"]
    assert len({pid for pid, _attempt in rows}) == 1


async def test_a_worker_serving_a_batch_lane_builds_its_wheels_before_claiming(
    monkeypatch,
) -> None:
    """The VM installs this process's code; building it at the first launch
    would ship whatever the checkout holds by then."""
    from ge_worker import main

    built: list[str] = []
    monkeypatch.setattr(main, "process_wheels", lambda: built.append("built"))
    monkeypatch.setattr(
        main, "worker_runner_contract_digest", lambda: built.append("contract")
    )

    await main.warm_runner_code({"docker": object()})
    assert built == []
    await main.warm_runner_code({"docker": object(), "gcpbatch": object()})
    assert built == ["built", "contract"]


async def test_a_worker_that_cannot_build_its_wheels_still_starts(
    monkeypatch, caplog
) -> None:
    from ge_core.runner_code import CodeBundleUnavailable
    from ge_worker import main

    def unavailable():
        raise CodeBundleUnavailable("this worker is not running from a checkout")

    monkeypatch.setattr(main, "process_wheels", unavailable)
    monkeypatch.setattr(main, "worker_runner_contract_digest", lambda: "c" * 16)
    with caplog.at_level("ERROR"):
        await main.warm_runner_code({"gcpbatch": object()})
    assert "runner_code_unavailable" in caplog.text
