"""Starter-answer writers stay active while direct viewer upserts are retired."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import pytest

from ge_api.db.tables import Campaign
from ge_api.services import campaigns
from ge_api.services.campaign_viewers import VIEWER_SOURCES
from ge_api.services.campaigns import store_starter_may_end
from ge_core.ports.identity import Principal, Role

CAMPAIGN = UUID("11111111-1111-4111-8111-111111111111")
GROUP = UUID("22222222-2222-4222-8222-222222222222")


def test_direct_campaign_viewer_upsert_helper_is_retired() -> None:
    """Direct `store_campaign_viewer` upserts are retired in favour of the commit
    trigger registry (`VIEWER_SOURCES`)."""
    assert not hasattr(campaigns, "store_campaign_viewer")
    assert {source.table for source in VIEWER_SOURCES} == {
        "campaigns",
        "run_groups",
        "campaign_tasks",
        "users",
    }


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
    assert may_end.await_args is not None
    starter = may_end.await_args.args[2]
    assert starter.role.value == "contributor"
    session.refresh.assert_awaited_once()
    assert session.execute.await_args is not None
    statement = session.execute.await_args.args[0]
    values = statement.compile().params
    assert "starter_may_end" in values
    assert values["starter_may_end"] is False

    with patch.object(campaigns, "_may_end", AsyncMock(return_value=True)):
        await store_starter_may_end(session, CAMPAIGN)
    assert session.execute.await_args is not None
    assert (
        session.execute.await_args.args[0].compile().params["starter_may_end"] is True
    )


def test_claim_start_and_join_keep_starter_writes_without_direct_viewer_upserts() -> (
    None
):
    """`_claim` still omits starter writes while `start_campaign` and `join_campaign`
    keep `store_starter_may_end` and make no direct viewer upserts."""
    from inspect import getsource

    claim = getsource(campaigns._claim)
    assert "store_starter_may_end" not in claim
    assert "campaign_viewers" not in claim
    for fn in (campaigns.start_campaign, campaigns.join_campaign):
        source = getsource(fn)
        assert "store_starter_may_end" in source
        assert "store_campaign_viewer" not in source


async def test_cancel_run_group_rewrites_only_the_starter_answer(
    monkeypatch,
) -> None:
    """Cancelling a campaign group rewrites `starter_may_end` and leaves
    `campaign_viewers` maintenance to the commit triggers."""
    from ge_api.services import run_groups, score_projection

    group = SimpleNamespace(
        group_id=GROUP, campaign_id=CAMPAIGN, submitted_by="alice", benchmark_id=None
    )
    session = AsyncMock()
    session.scalar.return_value = group
    monkeypatch.setattr(run_groups, "can_read_run_group", lambda *_: True)
    monkeypatch.setattr(run_groups, "lock_campaigns", AsyncMock())
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(run_groups, "request_group_cancel", AsyncMock())
    starter = AsyncMock()
    monkeypatch.setattr(campaigns, "store_starter_may_end", starter)
    monkeypatch.setattr(run_groups, "read_run_group", AsyncMock(return_value=object()))

    await run_groups.cancel_run_group(
        session, GROUP, Principal(user_id="alice", role=Role.CONTRIBUTOR)
    )

    starter.assert_awaited_once_with(session, CAMPAIGN)
    assert session.execute.await_count == 0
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

    ended = await campaigns._end(session, [cast(Campaign, cast(Any, campaign))])

    assert ended == [campaign]
    assert campaign.starter_may_end is False
    assert campaign.status == "ended"


async def test_status_recount_uses_the_shared_starter_predicate(monkeypatch) -> None:
    """The recount's CASE asks the same rule `_alone_in` asks."""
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
