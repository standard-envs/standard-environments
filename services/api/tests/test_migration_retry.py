"""A migration that loses a deadlock to live traffic is run again."""

import threading
import time
from uuid import uuid4

import psycopg.errors
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from ge_api.db.migration_retry import (
    MIGRATION_LOCK_TIMEOUT_SECONDS,
    RETRY_DELAYS_SECONDS,
    LockLossAfterCommit,
    bound_lock_waits,
    oldest_lock_holder,
    replay_only_from_a_stamp,
    upgrade_until_applied,
)


def _cancelled(orig: Exception) -> OperationalError:
    """The error psycopg raised through SQLAlchemy when #1158's DROP TRIGGER lost."""
    return OperationalError("DROP TRIGGER comparison_read_dirty_update", {}, orig)


def _deadlock() -> OperationalError:
    """A statement Postgres cancelled to break a deadlock (SQLSTATE 40P01)."""
    return _cancelled(psycopg.errors.DeadlockDetected("deadlock detected"))


def _lock_timeout() -> OperationalError:
    """A statement whose lock wait passed `lock_timeout` (SQLSTATE 55P03)."""
    return _cancelled(
        psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
    )


def test_an_upgrade_whose_lock_wait_times_out_runs_again() -> None:
    """A migration blocked past its lock timeout retries like a lost deadlock."""
    attempts: list[int] = []
    sleeps: list[float] = []

    def upgrade() -> None:
        """Time out waiting for a lock on the first attempt, then apply."""
        attempts.append(len(attempts) + 1)
        if len(attempts) < 2:
            raise _lock_timeout()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert attempts == [1, 2]
    assert sleeps == [RETRY_DELAYS_SECONDS[0]]


