"""A model setup's page follows its parent benchmark's share and removal, and a
personal dataset setup always has a creator."""

import json
from uuid import uuid4

import pytest
from dataset_reads_api_support import _publication
from sqlalchemy.exc import IntegrityError
from zero_key_support import keyed_pages

from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import BenchmarkLeaderboardPage

OWNER = "dev-contributor"
READER = "dev-reviewer"


def _benchmark(**changes):
    """An empty benchmark with the same required fields as an application write."""
    return CustomBenchmark(
        owner_id=OWNER,
        name=f"sync-model-{uuid4()}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        **changes,
    )


def _settings(**changes):
    """An empty independent setup in the representation saved by the editor."""
    return LeaderboardModelSettings(
        created_by=OWNER,
        definition={"task_ids": [], "task_families": {}},
        **changes,
    )


async def _stored(session, row):
    """A built stored row for the setup that covers nothing, so only its parent's and
    audience's rules decide who may read it."""
    owner_id = row.custom_benchmark_id or row.dataset_id
    # An empty page as `store_model_setup` serializes it, so the fixture is a real row.
    page = BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=50,
        offset=0,
        benchmark_id=owner_id,
        revision=f"sha256:{'0' * 64}",
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    )
    common = {
        "settings_id": row.id,
        "trial_ids": [],
        "run_group_ids": [],
        "page": json.loads(page.model_dump_json()),
        "page_id": uuid4(),
        "task_ids": [],
        "named_run_group_ids": [],
        "page_trial_ids": [],
    }
    stored = (
        AnalyzeModelStats(benchmark_id=row.custom_benchmark_id, **common)
        if row.custom_benchmark_id is not None
        else AnalyzeDatasetModelStats(dataset_id=row.dataset_id, **common)
    )
    session.add(stored)
    await session.flush()
    return stored


async def test_a_setup_page_follows_share_revocation_and_parent_removal(session, users):
    """A revoked share takes the page from its reader, and a removed parent takes it
    from the owner too."""
    benchmark = _benchmark()
    session.add(benchmark)
    await session.flush()
    row = _settings(
        custom_benchmark_id=benchmark.benchmark_id, kind="benchmark", dirty=False
    )
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id, user_id=READER, granted_by=OWNER
    )
    session.add_all([row, grant])
    await session.flush()
    stored = await _stored(session, row)
    board, page = [stored.board_id], {stored.page_id}
    assert await keyed_pages(session, READER, board) == page
    await session.delete(grant)
    await session.flush()
    assert await keyed_pages(session, READER, board) == set()
    assert await keyed_pages(session, OWNER, board) == page
    await session.delete(benchmark)
    await session.flush()
    assert await keyed_pages(session, OWNER, board) == set()


async def test_personal_dataset_setup_cannot_have_no_creator(session, users):
    """The database rejects nullable personal ownership rather than widening access."""
    dataset = await _publication(
        session, name="sync-personal-pool", seed="sp", task_count=0
    )
    with pytest.raises(IntegrityError, match="custom_creator"):
        async with session.begin_nested():
            row = _settings(dataset_id=dataset, kind="custom")
            row.created_by = None
            session.add(row)
            await session.flush()
