"""Unit tests for the fake session that answers each statement by what it selects."""

from __future__ import annotations

import operator
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import Reads, passes

from ge_api.db.base import uuid_array
from ge_api.db.tables import Campaign, CampaignTask, CustomBenchmark


@pytest.mark.parametrize("queued", [list, Result])
async def test_a_queued_row_of_the_wrong_entity_fails_however_it_is_queued(
    queued: Callable[[list[Any]], Any],
) -> None:
    """A row holding another table's entity fails the answer's type check, whether the
    test queues it as rows or as a `Result` carrying a rowcount."""
    session = Reads({("Campaign",): [queued([(CampaignTask(),)])]})

    with pytest.raises(AssertionError):
        await session.execute(sa.select(Campaign))


async def test_a_flush_keys_each_new_row_only_as_its_insert_would() -> None:
    """A flush gives an unset UUID key its column default's new id, whatever the table;
    a key with no default stays unset, and a key already set is kept."""
    kept = uuid4()
    campaign, benchmark, named = Campaign(), CustomBenchmark(), CustomBenchmark()
    task = CampaignTask()
    named.benchmark_id = kept
    session = Reads({})
    session.add_all([campaign, benchmark, named, task])

    await session.flush()

    assert isinstance(campaign.campaign_id, UUID)
    assert isinstance(benchmark.benchmark_id, UUID)
    assert named.benchmark_id == kept
    assert task.campaign_id is None
    assert task.task_id is None


async def test_a_scalar_read_takes_its_keyed_answer_before_the_shared_queue() -> None:
    """A `scalar` or `scalars` read gets the answer queued for what it selects, and a
    read with no keyed answer falls back to the base session's queue."""
    task, other = uuid4(), 3
    session = Reads(
        {("status",): ["open"], ("task_id",): [[task]]},
        scalar=["shared"],
        scalars=[[other]],
    )

    assert await session.scalar(sa.select(Campaign.status)) == "open"
    assert await session.scalar(sa.select(Campaign.harness)) == "shared"
    assert list(await session.scalars(sa.select(CampaignTask.task_id))) == [task]
    assert list(await session.scalars(sa.select(CampaignTask.ordinal))) == [other]


async def test_a_keyed_scalar_of_the_wrong_entity_fails() -> None:
    """A keyed `scalar` answer holding another table's entity fails the type check."""
    session = Reads({("Campaign",): [CampaignTask()]})

    with pytest.raises(AssertionError):
        await session.scalar(sa.select(Campaign))


async def test_keyed_scalars_of_the_wrong_entity_fail() -> None:
    """A keyed `scalars` answer cannot hold another table's entity."""
    session = Reads({("Campaign",): [[CampaignTask()]]})

    with pytest.raises(AssertionError):
        await session.scalars(sa.select(Campaign))


async def test_keyed_scalars_accept_matching_entities() -> None:
    """A keyed `scalars` read returns matching entities in their queued order."""
    first, second = Mock(spec=Campaign), Mock(spec=Campaign)
    session = Reads({("Campaign",): [[first, second]]})

    assert list(await session.scalars(sa.select(Campaign))) == [first, second]


def test_passes_reads_an_any_filter_from_its_list_and_the_rest_by_evaluation() -> None:
    """A row passes only when its id is in the bound `ANY` list and every other
    condition holds, a NULL comparison failing as SQL's would."""
    listed, other = uuid4(), uuid4()
    statement = sa.select(Campaign.campaign_id).where(
        Campaign.campaign_id == sa.any_(uuid_array([listed])),
        Campaign.status == "complete",
        Campaign.published_at.is_(None),
    )

    assert passes(Campaign(campaign_id=listed, status="complete"), statement)
    assert not passes(Campaign(campaign_id=other, status="complete"), statement)
    assert not passes(Campaign(campaign_id=listed, status="open"), statement)
    assert not passes(
        Campaign(
            campaign_id=listed,
            status="complete",
            published_at=datetime(2026, 12, 8, tzinfo=UTC),
        ),
        statement,
    )
    assert not passes(
        Campaign(campaign_id=listed, status=None),
        sa.select(Campaign).where(Campaign.status != "open"),
    )


@pytest.mark.parametrize(
    ("compare", "aggregate"),
    [(operator.ne, sa.any_), (operator.eq, sa.all_), (operator.ne, sa.all_)],
    ids=["!= ANY", "= ALL", "!= ALL"],
)
def test_passes_fails_on_any_list_comparison_but_equal_any(
    compare: Callable[[Any, Any], Any], aggregate: Callable[[Any], Any]
) -> None:
    """Only `= ANY(array)` reads as membership of its list: another operator or `ALL`
    fails the test instead of passing rows by membership, listed or not."""
    listed = uuid4()
    statement = sa.select(Campaign).where(
        compare(Campaign.campaign_id, aggregate(uuid_array([listed])))
    )

    for row in (Campaign(campaign_id=listed), Campaign(campaign_id=uuid4())):
        with pytest.raises(AssertionError, match="= ANY"):
            passes(row, statement)
