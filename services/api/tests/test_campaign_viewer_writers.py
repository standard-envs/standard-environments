"""The campaign viewer writers upsert the board facts and the starter's answer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from ge_api.services import campaigns
from ge_api.services.campaigns import (
    contributor_ref,
    store_campaign_viewer,
    store_starter_may_end,
)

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
    # The same subject updates instead of duplicating, and merges concurrent groups.
    compiled_sql = str(statement)
    assert "ON CONFLICT" in compiled_sql
    assert "DO UPDATE" in compiled_sql
    assert "DO NOTHING" not in compiled_sql
    assert "jsonb_agg" in compiled_sql


@pytest.mark.anyio
async def test_store_starter_may_end_writes_the_starter_rule(monkeypatch) -> None:
    """The column holds `_may_end`'s answer for the starter, through the same
    function."""
    session = AsyncMock()
    monkeypatch.setattr(campaigns, "lock_campaigns", AsyncMock())
    session.get.return_value = SimpleNamespace(
        campaign_id=CAMPAIGN, started_by="alice", status="open"
    )
    with patch.object(campaigns, "_may_end", AsyncMock(return_value=False)) as may_end:
        await store_starter_may_end(session, CAMPAIGN)

    may_end.assert_awaited_once()
    starter = may_end.await_args.args[2]
    assert starter.role.value == "contributor"
    session.refresh.assert_awaited_once()
    statement = session.execute.await_args.args[0]
    values = statement.compile().params
    assert "starter_may_end" in values
    assert values["starter_may_end"] is False

    with patch.object(campaigns, "_may_end", AsyncMock(return_value=True)):
        await store_starter_may_end(session, CAMPAIGN)
    assert (
        session.execute.await_args.args[0].compile().params["starter_may_end"] is True
    )


def test_claim_writes_after_the_launch_not_before_it() -> None:
    """A claim commits before its launch, so a failed launch must leave no answer."""
    from inspect import getsource

    claim = getsource(campaigns._claim)
    assert "store_campaign_viewer" not in claim
    assert "store_starter_may_end" not in claim
    join = getsource(campaigns.join_campaign)
    assert "store_campaign_viewer" in join
    assert "store_starter_may_end" in join


async def test_cancel_run_group_rewrites_the_starter_then_the_viewer(
    monkeypatch,
) -> None:
    """A cancelled group still holds its row, so the campaign facts are rewritten."""
    from ge_api.services import run_groups

    group = SimpleNamespace(
        group_id=GROUP, campaign_id=CAMPAIGN, submitted_by="alice", benchmark_id=None
    )
    session = AsyncMock()
    session.scalar.return_value = group
    monkeypatch.setattr(run_groups, "can_read_run_group", lambda *_: True)
    monkeypatch.setattr(run_groups, "lock_campaigns", AsyncMock())
    from ge_api.services import score_projection

    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(run_groups, "request_group_cancel", AsyncMock())
    starter = AsyncMock()
    viewer = AsyncMock()
    monkeypatch.setattr(campaigns, "store_starter_may_end", starter)
    monkeypatch.setattr(campaigns, "store_campaign_viewer", viewer)
    monkeypatch.setattr(run_groups, "read_run_group", AsyncMock(return_value=object()))

    await run_groups.cancel_run_group(session, GROUP, SimpleNamespace(user_id="alice"))

    starter.assert_awaited_once_with(session, CAMPAIGN)
    viewer.assert_awaited_once_with(session, CAMPAIGN, "alice")
    assert starter.await_args is not None
    assert session.commit.await_count == 1


async def test_end_clears_the_starter_answer(monkeypatch) -> None:
    """An ended campaign never offers the starter the end control."""
    from ge_api.services import score_projection

    campaign = SimpleNamespace(
        campaign_id=CAMPAIGN,
        status="open",
        starter_may_end=True,
        ended_at=None,
        updated_at=None,
    )
    session = AsyncMock()
    session.scalars.return_value = []
    session.scalar.return_value = False
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(campaigns, "lock_campaigns", AsyncMock())

    ended = await campaigns._end(session, [campaign])

    assert ended == [campaign]
    assert campaign.starter_may_end is False
    assert campaign.status == "ended"


async def test_status_recount_uses_the_shared_starter_predicate(monkeypatch) -> None:
    """The recount's CASE asks the same rule `_alone_in` asks."""
    from unittest.mock import Mock

    from ge_api.services import campaign_cells, score_projection

    rows = Mock()
    rows.all.return_value = [(False, CAMPAIGN, "open", None)]
    session = AsyncMock()
    session.execute.side_effect = [rows, None]
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(campaign_cells, "lock_campaigns", AsyncMock())

    await campaign_cells.recount_campaigns(session, {CAMPAIGN})

    statement = session.execute.await_args_list[1].args[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "starter_may_end=CASE" in sql
    assert "campaigns.status = 'filling'" in sql
    assert "campaigns.status = 'open'" in sql
    assert "EXISTS" in sql
    assert "run_groups.submitted_by" in sql
    assert "campaign_tasks.contributor_user_id" in sql
    assert "campaign_tasks.claimed_at IS NULL" in sql
    assert "ELSE false END" in sql


async def test_store_campaign_viewer_defaults_a_participant_to_not_starter() -> None:
    """A join or cancel that omits the flag is classified from `started_by`."""
    session = AsyncMock()
    session.scalar.return_value = "bob"
    session.scalars.return_value = []
    await store_campaign_viewer(session, CAMPAIGN, "alice")

    compiled = session.execute.await_args.args[0].compile()
    assert compiled.params["is_starter"] is False
