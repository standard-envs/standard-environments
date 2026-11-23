"""Run an Alembic upgrade again when live traffic wins a lock: deadlock or timeout."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, event, text
from sqlalchemy.exc import OperationalError

DEADLOCK_DETECTED = "40P01"
"""SQLSTATE Postgres gives the transaction it cancels to break a deadlock."""

LOCK_NOT_AVAILABLE = "55P03"
"""SQLSTATE of a statement whose lock wait passed `lock_timeout`."""

RETRY_DELAYS_SECONDS = (5.0, 10.0, 20.0, 40.0, 60.0)
"""Pause before each next attempt; the last value repeats. 2026-11-15: 5 s pauses
behind a 30-minute reader queued site reads 30 s of every 35 s, 09:07-09:26 UTC."""

MIGRATION_LOCK_TIMEOUT_SECONDS = 2
"""How long one migration lock wait, and every read queued behind it, may last.
2026-11-15: migrate run 43697706906's 30 s waits stalled `job_submissions` reads."""


class LockLossAfterCommit(RuntimeError):
    """A lock lost (deadlock or timeout) after an `autocommit_block` committed work."""


def bound_lock_waits(connection: Connection) -> None:
    """Give a migration transaction its lock wait limit; autocommit DDL keeps none."""
    if connection.get_execution_options().get("isolation_level") != "AUTOCOMMIT":
        connection.exec_driver_sql(
            f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT_SECONDS}s'"
        )


_OLDEST_LOCK_HOLDER = text(
    """
SELECT a.pid, a.usename, a.application_name, a.client_addr, a.state,
       floor(extract(epoch FROM now() - a.xact_start))::int AS age_s,
       string_agg(DISTINCT l.relation::regclass::text, ',') AS tables
FROM pg_stat_activity a
JOIN pg_locks l ON l.pid = a.pid AND l.granted AND l.locktype = 'relation'
JOIN pg_class c ON c.oid = l.relation
WHERE a.pid <> pg_backend_pid() AND a.datname = current_database()
  AND c.relnamespace <> 'pg_catalog'::regnamespace
GROUP BY a.pid, a.usename, a.application_name, a.client_addr, a.state, a.xact_start
ORDER BY a.xact_start
LIMIT 1
"""
)


# Review note: pg_blocking_pids cannot name the winner, because Postgres has already
# cancelled the waiting statement; the line says "oldest", and its tables show whether
# it holds the migrated one. Query text is left out: it is the holder's last statement,
# not the locking one, and can carry literal values into migrate logs.
def oldest_lock_holder(connection: Connection) -> str:
    """The oldest other transaction holding a lock on a non-catalog table, and those
    tables. Seeing other users' state and client needs pg_read_all_stats."""
    row = connection.execute(_OLDEST_LOCK_HOLDER).first()
    if row is None:
        return "no other transaction holds a table lock"
    return (
        f"oldest lock holder pid={row.pid} user={row.usename} "
        f"app={row.application_name!r} client={row.client_addr} state={row.state} "
        f"age={row.age_s}s tables={row.tables}"
    )


def lost_to_live_traffic(exc: OperationalError) -> bool:
    """Whether Postgres cancelled this statement over a lock: deadlock or timeout."""
    return getattr(exc.orig, "sqlstate", None) in (
        DEADLOCK_DETECTED,
        LOCK_NOT_AVAILABLE,
    )


@contextmanager
def guard_replay_after_partial_commit(
    connection: Connection,
) -> Iterator[Callable[..., None]]:
    """Refuse replay after a partial revision commit; yield Alembic's stamp callback."""
    partial_commit = False
    pending_stamp: bool | None = None
    revision_stamped = False

    def confirm_commit(*_args: object) -> None:
        """Confirm the previous COMMIT and clear history only for a stamped revision."""
        nonlocal partial_commit, pending_stamp
        if pending_stamp is not None:
            partial_commit = not pending_stamp
            pending_stamp = None

    def note_commit(current: Connection) -> None:
        """Remember a real COMMIT until later connection activity confirms success."""
        nonlocal pending_stamp, revision_stamped
        confirm_commit()
        if current.get_execution_options().get("isolation_level") != "AUTOCOMMIT":
            pending_stamp = revision_stamped
            revision_stamped = False

    def revision_applied(**_kwargs: object) -> None:
        """Tag the next COMMIT after Alembic writes this revision's stamp."""
        nonlocal revision_stamped
        revision_stamped = True

    event.listen(connection, "commit", note_commit)
    event.listen(connection, "before_cursor_execute", confirm_commit)
    try:
        yield revision_applied
    except OperationalError as exc:
        if partial_commit and lost_to_live_traffic(exc):
            raise LockLossAfterCommit(
                "migration lost a lock to live traffic after committing part of a "
                "revision; replaying it would redo that work, so it is not retried"
            ) from exc
        raise
    finally:
        event.remove(connection, "commit", note_commit)
        event.remove(connection, "before_cursor_execute", confirm_commit)


def upgrade_until_applied(
    upgrade: Callable[[], None],
    sleep: Callable[[float], None] = time.sleep,
    holder: Callable[[], str] | None = None,
) -> None:
    """Retry a lock loss after the failed revision rolls back in full.
    `holder` names the likely winner of the failed revision's lock wait."""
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
            delay = RETRY_DELAYS_SECONDS[min(attempt, len(RETRY_DELAYS_SECONDS)) - 1]
            winner = ""
            if holder:
                try:
                    winner = f"; {holder()}"
                except Exception as lookup:  # A diagnostic never ends a retryable run.
                    winner = f"; lock holder unknown ({type(lookup).__name__})"
            print(
                f"migration attempt {attempt} lost a lock to live traffic{winner}; "
                f"retrying in {delay:g}s",
                file=sys.stderr,
            )
            attempt += 1
            sleep(delay)
