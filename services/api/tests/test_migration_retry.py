"""A migration that loses a deadlock to live traffic is run again."""

import psycopg.errors
import pytest
from sqlalchemy.exc import OperationalError

from ge_api.db.migration_retry import RETRY_DELAY_SECONDS, upgrade_until_applied


def _cancelled(orig: Exception) -> OperationalError:
    """The error psycopg raised through SQLAlchemy when #1158's DROP TRIGGER lost."""
    return OperationalError("DROP TRIGGER comparison_read_dirty_update", {}, orig)


def test_an_upgrade_that_loses_a_deadlock_runs_again_until_it_applies() -> None:
    attempts: list[int] = []
    sleeps: list[float] = []

    def upgrade() -> None:
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise _cancelled(psycopg.errors.DeadlockDetected("deadlock detected"))

    upgrade_until_applied(upgrade, sleep=sleeps.append)

    assert attempts == [1, 2, 3]
    assert sleeps == [RETRY_DELAY_SECONDS, RETRY_DELAY_SECONDS]


def test_any_other_database_error_still_fails_the_migration() -> None:
    def upgrade() -> None:
        raise _cancelled(psycopg.errors.UndefinedColumn('column "x" does not exist'))

    with pytest.raises(OperationalError):
        upgrade_until_applied(upgrade, sleep=lambda _: None)
