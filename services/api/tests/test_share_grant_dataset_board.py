"""A task share that decides whether a custom dataset group is available to its creator
reaches the group's stored board."""

from test_analyze_board_public import _dataset, _group, _page, _round
from test_dataset_reads_api import CURATOR, READER

from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility


async def _share(client, task, *, grant):
    """Grant the group's creator a share on *task*, or revoke it, as the admin who
    published it."""
    path = f"/tasks/{task.task_id}/shares"
    if grant:
        response = await client.post(
            path, headers=as_user(CURATOR), json={"user_id": READER}
        )
        assert response.status_code == 201, response.text
    else:
        response = await client.delete(f"{path}/{READER}", headers=as_user(CURATOR))
        assert response.status_code == 204, response.text


async def _reads(client, dataset, group):
    """The creator's status reading the group's leaderboard page, then its stored
    Analyze board."""
    page = await _page(client, dataset, group, READER)
    board = await client.get(
        f"/datasets/{dataset}/analyze?group_id={group}", headers=as_user(READER)
    )
    return page.status_code, board.status_code


async def test_a_share_that_makes_a_member_readable_reaches_the_creators_stored_board(
    client, session, users
):
    """A custom group is available while its creator reads every member: once an admin
    makes a member shared, a share's grant stores its board and a revoke serves none."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    await _round(session, members)
    await drain_score_queue(session)
    assert await _reads(client, dataset, group) == (200, 200)
    moved = await client.patch(
        f"/tasks/{members[0].task_id}/visibility",
        json={"visibility": TaskVisibility.SHARED.value},
        headers=as_user(CURATOR),
    )
    assert moved.status_code == 200, moved.text
    await drain_score_queue(session)
    assert await _reads(client, dataset, group) == (404, 404)
    await _share(client, members[0], grant=True)
    await drain_score_queue(session)
    assert await _reads(client, dataset, group) == (200, 200)
    await _share(client, members[0], grant=False)
    await drain_score_queue(session)
    # Review (2026-11-26, a 404 also reads a board still building) is wording only: this
    # asserts no stale board is served, and the same read returns 200 once the DELETE
    # trigger is gone.
    assert await _reads(client, dataset, group) == (404, 404)
