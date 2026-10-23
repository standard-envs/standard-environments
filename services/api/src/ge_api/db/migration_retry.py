"""Run an Alembic upgrade again when Postgres cancels it to break a deadlock."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable

from sqlalchemy.exc import OperationalError

DEADLOCK_DETECTED = "40P01"
"""SQLSTATE Postgres gives the transaction it cancels to break a deadlock."""

RETRY_DELAY_SECONDS = 5.0
"""Pause before the next attempt, so the live transaction that won can finish."""


def is_deadlock(exc: OperationalError) -> bool:
    """Whether Postgres cancelled this statement to break a deadlock."""
    return getattr(exc.orig, "sqlstate", None) == DEADLOCK_DETECTED


def upgrade_until_applied(
    upgrade: Callable[[], None], sleep: Callable[[float], None] = time.sleep
) -> None:
    """Run `upgrade`, starting it again each time it loses a deadlock to live traffic.

    A lost attempt rolls back to its last commit, as a re-dispatched Migrate would, and
    the migrate job's 60-minute timeout ends the loop (#1158 lost one on 2026-10-23).
    """
    attempt = 1
    while True:
        try:
            upgrade()
            return
        except OperationalError as exc:
            if not is_deadlock(exc):
                raise
            print(
                f"migration attempt {attempt} lost a deadlock to live traffic; "
                f"retrying in {RETRY_DELAY_SECONDS:g}s",
                file=sys.stderr,
            )
            attempt += 1
            sleep(RETRY_DELAY_SECONDS)
