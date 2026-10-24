"""Saved selection and payload budgets apply before comparison work is retained."""

import builtins
import importlib
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document as saved_group
from leaderboard_groups_support import seed_comparison_evidence
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _seed
from test_custom_benchmark_rounds_api import OWNER
from test_sync_reads import sync_enabled  # noqa: F401 -- replica identity fixture

from ge_api.db.tables import ComparisonRead, ComparisonSourceVersion, TrialReward
from ge_api.services import comparison_reads, sync_reads
from ge_api.services.comparison_reads import ComparisonSelection, comparison_document
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import as_user, drain_score_queue


async def test_default_saved_group_matches_explicit_page(client, session, users):
    """The first saved group supplies default rankings."""
    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    route = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard"
    settings = (await client.get(f"{route}/groups", headers=as_user(OWNER))).json()
    first = saved_group(settings)
    response = await client.put(
        f"{route}/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [first, *settings["groups"]]},
    )
    assert response.status_code == 200, response.text
    selection = ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    default = await comparison_document(session, PRINCIPAL, selection)
    explicit = await comparison_document(
        session,
        PRINCIPAL,
        selection.model_copy(update={"group_id": UUID(first["group_id"])}),
    )
    assert default == explicit
    assert len(default["page"]["items"]) == 2
    legacy_id = settings["groups"][0]["group_id"]
    legacy = await comparison_document(
        session, PRINCIPAL, selection.model_copy(update={"group_id": UUID(legacy_id)})
    )
    rest = await client.get(
        route, headers=as_user(OWNER), params={"group_id": legacy_id}
    )
    assert rest.status_code == 200, rest.text
    assert legacy["page"] == rest.json()
    assert legacy["page"] != default["page"]


def test_sync_contract_does_not_import_comparison_preparation(monkeypatch):
    """Authorization parses camel-case selections without loading the worker."""
    original = builtins.__import__

    def refuse_feature(name, *args, **kwargs):
        """Reject application dependencies while importing the authorization DTO."""
        if name == "ge_api.services.comparison_reads":
            raise AssertionError("authorization imported comparison preparation")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse_feature)
    importlib.reload(sync_reads)
    request = sync_reads.SyncAuthorizationRequest.model_validate(
        {
            "comparisons": [
                {
                    "benchmarkId": "00000000-0000-0000-0000-000000000001",
                    "partitionId": "é",
                    "offset": 50,
                }
            ]
        }
    )
    selection = request.comparisons[0]
    assert (
        selection.request_key()
        == '["00000000-0000-0000-0000-000000000001",null,"é",null,50,null]'
    )


@pytest.mark.usefixtures("sync_enabled")
async def test_published_pages_share_captured_source_version(session, users):
    """Every viewport identifies the same source until an evidence write changes it."""
    benchmark, _task, _group, _job, trial = await _seed(session)
    selections = [
        ComparisonSelection(benchmark_id=benchmark.benchmark_id),
        ComparisonSelection(benchmark_id=benchmark.benchmark_id, offset=50),
        ComparisonSelection(benchmark_id=benchmark.benchmark_id, offset=100),
    ]
    await comparison_reads.register_comparisons(
        session, PRINCIPAL, selections, await authorization_epoch(session)
    )
    source = await session.get(ComparisonSourceVersion, benchmark.benchmark_id)
    previous_version = source.version
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    for _ in selections:
        assert await comparison_reads.prepare_comparison_once(
            factory, AsyncMock(return_value=PRINCIPAL)
        )
    rows = list(await session.scalars(sa.select(ComparisonRead)))
    for row in rows:
        await session.refresh(row)
        assert row.state == "ready"
        assert row.document["source_version"] == previous_version
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.75)
    )
    await drain_score_queue(session)
    await session.refresh(source)
    assert source.version > previous_version
    await session.execute(sa.update(ComparisonRead).values(available_at=sa.func.now()))
    assert await comparison_reads.prepare_comparison_once(
        factory, AsyncMock(return_value=PRINCIPAL)
    )
    for row in rows:
        await session.refresh(row)
    assert sum(row.document["source_version"] == source.version for row in rows) == 1
