"""Repository comparisons retain one admission through all preparation phases."""

import asyncio
from contextlib import ExitStack

import pytest
from test_plugin_runs_api import ADMIN
from test_prompt_lock_order import qa as qa  # noqa: F401
from test_prompt_lock_order import repo as repo  # noqa: F401
from test_prompt_lock_order import repository_proposal as repository_proposal
from test_prompt_lock_order import session as session

from ge_api import prompt_listing_limits as limits
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import task_qa_comparisons as comparisons
from ge_api.testing import as_user


@pytest.mark.parametrize("phase", ["approved-read", "listing", "overlays"])
@pytest.mark.parametrize("capacity", ["owner", "process"])
async def test_comparison_keeps_admission_when_other_requests_arrive(
    client,
    session,
    repository_proposal,
    monkeypatch,
    phase,
    capacity,
):
    """New arrivals cannot force a late 429 after earlier work or overlay commits."""
    _, _, conversation, proposal = repository_proposal
    route = f"/task-qa/sessions/{conversation}/proposals/{proposal}"
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    await session.commit()
    observed = []
    with ExitStack() as arrivals:

        def fill():
            """Use the actual registry to admit arrivals into all remaining capacity."""
            observed.append(limits._listings_in_flight.get(ADMIN, 0))
            while (
                limits._listings_in_flight.get(ADMIN, 0) < limits.MAX_LISTINGS_PER_USER
                if capacity == "owner"
                else sum(limits._listings_in_flight.values())
                < limits.MAX_LISTINGS_PER_PROCESS
            ):
                arrivals.enter_context(
                    limits.listing_slot(
                        ADMIN
                        if capacity == "owner"
                        else f"arrival-{sum(limits._listings_in_flight.values())}"
                    )
                )

        original = (
            comparisons._prepared_prompt_bytes
            if phase == "approved-read"
            else (
                workspace.list_prepared_prompts
                if phase == "listing"
                else workspace.build_overlays
            )
        )

        async def phase_finished(*args, **kwargs):
            """Finish the real phase before admitting independent competing work."""
            result = await original(*args, **kwargs)
            if not observed:
                fill()
            return result

        monkeypatch.setattr(
            comparisons if phase == "approved-read" else workspace,
            "_prepared_prompt_bytes"
            if phase == "approved-read"
            else ("list_prepared_prompts" if phase == "listing" else "build_overlays"),
            phase_finished,
        )
        result = await client.post(route + "/experiment", headers=as_user(ADMIN))
        assert result.status_code == 200, result.text
        assert observed == [1]
        assert (
            result.json()["edited_overlay_id"] != result.json()["committed_overlay_id"]
        )
        fill()
        replay = await client.post(route + "/experiment", headers=as_user(ADMIN))
        assert replay.status_code == 200 and replay.json() == result.json()
    assert limits._listings_in_flight == {}


async def test_cancelled_comparison_drains_reused_file_preparation(
    client,
    session,
    repository_proposal,
    monkeypatch,
):
    """A canceled admitted read retains the outer slot until its child work drains."""
    _, _, conversation, proposal = repository_proposal
    route = f"/task-qa/sessions/{conversation}/proposals/{proposal}"
    assert (
        await client.post(route + "/approve", headers=as_user(ADMIN))
    ).status_code == 200
    await session.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    original = workspace.instruction_location

    async def blocked(*args, **kwargs):
        """Hold the actual file preparation before returning its declaration result."""
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(workspace, "instruction_location", blocked)
    pending = asyncio.create_task(
        client.post(route + "/experiment", headers=as_user(ADMIN))
    )
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert limits._listings_in_flight == {ADMIN: 1}
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done() and limits._listings_in_flight == {ADMIN: 1}
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert limits._listings_in_flight == {}
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
