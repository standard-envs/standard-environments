"""Criterion freshness and per-candidate snapshot limits preserve prepared reads."""

from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _registered, _seed
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import OWNER, _trial
from test_sync_reads import sync_enabled  # noqa: F401 -- shared replica identity

from ge_api.db.tables import ComparisonSourceVersion, TrialCriterionResult
from ge_api.services import comparison_reads
from ge_api.services.comparison_reads import ComparisonSelection, comparison_document
from ge_api.testing import as_user, drain_score_queue

pytestmark = pytest.mark.usefixtures("sync_enabled")


async def test_criterion_update_invalidates_and_rebuilds_selected_metrics(
    client, session, users
):
    """A value-only criterion regrade advances the source and replaces its evidence."""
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
    key = f"row:{before['page']['items'][0]['configuration_id']}"
    trial_key = str(trial.trial_id)
    old_criteria = before["metrics"][key]["trials"][trial_key]["criterion_results"]
    assert [(item["score"], item["passed"]) for item in old_criteria] == [(0.25, False)]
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
    rebuilt_metrics = row.document["metrics"][key]
    criteria = rebuilt_metrics["trials"][trial_key]["criterion_results"]
    assert criteria == [
        {
            **old_criteria[0],
            "score": 1.0,
            "passed": True,
            "raw": "yes",
            "reasoning": "The answer cites the governing rule.",
        }
    ]
    response = await client.post(
        "/observability/trials",
        headers=as_user(OWNER),
        json={"trial_ids": [trial_key]},
    )
    assert response.status_code == 200, response.text
    assert rebuilt_metrics == response.json()


async def test_oversized_first_candidate_keeps_page_and_later_metrics(
    client, session, users, monkeypatch
):
    """A snapshot 413 skips one selected row while later supported metrics survive."""
    benchmark, task, _group, _job, _first_trial = await _seed(session)
    group = await _launch(session, benchmark, [task], [task])
    await _trial(session, group, task, model="model-b", reward=0.75)
    await drain_score_queue(session)
    selection = ComparisonSelection(
        benchmark_id=benchmark.benchmark_id, candidate_ids=[]
    )
    baseline = await comparison_document(session, PRINCIPAL, selection)
    assert len(baseline["page"]["items"]) == 2
    first, second = baseline["page"]["items"]
    keys = [f"row:{row['configuration_id']}" for row in (first, second)]
    response = await client.post(
        "/observability/trials",
        headers=as_user(OWNER),
        json={"trial_ids": [item["trial_id"] for item in second["evidence"]]},
    )
    assert response.status_code == 200, response.text
    original = comparison_reads.indexed_snapshot
    calls = 0

    async def first_oversized(*args, **kwargs):
        """Refuse the first candidate and use the real reader for the next one."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HTTPException(status_code=413, detail="snapshot limit")
        return await original(*args, **kwargs)

    snapshot = AsyncMock(side_effect=first_oversized)
    monkeypatch.setattr(comparison_reads, "indexed_snapshot", snapshot)
    document = await comparison_document(
        session, PRINCIPAL, selection.model_copy(update={"candidate_ids": keys})
    )
    assert snapshot.await_count == 2
    assert document["page"] == baseline["page"]
    assert document["benchmark"] == baseline["benchmark"]
    assert document["groups"] == baseline["groups"]
    assert document["metrics"] == {keys[1]: response.json()}
