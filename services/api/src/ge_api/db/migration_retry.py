"""Run an Alembic upgrade again when live traffic wins a lock: deadlock or timeout."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, event
from sqlalchemy.exc import OperationalError

DEADLOCK_DETECTED = "40P01"
"""SQLSTATE Postgres gives the transaction it cancels to break a deadlock."""

LOCK_NOT_AVAILABLE = "55P03"
"""SQLSTATE of a statement whose lock wait passed `lock_timeout`."""

RETRY_DELAY_SECONDS = 5.0
"""Pause before the next attempt, so the live transaction that won can finish."""

MIGRATION_LOCK_TIMEOUT_SECONDS = 30
"""How long a migration transaction waits for one lock before it gives up.
2026-10-27: a migration held `tasks` while blocked by a leaked txn."""


class LockLossAfterCommit(RuntimeError):
    """A lock lost (deadlock or timeout) after an `autocommit_block` committed work."""


def bound_lock_waits(connection: Connection) -> None:
    """Give a migration transaction its lock wait limit; autocommit DDL keeps none."""
    if connection.get_execution_options().get("isolation_level") != "AUTOCOMMIT":
        connection.exec_driver_sql(
            f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT_SECONDS}s'"
        )


def lost_to_live_traffic(exc: OperationalError) -> bool:
    """Whether Postgres cancelled this statement over a lock: deadlock or timeout."""
    return getattr(exc.orig, "sqlstate", None) in (
        DEADLOCK_DETECTED,
        LOCK_NOT_AVAILABLE,
    )


@contextmanager
def replay_only_if_nothing_committed(connection: Connection) -> Iterator[None]:
    """Fail a lost deadlock outright once this attempt committed anything.

    Alembic stamps a revision only at its end, so a replay would redo committed work.
    """
    started: list[bool] = []
    committed: list[bool] = []

    def note_commit(_connection: Connection) -> None:
        """Note a COMMIT about to run; it fires before the database answers."""
        started.append(True)

    def confirm_commit(*_args: object) -> None:
        """A statement after the COMMIT means the COMMIT itself succeeded."""
        if started:
            committed.append(True)

    event.listen(connection, "commit", note_commit)
    event.listen(connection, "before_cursor_execute", confirm_commit)
    try:
        yield
    except OperationalError as exc:
        if committed and lost_to_live_traffic(exc):
            raise LockLossAfterCommit(
                "migration lost a lock to live traffic after committing part of a "
                "revision; replaying it would redo that work, so it is not retried"
            ) from exc
        raise
    finally:
        event.remove(connection, "commit", note_commit)
        event.remove(connection, "before_cursor_execute", confirm_commit)


def upgrade_until_applied(
    upgrade: Callable[[], None], sleep: Callable[[float], None] = time.sleep
) -> None:
    """Run `upgrade`, starting it again each time it loses a lock to live traffic.

    A lost attempt has rolled back whole; any other error fails the run as before.
    """
    attempt = 1
    # No attempt limit: a deadlock needs live traffic to collide at that moment, every
    # retry prints, the migrate job's 60-minute timeout ends a merge run, and an
    # operator stops `mise run migrate` by hand; caps need a measured reason here.
    while True:
        try:
            upgrade()
            return
        except OperationalError as exc:
            if not lost_to_live_traffic(exc):
                raise
            print(
                f"migration attempt {attempt} lost a lock to live traffic; "
                f"retrying in {RETRY_DELAY_SECONDS:g}s",
                file=sys.stderr,
            )
            attempt += 1
            sleep(RETRY_DELAY_SECONDS)
