"""The campaign sweep logs one line per pass with how many campaigns each job touched,
so zeros in its repair counts show the event paths left it nothing to repair."""

from __future__ import annotations

import logging

from test_campaigns_api import _cells
from test_campaigns_convert_api import _convert_library

from ge_api.services.campaign_reconcile import reconcile_campaigns

SWEEP = "ge_api.services.campaign_reconcile"
ZEROS = (
    "campaign sweep restored=0 repaired=0 freed=0 refollowed=0 adopted=0"
    " recounted=0 published=0"
)


def _lines(caplog) -> list[str]:
    """The sweep's count lines, in the order they were logged."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == SWEEP and record.getMessage().startswith("campaign sweep")
    ]


async def test_a_sweep_with_nothing_to_repair_logs_zero_for_every_job(
    session, caplog
) -> None:
    """One line per pass, naming each job, reads zero when no campaign needs repair."""
    with caplog.at_level(logging.INFO, logger=SWEEP):
        await reconcile_campaigns(session)

    assert _lines(caplog) == [ZEROS]


async def test_a_sweep_logs_the_carried_tile_it_freed(
    client, session, users, fake_catalogs, caplog
) -> None:
    """A carried tile whose trial is gone is the freed job's one campaign."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    campaign_id = converted.json()["campaign_id"]
    [carried] = [
        t
        for t in await _cells(session, campaign_id)
        if t.task_id == children[0].task_id
    ]
    carried.trial_id = None
    await session.commit()

    with caplog.at_level(logging.INFO, logger=SWEEP):
        await reconcile_campaigns(session)

    assert [" freed=1 " in line for line in _lines(caplog)] == [True]
