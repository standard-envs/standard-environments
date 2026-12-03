"""Unit tests for the fake session that answers each statement by what it selects."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import Reads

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