def test_a_failed_lock_holder_lookup_still_retries_the_upgrade(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The lock-holder line is diagnostic, so its own error never ends the run."""
    attempts: list[int] = []

    def upgrade() -> None:
        """Time out waiting for a lock on the first attempt, then apply."""
        attempts.append(len(attempts) + 1)
        if len(attempts) < 2:
            raise _lock_timeout()

    def holder() -> str:
        """Fail the way a lookup does when the database refuses a new connection."""
        raise _cancelled(psycopg.errors.TooManyConnections("too many clients"))

    upgrade_until_applied(upgrade, sleep=lambda _seconds: None, holder=holder)

    assert attempts == [1, 2]
    assert "; lock holder unknown (OperationalError)" in capsys.readouterr().err


def _no_retry(_seconds: float) -> None:
    """Stop the test at the first retry instead of letting a regression spin."""
    raise AssertionError("upgrade_until_applied retried an error it should not")


def test_an_upgrade_that_loses_a_deadlock_runs_again_until_it_applies() -> None:
    """Two lost deadlocks, then the third attempt applies after two pauses."""
    attempts: list[int] = []
    sleeps: list[float] = []

    def upgrade() -> None:
        """Lose a deadlock on the first two attempts, then apply."""
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise _deadlock()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert attempts == [1, 2, 3]
    assert sleeps == list(RETRY_DELAYS_SECONDS[:2])


def test_pauses_double_from_five_seconds_and_hold_at_a_minute() -> None:
    """Once the pauses level off, reads behind a long holder queue 2 s once a minute."""
    sleeps: list[float] = []

    def upgrade() -> None:
        """Lose a lock wait on the first seven attempts, then apply."""
        if len(sleeps) < 7:
            raise _lock_timeout()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert sleeps == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0]


def test_any_other_database_error_still_fails_the_migration() -> None:
    """A missing column is a real defect and fails on the first attempt."""

    def upgrade() -> None:
        """Fail the way a broken migration does."""
        raise _cancelled(psycopg.errors.UndefinedColumn('column "x" does not exist'))

    with pytest.raises(OperationalError):
        upgrade_until_applied(upgrade, sleep=_no_retry)


def test_a_deadlock_after_an_autocommit_block_is_not_replayed() -> None:
    """Work committed mid-revision would be redone by a replay, so the run fails."""
    engine = create_engine("sqlite://")

    def upgrade() -> None:
        """Commit part of the work the way `autocommit_block` does, then lose."""
        with (
            engine.connect() as connection,
            replay_only_from_a_stamp(connection),
        ):

            def lose_on_drop(
                _conn: object, _cursor: object, statement: str, *_a: object
            ) -> None:
                """Cancel the DROP TRIGGER the way Postgres did on 2026-10-23."""
                if statement.startswith("DROP TRIGGER"):
                    raise _deadlock()

            transaction = connection.begin()
            connection.execute(text("CREATE TABLE custom_benchmarks (id integer)"))
            transaction.commit()
            event.listen(connection, "before_cursor_execute", lose_on_drop)
            connection.execute(text("DROP TRIGGER comparison_read_dirty_update"))

    with pytest.raises(LockLossAfterCommit):
        upgrade_until_applied(upgrade, sleep=_no_retry)


def test_a_deadlock_before_any_commit_is_still_retried() -> None:
    """An attempt that rolled back whole stays retryable."""
    engine = create_engine("sqlite://")
    sleeps: list[float] = []

    def upgrade() -> None:
        """Lose a deadlock inside an open transaction on the first attempt only."""
        with (
            engine.connect() as connection,
            replay_only_from_a_stamp(connection),
        ):
            connection.begin()
            if not sleeps:
                raise _deadlock()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert sleeps == [RETRY_DELAYS_SECONDS[0]]


def test_a_deadlock_raised_by_the_commit_itself_is_still_retried() -> None:
    """A COMMIT that loses (a deferred constraint trigger) committed nothing."""
    engine = create_engine("sqlite://")
    sleeps: list[float] = []

    def upgrade() -> None:
        """Lose the deadlock inside the first attempt's COMMIT, then apply."""
        with (
            engine.connect() as connection,
            replay_only_from_a_stamp(connection),
        ):

            def lose_at_commit(_connection: object) -> None:
                """Fail the commit the way Postgres does when a deferred check loses."""
                raise _deadlock()

            if not sleeps:
                event.listen(connection, "commit", lose_at_commit)
            transaction = connection.begin()
            connection.execute(text("SELECT 1"))
            transaction.commit()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert sleeps == [RETRY_DELAYS_SECONDS[0]]


def test_a_lock_lost_after_a_stamped_revision_committed_is_retried() -> None:
    """A revision's stamped COMMIT covers what its autocommit block committed, so a
    later revision that loses a lock is replayed from that stamp."""
    engine = create_engine("sqlite://")
    sleeps: list[float] = []

    def upgrade() -> None:
        """Commit one revision mid-way and again with its stamp, then lose once."""
        with (
            engine.connect() as connection,
            replay_only_from_a_stamp(connection) as revision_stamped,
        ):
            if sleeps:
                return
            transaction = connection.begin()
            connection.execute(text("CREATE TABLE custom_benchmarks (id integer)"))
            transaction.commit()
            transaction = connection.begin()
            connection.execute(text("SELECT 1"))
            revision_stamped()
            transaction.commit()
            connection.begin()
            connection.execute(text("SELECT 1"))
            raise _lock_timeout()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert sleeps == [RETRY_DELAYS_SECONDS[0]]


def test_a_read_queued_behind_blocked_migration_ddl_waits_only_its_lock_limit(
    migrated_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A long reader blocks the DDL; a later reader queues behind the DDL until it
    gives up (2026-11-15: readers queued behind a 30 s wait for 19 minutes)."""
    engine = create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    table = f"lock_wait_{uuid4().hex[:12]}"
    queued, lost, released = threading.Event(), threading.Event(), threading.Event()
    attempts: list[int] = []
    sleeps: list[float] = []
    errors: list[BaseException] = []

    def note_ddl(_conn: object, _cursor: object, statement: str, *_a: object) -> None:
        """Signal the test just before the ALTER is sent to the database."""
        if statement.startswith("ALTER TABLE"):
            queued.set()

    def upgrade() -> None:
        """Add a column the way a migration does, under the migration lock limit."""
        attempts.append(len(attempts) + 1)
        with (
            engine.connect() as connection,
            replay_only_from_a_stamp(connection),
        ):
            event.listen(connection, "before_cursor_execute", note_ddl)
            with connection.begin():
                bound_lock_waits(connection)
                connection.execute(text(f"ALTER TABLE {table} ADD COLUMN c integer"))

    def wait_for_holder(delay: float) -> None:
        """Stand in for the retry pause until the test ends the long reader."""
        sleeps.append(delay)
        lost.set()
        released.wait(60)

    def lock_winner() -> str:
        """Name the likely winner over a fresh connection, as env.py does."""
        with engine.connect() as connection:
            return oldest_lock_holder(connection)

    def migrate() -> None:
        """Run the upgrade loop, keeping any error for the test thread."""
        try:
            upgrade_until_applied(upgrade, sleep=wait_for_holder, holder=lock_winner)
        except BaseException as exc:
            errors.append(exc)

    with engine.begin() as connection:
        connection.execute(text(f"CREATE TABLE {table} (id integer)"))
    holder, reader = engine.connect(), engine.connect()
    migration = threading.Thread(target=migrate)
    read_error: OperationalError | None = None
    try:
        holder.begin()
        holder.execute(text(f"SELECT * FROM {table}"))
        holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
        migration.start()
        assert queued.wait(10)
        # Review note: Postgres sends no event when a statement joins a lock queue, so
        # this is a one-shot wait (rule 11), not polling; the pg_locks count below fails
        # a slow run red instead of letting the reader pass without queueing behind DDL.
        time.sleep(0.2)
        waiting = reader.scalar(
            text(
                "SELECT count(*) FROM pg_locks "
                "WHERE relation = CAST(:t AS regclass) AND NOT granted"
            ),
            {"t": table},
        )
        reader.rollback()
        assert waiting == 1
        started = time.monotonic()
        try:
            with reader.begin():
                reader.execute(text("SET LOCAL lock_timeout = '5s'"))
                reader.execute(text(f"SELECT * FROM {table}"))
        except OperationalError as exc:
            read_error = exc
        waited = time.monotonic() - started
        assert lost.wait(60)
    finally:
        holder.rollback()
        released.set()
        if migration.ident is not None:
            migration.join(60)
        holder.close()
        reader.close()
        with engine.begin() as connection:
            columns = connection.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = :t ORDER BY column_name"
                ),
                {"t": table},
            ).all()
            connection.execute(text(f"DROP TABLE {table}"))
        engine.dispose()

    assert errors == []
    assert read_error is None
    assert waited < MIGRATION_LOCK_TIMEOUT_SECONDS + 1
    assert (attempts, sleeps[:1], columns) == (
        [1, 2],
        [RETRY_DELAYS_SECONDS[0]],
        ["c", "id"],
    )
    err = capsys.readouterr().err
    assert f"; oldest lock holder pid={holder_pid} " in err
    assert f" tables={table};" in err
    assert "SELECT" not in err
