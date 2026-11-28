"""The operator retry-state endpoint gates its trial-derived counts."""

from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    READ_SHARE,
    _benchmark,
    _group,
)
from test_group_void_rerun import _shared_job

from ge_api.testing import as_user


async def test_retry_state_requires_access_to_every_contributing_trial(
    client, session, users
) -> None:
    """A controller gets the group and no retry counts from a hidden trial."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    _, (trial,), _, _ = await _shared_job(
        session, group, tasks[0], rewards=(0.75,), voids=0
    )
    trial.owner_only = True
    await session.flush()

    detail = f"/run-groups/{group.group_id}"
    path = f"{detail}/retry-state"
    readable = await client.get(path, headers=as_user(OWNER))
    assert readable.status_code == 200, readable.text
    assert readable.json()["void_rerun_count"] == 0

    trial.submitted_by = READ_SHARE
    await session.flush()
    for viewer in (OWNER, ADMIN):
        group_read = await client.get(detail, headers=as_user(viewer))
        assert group_read.status_code == 200, group_read.text
        assert group_read.json()["trial_data_visible"] is False
        retry_state = await client.get(path, headers=as_user(viewer))
        assert retry_state.status_code == 404, retry_state.text
        assert "void_rerun_count" not in retry_state.json()
