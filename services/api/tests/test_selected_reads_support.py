"""Unit tests for the fake session that answers each statement by what it selects."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import Reads

from ge_api.db.tables import Campaign, CampaignTask


@pytest.mark.parametrize("queued", [list, Result])
async def test_a_queued_row_of_the_wrong_entity_fails_however_it_is_queued(
    queued: Callable[[list[Any]], Any],
) -> None:
    """A row holding another table's entity fails the answer's type check, whether the
    test queues it as rows or as a `Result` carrying a rowcount."""
    session = Reads({("Campaign",): [queued([(CampaignTask(),)])]})

    with pytest.raises(AssertionError):
        await session.execute(sa.select(Campaign))
