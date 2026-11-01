"""Review writes tell open pages the group moved, from application code alone."""

import sqlalchemy as sa
from test_human_reviews import OWNER, _cohort

from ge_api.db.tables import RunGroupReviewEvent
from ge_api.testing import as_user


async def _revision(session, group_id):
    """Read the current event counter, or None before the first review write."""
    return await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )


async def test_preparing_opening_and_saving_bump_the_group_event(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Each change a reader can see moves the counter; a reused mapping does not."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    headers = as_user(OWNER)
    assert await _revision(session, group_id) is None
    prepared = await client.post(path + "/prepare", headers=headers)
    assert prepared.status_code == 200, prepared.text
    assert await _revision(session, group_id) == 1
    opened = await client.post(path + "/open", headers=headers)
    assert opened.status_code == 200, opened.text
    assert await _revision(session, group_id) == 2
    reopened = await client.post(path + "/open", headers=headers)
    assert reopened.status_code == 200, reopened.text
    assert await _revision(session, group_id) == 2
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened.json()["presentation_id"],
            expected_revision=0,
            idempotency_key="skip",
            outcome="skip",
        ),
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert await _revision(session, group_id) == 3
