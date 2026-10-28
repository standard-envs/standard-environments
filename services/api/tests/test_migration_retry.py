"""A migration that loses a deadlock to live traffic is run again."""

import psycopg.errors
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from ge_api.db.migration_retry import (
    RETRY_DELAY_SECONDS,
    LockLossAfterCommit,
    replay_only_if_nothing_committed,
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
    assert sleeps == [RETRY_DELAY_SECONDS]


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
    assert sleeps == [RETRY_DELAY_SECONDS, RETRY_DELAY_SECONDS]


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
            replay_only_if_nothing_committed(connection),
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
            replay_only_if_nothing_committed(connection),
        ):
            connection.begin()
            if not sleeps:
                raise _deadlock()

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert sleeps == [RETRY_DELAY_SECONDS]


def test_a_deadlock_raised_by_the_commit_itself_is_still_retried() -> None:
    """A COMMIT that loses (a deferred constraint trigger) committed nothing."""
    engine = create_engine("sqlite://")
    sleeps: list[float] = []

    def upgrade() -> None:
        """Lose the deadlock inside the first attempt's COMMIT, then apply."""
        with (
            engine.connect() as connection,
            replay_only_if_nothing_committed(connection),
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

    assert sleeps == [RETRY_DELAY_SECONDS]
