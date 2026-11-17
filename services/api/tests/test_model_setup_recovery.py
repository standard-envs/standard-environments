"""Recovery of a never-built model setup that no read marks: the score worker's
start-up backfill and its projection retry after a failure until they commit."""

import pytest
import sqlalchemy as sa
from test_leaderboard_model_lifetime import _setup

from ge_api.db import background
from ge_api.db.tables import AnalyzeModelStats
from ge_api.services import score_projection
from ge_api.services.leaderboard_model_refresh import backfill_model_setups
from ge_api.testing import worker_sessions


async def test_a_failed_backfill_tries_again_on_its_own(session, users, monkeypatch):
    """No read marks a never-built setup, so a backfill that fails, as on a database
    restart, tries again after its wait and marks it."""
    _, context = await _setup(session, "benchmark")
    await session.execute(
        sa.delete(AnalyzeModelStats).where(
            AnalyzeModelStats.settings_id == context.row.id
        )
    )
    context.row.computed_at = None
    await session.flush()
    sessions, opened = worker_sessions(session), []

    def restarting():
        """The first session fails to open, as while the database restarts."""
        opened.append(1)
        if len(opened) == 1:
            raise ConnectionError("database restarting")
        return sessions()

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    assert await backfill_model_setups(restarting) == 0
    await background.drain_beside()
    await session.refresh(context.row)
    assert (len(opened), context.row.dirty) == (2, True)


async def test_a_start_up_projection_failing_early_still_backfills_setups(
    session, users, monkeypatch
):
    """A start-up step before the setup backfill fails, as on a database restart; the
    whole projection runs again after its wait and marks the never-built setup."""
    _, context = await _setup(session, "benchmark")
    await session.execute(
        sa.delete(AnalyzeModelStats).where(
            AnalyzeModelStats.settings_id == context.row.id
        )
    )
    context.row.computed_at = None
    await session.flush()
    real, calls = score_projection.backfill_stored_inputs, []

    async def restarting(sessions):
        """The first backfill fails, as while the database restarts."""
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("database restarting")
        return await real(sessions)

    monkeypatch.setattr(score_projection, "backfill_stored_inputs", restarting)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    with pytest.raises(ConnectionError):
        await score_projection.project_queued(worker_sessions(session))
    await background.drain_beside()
    await session.refresh(context.row)
    assert (len(calls), context.row.dirty) == (2, True)
