"""The campaign viewer writers upsert the board facts and the starter's answer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from ge_api.services import campaigns
from ge_api.services.campaigns import contributor_ref, store_campaign_viewer, store_starter_may_end

CAMPAIGN = UUID("11111111-1111-4111-8111-111111111111")
GROUP = UUID("22222222-2222-4222-8222-222222222222")


@pytest.mark.anyio
async def test_store_campaign_viewer_upserts_the_hash_groups_and_starter_flag() -> None:
    """The row REST's `_read` builds is one upsert from the run groups."""
    session = AsyncMock()
    session.scalars.return_value = [GROUP]
    await store_campaign_viewer(session, CAMPAIGN, "alice", is_starter=True)

    statement = session.execute.await_args.args[0]
    assert statement.is_insert
    compiled = statement.compile()
    assert compiled.params["campaign_id"] == CAMPAIGN
    assert compiled.params["user_id"] == "alice"
    assert compiled.params["contributor_ref"] == contributor_ref(CAMPAIGN, "alice")
    assert compiled.params["group_ids"] == [str(GROUP)]
    assert compiled.params["is_starter"] is True
    # The same subject updates instead of duplicating.
    assert "ON CONFLICT" in str(statement)


@pytest.mark.anyio
async def test_store_starter_may_end_writes_the_starter_rule() -> None:
    """The column holds `_may_end`'s answer for the starter, through the same function."""
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(
        campaign_id=CAMPAIGN, started_by="alice", status="open"
    )
    session.scalar.return_value = "contributor"
    with patch.object(campaigns, "_may_end", AsyncMock(return_value=False)) as may_end:
        await store_starter_may_end(session, CAMPAIGN)

    may_end.assert_awaited_once()
    starter = may_end.await_args.args[2]
    assert starter.role.value == "contributor"
    statement = session.execute.await_args.args[0]
    values = statement.compile().params
    assert "starter_may_end" in values
    assert values["starter_may_end"] is False


def test_start_campaign_syncs_the_starter_row_and_answer() -> None:
    """The start path writes the starter's board facts."""
    from inspect import getsource

    assert "store_campaign_viewer" in getsource(campaigns.start_campaign)
    assert "store_starter_may_end" in getsource(campaigns.start_campaign)


def test_join_campaign_syncs_the_joiner_row_and_answer() -> None:
    """The join path writes the joiner's row and the starter's answer."""
    from inspect import getsource

    assert "store_campaign_viewer" in getsource(campaigns.join_campaign)
    assert "store_starter_may_end" in getsource(campaigns.join_campaign)


def test_claim_syncs_the_claimer_row_and_answer() -> None:
    """A claim by another contributor changes both facts."""
    from inspect import getsource

    assert "store_campaign_viewer" in getsource(campaigns._claim)
    assert "store_starter_may_end" in getsource(campaigns._claim)


def test_cancel_run_group_syncs_the_viewer_row_and_answer() -> None:
    """A cancelled campaign group rewrites its viewer's facts."""
    from inspect import getsource

    from ge_api.services import run_groups

    source = getsource(run_groups.cancel_run_group)
    assert "store_campaign_viewer" in source
    assert "store_starter_may_end" in source


def test_status_recount_rewrites_the_starter_answer() -> None:
    """The fire/complete recount writes starter_may_end in the same commit."""
    from inspect import getsource

    from ge_api.services import campaign_cells

    assert "starter_may_end" in getsource(campaign_cells.recount_campaigns)
