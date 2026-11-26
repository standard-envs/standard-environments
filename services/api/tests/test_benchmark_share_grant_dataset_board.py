"""A benchmark grant that decides whether a custom dataset group is available to its
creator reaches the group's stored board."""

import sqlalchemy as sa
from test_analyze_board_public import _dataset, _group, _round
from test_benchmark_share_grant_owner_board import EMAIL, SetupStop, _grant, _lend
from test_dataset_reads_api import CURATOR, READER
from test_share_grant_dataset_board import _reads

from ge_api.db.tables import User
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility


async def test_a_benchmark_grant_reaches_the_creators_stored_dataset_board(
    client, session, users
):
    """A custom group is available while its creator reads every member: once an admin
    makes a member shared, a grant on a benchmark holding it stores the board and a
    revoke serves none."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    await _round(session, members)
    await session.execute(
        sa.update(User).where(User.user_id == READER).values(email=EMAIL)
    )
    await drain_score_queue(session)
    if await _reads(client, dataset, group) != (200, 200):
        raise SetupStop("the creator reads no stored board before the member is shared")
    moved = await client.patch(
        f"/tasks/{members[0].task_id}/visibility",
        json={"visibility": TaskVisibility.SHARED.value},
        headers=as_user(CURATOR),
    )
    if moved.status_code != 200:
        raise SetupStop(f"the visibility change was refused: {moved.text}")
    await drain_score_queue(session)
    if await _reads(client, dataset, group) != (404, 404):
        raise SetupStop("the shared member does not hide the group from its creator")
    lender = await _lend(session, CURATOR, members[0])
    await _grant(client, lender, CURATOR, READER, grant=True)
    await drain_score_queue(session)
    reads = await _reads(client, dataset, group)
    assert reads == (200, 200), (
        f"RED-WITNESS benchmark share grant dataset board: reads {reads}"
    )
    await _grant(client, lender, CURATOR, READER, grant=False)
    await drain_score_queue(session)
    # A 404 also reads a board still building; this asserts no stale board is served.
    assert await _reads(client, dataset, group) == (404, 404)
