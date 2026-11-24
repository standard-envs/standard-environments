"""A published benchmark's close follows its carried tile in one lock order: its
campaigns by id in one pass, then the tile."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_campaign_closed_benchmark_follow import _close, _held_by
from test_live_run_group_retry_writes import _campaign_row

from ge_api.db.tables import Campaign, CustomBenchmark

CAMPAIGN_LOCK = re.compile(
    r"^SELECT campaigns\.campaign_id FROM campaigns WHERE .* "
    r"(FOR (?:UPDATE|NO KEY UPDATE|KEY SHARE))$"
)
TILE_LOCK = re.compile(
    r"^SELECT campaign_tasks\.task_id FROM campaign_tasks WHERE .* FOR UPDATE$"
)


@contextmanager
def _statements(session) -> Iterator[list[tuple[str, tuple]]]:
    """Every statement with its parameters the test's connection runs in the block."""
    seen: list[tuple[str, tuple]] = []
    engine = session.bind.engine.sync_engine

    def record(_conn, _cursor, statement, parameters, *_rest) -> None:
        """Keep one statement, on one line, with its parameters."""
        seen.append((" ".join(statement.split()), parameters))

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


def _lock_events(seen) -> list[tuple[str, str, list[UUID]]]:
    """The campaign and tile lock statements in order, as (kind, mode, campaign ids)."""
    events = []
    for statement, parameters in seen:
        if match := CAMPAIGN_LOCK.match(statement):
            array = next(p for p in parameters if isinstance(p, list | tuple))
            events.append(("campaign", match[1], [UUID(str(i)) for i in array]))
        elif TILE_LOCK.match(statement):
            events.append(("tile", "FOR UPDATE", []))
    return events


@pytest.mark.parametrize("own_campaign", [True, False])
async def test_a_close_locks_its_campaigns_in_one_sorted_pass_before_any_tile(
    own_campaign, client, session, users, fake_catalogs
) -> None:
    """A close with a live campaign of its own locks it and the carrying one in one
    FOR UPDATE, else key-shares the carrying one; no campaign is new after a tile."""
    campaign_id, _, [holder] = await _held_by(client, session, fake_catalogs, 1)
    touched, own_id = UUID(str(campaign_id)), None
    if own_campaign:
        own = Campaign(**_campaign_row(await session.get(CustomBenchmark, holder)))
        session.add(own)
        await session.commit()
        own_id = own.campaign_id

    with _statements(session) as seen:
        await _close(client, holder, "unpublish")

    events = _lock_events(seen)
    kinds = [kind for kind, _, _ in events]
    assert "tile" in kinds, events
    first_tile = kinds.index("tile")
    before, after = events[:first_tile], events[first_tile:]
    ids = [touched] if own_id is None else [touched, own_id]
    mode = "FOR KEY SHARE" if own_id is None else "FOR UPDATE"
    assert before == [("campaign", mode, sorted(ids))]
    held = {i for _, _, locked in before for i in locked}
    assert all(set(locked) <= held for kind, _, locked in after if kind == "campaign")
