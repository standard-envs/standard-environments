"""Storing a trial's keys: an empty batch reads nothing, and unlisted jobs are named."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import trial_keys as keys


class _Rule:
    """Stands in for the key rule and records the jobs it was asked about."""

    def __init__(self) -> None:
        """Start with no question asked."""
        self.asked: list[tuple[object, set[UUID]]] = []

    def __call__(self, job_ids: Any = None, unlisted: Any = ()) -> sa.Select[Any]:
        """Note the question and answer with one valid (trial, key) row."""
        self.asked.append((job_ids, set(unlisted)))
        return sa.select(
            sa.literal(uuid4()).label("trial_id"), sa.literal("user:u").label("key")
        )


@pytest.fixture
def rule(monkeypatch: pytest.MonkeyPatch) -> _Rule:
    """The key rule replaced by a recorder."""
    recorder = _Rule()
    monkeypatch.setattr(keys, "trial_keys", recorder)
    return recorder


# The delete and insert statements are not asserted: they are SQL, and no test here
# uses a database, so these tests pin which jobs the key rule is asked about.
def _session(*reads: list[UUID]) -> AsyncSession:
    """A session whose successive `scalars` reads answer *reads*, then fail."""
    return cast(
        AsyncSession, SimpleNamespace(scalars=AsyncMock(side_effect=list(reads)))
    )


async def test_an_empty_batch_stores_nothing_and_reads_nothing(rule: _Rule) -> None:
    """No jobs asked: no read is made and no trial's keys are said to have changed."""
    session = _session()
    assert await keys.store_trial_keys(session, []) == set()
    assert rule.asked == []


async def test_jobs_with_no_stored_run_row_are_named_unlisted(rule: _Rule) -> None:
    """The rule is asked for the jobs the run list holds no row for, and only those."""
    listed, unlisted_a, unlisted_b = uuid4(), uuid4(), uuid4()
    moved = uuid4()
    session = _session([listed], [moved])
    changed = await keys.store_trial_keys(session, [listed, unlisted_a, unlisted_b])
    assert rule.asked == [([listed, unlisted_a, unlisted_b], {unlisted_a, unlisted_b})]
    assert changed == {moved}


async def test_every_trial_is_keyed_without_asking_which_jobs_the_run_list_holds(
    rule: _Rule,
) -> None:
    """With no job named the rule covers every job, so no run-list read precedes it."""
    moved = uuid4()
    session = _session([moved])
    assert await keys.store_trial_keys(session) == {moved}
    assert rule.asked == [(None, set())]
