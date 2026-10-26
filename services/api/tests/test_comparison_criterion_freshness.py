"""A criterion regrade keeps a prepared read until its rebuild replaces it."""

from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _registered, _seed
from test_sync_reads import sync_enabled  # noqa: F401 -- shared replica identity

from ge_api.db.tables import ComparisonSourceVersion, TrialCriterionResult
from ge_api.services import comparison_reads
from ge_api.testing import drain_score_queue

pytestmark = pytest.mark.usefixtures("sync_enabled")


async def test_criterion_update_invalidates_and_rebuilds_the_comparison(session, users):
    """A value-only criterion regrade advances the source, keeps the published page
    until the rebuild, then republishes it under the new source version."""
    benchmark, _task, _group, _job, trial = await _seed(session)
    session.add(
        TrialCriterionResult(
            trial_id=trial.trial_id,
            dimension="reward",
            criterion_id="grounded",
            criterion_name="Grounded answer",
            score=0.25,
            weight=1.0,
            passed=False,
            raw="no",
            reasoning="The answer omits the governing rule.",
            description="State the governing rule.",
            status="scored",
            error=None,
            attempts=1,
            kind="agent",
            judge_agent="codex",
            judge_model="gpt-5.6-terra",
        )
    )
    await session.flush()
    await drain_score_queue(session)
    _selection, row = await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    resolver = AsyncMock(return_value=PRINCIPAL)
    assert await comparison_reads.prepare_comparison_once(factory, resolver)
    await session.refresh(row)
    assert row.state == "ready" and row.published_generation == row.generation
    before = row.document
    source = await session.get(ComparisonSourceVersion, benchmark.benchmark_id)
    previous_version, previous_generation = source.version, row.generation

    await session.execute(
        sa.update(TrialCriterionResult)
        .where(
            TrialCriterionResult.trial_id == trial.trial_id,
            TrialCriterionResult.dimension == "reward",
            TrialCriterionResult.criterion_id == "grounded",
        )
        .values(
            score=1.0,
            passed=True,
            raw="yes",
            reasoning="The answer cites the governing rule.",
        )
    )
    await session.refresh(source)
    await session.refresh(row)
    assert source.version == previous_version + 1
    assert row.generation == previous_generation + 1
    assert row.published_generation == previous_generation
    assert row.document == before

    await drain_score_queue(session)
    await session.refresh(source)
    assert await comparison_reads.prepare_comparison_once(factory, resolver)
    await session.refresh(row)
    assert row.state == "ready" and row.published_generation == row.generation
    assert row.source_version == row.document["source_version"] == source.version
    assert row.document["page"] == before["page"]
