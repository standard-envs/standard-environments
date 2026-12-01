"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from campaign_cells_support import (
    _campaign,
    _cells,
    _fresh_campaign,
    _land,
)
from campaigns_api_support import _start
from run_groups_api_support import USER

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    JobSubmission,
    LeaderboardGroup,
)
from ge_api.services import campaign_cells
from ge_api.services.dataset_groups import COMMUNITY_KEY

OTHER_DIGEST = "sha256:" + "6" * 64
EARLIER_VERSION = "0.155.0"


async def _dataset_id(session, started: dict) -> UUID:
    """The benchmark a campaign runs."""
    return await session.scalar(
        sa.select(Campaign.dataset_id).where(
            Campaign.campaign_id == UUID(started["campaign_id"])
        )
    )


async def _stray_claim(session, started: dict, *, age: timedelta) -> int:
    """A claim whose launch never bound, as a crash between the commits leaves one."""
    dataset_id = await _dataset_id(session, started)
    taken = sa.select(CampaignTask.task_id).where(
        CampaignTask.campaign_id == UUID(started["campaign_id"])
    )
    member = (
        await session.execute(
            sa.select(
                CanonicalDatasetTask.task_id,
                CanonicalDatasetTask.ordinal,
                CanonicalDatasetTask.harbor_name,
            )
            .where(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id.not_in(taken),
            )
            .order_by(CanonicalDatasetTask.ordinal)
            .limit(1)
        )
    ).one()
    session.add(
        CampaignTask(
            campaign_id=UUID(started["campaign_id"]),
            task_id=member.task_id,
            ordinal=member.ordinal,
            task_name=member.harbor_name,
            state="claimed",
            contributor_user_id=USER,
            contributor_ref="ref",
            contributor_label="Contributor",
            join_key="stray",
            claimed_at=datetime.now(UTC) - age,
        )
    )
    await session.commit()
    return member.ordinal


async def _community(session, dataset_id: UUID) -> LeaderboardGroup | None:
    """The dataset's Community row, as committed."""
    return await session.scalar(
        sa.select(LeaderboardGroup)
        .where(
            LeaderboardGroup.dataset_id == dataset_id,
            LeaderboardGroup.system_key == COMMUNITY_KEY,
        )
        .execution_options(populate_existing=True)
    )


async def _complete(client, session, fake_catalogs):
    """A two-task campaign with both tasks scored."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    for job in jobs:
        await _land(session, job, reward=1.0)
    assert (await _fresh_campaign(session, started)).status == "complete"
    return started, jobs


async def _held_campaign(
    client, session, dataset_id, run, version: str, *, split: bool
) -> dict:
    """Start a campaign on *version* and land both tasks: split across two setups, or
    blocked on a score the leaderboard cannot count yet."""
    started = await _start(
        client,
        dataset_id,
        {**run, "harness_versions": {"codex": version}},
        key=version,
    )
    first, second = [
        await session.get(JobSubmission, cell.job_id)
        for cell in await _cells(session, started["campaign_id"])
    ]
    await _land(session, first, reward=1.0, version=version)
    if split:
        await _land(session, second, version=version, digest=OTHER_DIGEST)
    else:
        await _land(session, second, reward=1.0, version=version, configured=False)
    return started


async def _hand_back(session, started: dict, ordinal: int = 0, **columns) -> None:
    """Leave one tile as a hand-back wrote it: open, its holder cleared, one return."""
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == UUID(started["campaign_id"]),
            CampaignTask.ordinal == ordinal,
        )
        .values(
            **{
                **campaign_cells.open_cell(datetime.now(UTC)),
                "return_count": 1,
                "last_failure": "not_comparable",
                **columns,
            }
        )
    )
    await session.commit()


async def _purged_carry(session, started: dict, ordinal: int) -> None:
    """Leave one tile as a carry whose run a purge removed: the purge's SET NULL clears
    its trial and job, and the carry's credit stays."""
    campaign_id = UUID(started["campaign_id"])
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == campaign_id,
            CampaignTask.ordinal == ordinal,
        )
        .values(
            **{
                **campaign_cells.open_cell(datetime.now(UTC)),
                "state": "finished",
                "contributor_user_id": USER,
                "contributor_ref": campaign_cells.contributor_ref(campaign_id, USER),
                "contributor_label": campaign_cells.contributor_label(
                    "Outside runner", attributed=True
                ),
                "reward": 0.6,
                "finished_at": datetime.now(UTC),
                "last_failure": None,
            }
        )
    )
    await session.commit()
