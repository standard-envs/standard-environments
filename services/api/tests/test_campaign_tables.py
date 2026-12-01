"""The campaign tables: what the schema itself makes impossible."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _publication
from sqlalchemy.exc import IntegrityError

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetPublication,
    Dataset,
)

USER = "dev-contributor"


def _campaign(dataset_id: UUID, *, status: str = "open", **fields) -> Campaign:
    """A campaign on one benchmark, on a fixed setup unless `fields` says otherwise."""
    setup = {
        "harness": "codex",
        "harness_version": "0.155.0",
        "provider": "openai",
        "model": "gpt-5.4-mini",
    }
    return Campaign(
        dataset_id=dataset_id,
        started_by=USER,
        status=status,
        setup={},
        task_total=3,
        **{**setup, **fields},
    )


def _cell(campaign_id: UUID, task_id: UUID, *, ordinal: int = 0) -> CampaignTask:
    """One contributor's claim on a task, not yet bound to a run group."""
    return CampaignTask(
        campaign_id=campaign_id,
        task_id=task_id,
        ordinal=ordinal,
        task_name="org/task",
        state="claimed",
        contributor_user_id=USER,
        contributor_ref="c1",
        contributor_label="Contributor",
    )


@pytest.mark.parametrize("second", ["starting", "filling"])
async def test_one_open_campaign_per_benchmark_and_setup(
    session, users, second
) -> None:
    """A second live campaign of one setup is impossible, however it got there."""
    dataset_id = await _publication(session, name="pool", seed="a", task_count=3)
    session.add(_campaign(dataset_id))
    await session.flush()

    session.add(_campaign(dataset_id, status=second))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_a_finished_campaign_does_not_block_a_new_one(session, users) -> None:
    """Complete and ended campaigns leave the setup free to start again."""
    dataset_id = await _publication(session, name="pool", seed="a", task_count=3)
    session.add_all(
        [
            _campaign(dataset_id, status="complete"),
            _campaign(dataset_id, status="ended"),
            _campaign(dataset_id),
        ]
    )

    await session.flush()


async def test_another_setup_can_run_beside_an_open_campaign(session, users) -> None:
    """The lock is per setup: another version or model on the benchmark is free."""
    dataset_id = await _publication(session, name="pool", seed="a", task_count=3)
    session.add_all(
        [
            _campaign(dataset_id),
            _campaign(dataset_id, harness_version="0.156.1"),
            _campaign(dataset_id, model="gpt-5.5"),
        ]
    )

    await session.flush()


async def test_a_task_has_one_row_per_campaign(session, users) -> None:
    """A double claim cannot be written: the key is the campaign and the task."""
    dataset_id = await _publication(session, name="pool", seed="a", task_count=3)
    campaign = _campaign(dataset_id)
    session.add(campaign)
    await session.flush()
    task_id = uuid4()
    session.add(_cell(campaign.campaign_id, task_id))
    await session.flush()
    session.expunge_all()

    session.add(_cell(campaign.campaign_id, task_id, ordinal=1))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_an_open_cell_belongs_to_nobody(session, users) -> None:
    """A returned task has no contributor left on it, so nothing shows it as taken."""
    dataset_id = await _publication(session, name="pool", seed="a", task_count=3)
    campaign = _campaign(dataset_id)
    session.add(campaign)
    await session.flush()
    cell = _cell(campaign.campaign_id, uuid4())
    cell.state = "open"
    session.add(cell)

    with pytest.raises(IntegrityError):
        await session.flush()


async def test_deleting_a_publication_removes_its_campaigns(session, users) -> None:
    """A benchmark takes its campaigns and their task rows with it."""
    dataset_id = await _publication(session, name="pool", seed="a", task_count=3)
    campaign = _campaign(dataset_id)
    session.add(campaign)
    await session.flush()
    session.add(_cell(campaign.campaign_id, uuid4()))
    await session.flush()
    session.expunge_all()

    await session.execute(
        sa.delete(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.dataset_id == dataset_id
        )
    )
    await session.execute(sa.delete(Dataset).where(Dataset.dataset_id == dataset_id))

    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(CampaignTask)) == 0
    )
