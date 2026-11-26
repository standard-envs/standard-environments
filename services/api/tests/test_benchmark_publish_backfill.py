"""The migration's one-time queue repairs an owner's board a past publish left stale."""

from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from test_benchmark_publish_owner_board import (
    _means,
    _reads,
    _regrade_in_another_benchmark,
)
from test_custom_benchmark_rounds_api import ADMIN
from test_stored_leaderboard_page import _body

from ge_api.db.tables import ScoreRefreshQueue
from ge_api.testing import build_benchmark_boards, drain_score_queue

#: The publish migration's names, read for its `QUEUE_PUBLIC` statement.
PUBLISH_MIGRATION = run_path(
    str(
        Path(__file__).parents[1]
        / "migrations/versions/20261126_benchmark_publish_marks_boards.py"
    )
)


async def test_the_backfill_rebuilds_a_board_built_before_its_publish(
    client, session, users, monkeypatch
):
    """A direct write publishes the holder as before the trigger, with no queue row;
    the drain of the backfill's queue row then rebuilds the board to the live one."""
    benchmark, holder = await _regrade_in_another_benchmark(session)
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None and _means(stored) == []
    # Not through the route, whose commit would drain the trigger's rows first.
    holder.visibility = "public"
    holder.published_at = datetime.now(UTC)
    holder.published_by = ADMIN
    await session.flush()
    await session.execute(sa.delete(ScoreRefreshQueue))
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _means(stored) == [] and _means(live) == [0.75]
    # Review finding answered (2026-11-26): this runs the QUEUE_PUBLIC text upgrade()
    # executes, as test_share_grant_owner_board.py and test_analyze_board_public.py run
    # their backfills; upgrade() is three op.execute calls, so a dropped one shows in
    # review, and a parent-revision test would be owed to those backfills too.
    await session.execute(sa.text(PUBLISH_MIGRATION["QUEUE_PUBLIC"]))
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live)
    assert stored.json()["computed_at"] is not None and _means(stored) == [0.75]
