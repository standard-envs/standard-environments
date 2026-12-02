"""The public site's listing and its stored documents hold to their table rules."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from ge_api.db.tables import (
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
    PublicBenchmark,
    PublicBenchmarkPart,
)
from ge_api.public_benchmark_schemas import PublicAnalysis, PublicRunChunk


async def _benchmark(session, owner: str) -> CustomBenchmark:
    """A saved published benchmark for `owner`."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"bench-{uuid4().hex[:8]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        visibility="public",
        published_at=datetime.now(UTC),
        published_by=owner,
    )
    session.add(benchmark)
    await session.flush()
    return benchmark


async def _setup(session, benchmark: CustomBenchmark) -> LeaderboardModelSettings:
    """The benchmark's saved model setup."""
    settings = LeaderboardModelSettings(
        custom_benchmark_id=benchmark.benchmark_id,
        kind="benchmark",
        created_by=benchmark.owner_id,
        definition={"task_ids": [], "task_families": {}},
    )
    session.add(settings)
    await session.flush()
    return settings


async def _listing(session, owner: str) -> PublicBenchmark:
    """A listing of a fresh benchmark, with its setup."""
    benchmark = await _benchmark(session, owner)
    settings = await _setup(session, benchmark)
    listing = PublicBenchmark(
        benchmark_id=benchmark.benchmark_id, settings_id=settings.id, listed_by=owner
    )
    session.add(listing)
    await session.flush()
    return listing


def _part(listing_id: UUID, part: str = "leaderboard") -> PublicBenchmarkPart:
    """An unsaved stored document."""
    return PublicBenchmarkPart(
        listing_id=listing_id, part=part, digest="d", content={"rows": []}
    )


async def _parts(session, listing_id: UUID) -> list[str]:
    """The stored document names under one listing."""
    rows = await session.scalars(
        sa.select(PublicBenchmarkPart.part).where(
            PublicBenchmarkPart.listing_id == listing_id
        )
    )
    return sorted(rows)








async def _stored_page(session, settings_id: UUID, benchmark_id: UUID) -> None:
    """The setup's stored page row, not updating yet."""
    session.add(
        AnalyzeModelStats(
            settings_id=settings_id,
            benchmark_id=benchmark_id,
            trial_ids=[],
            run_group_ids=[],
        )
    )
    await session.flush()


async def _flip(session, settings_id: UUID, updating: bool) -> None:
    """Move the stored page's flag as the score triggers do."""
    await session.execute(
        sa.update(AnalyzeModelStats)
        .where(AnalyzeModelStats.settings_id == settings_id)
        .values(scores_updating=updating)
    )


async def _status(session, listing_id: UUID) -> dict[str, bool]:
    """The stored status document."""
    return await session.scalar(
        sa.select(PublicBenchmarkPart.content)
        .where(
            PublicBenchmarkPart.listing_id == listing_id,
            PublicBenchmarkPart.part == "status",
        )
        .execution_options(populate_existing=True)
    )








def test_a_document_model_refuses_an_unknown_field() -> None:
    """A new field on the app's read cannot reach the page by accident."""
    with pytest.raises(ValidationError, match="job_id"):
        PublicRunChunk(runs=[], job_id="anything")


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ((), "gate"),
        (("terms",), "environment"),
        (("terms", "domain", "a"), "color"),
        (("domains", 0), "thin"),
        (("pairs", 0), "cells"),
        (("pairs", 0, "means", 0), "tasks"),
        (("models", 0), "rank"),
    ],
)
def test_the_analysis_model_is_closed_at_every_level(path, field) -> None:
    """A new field on the app's sector section reaches the page only by being named."""
    document: dict = {
        "terms": {
            "domain": {"a": {"label": "A", "definition": "What A is."}},
            "capability": {"a": {"label": "A skill", "definition": "What it does."}},
        },
        "domains": [{"key": "a", "tasks": 5}],
        "unlabelled": 0,
        "pairs": [
            {
                "domain": "a",
                "capability": "a",
                "tasks": 5,
                "means": [{"mean": 0.5, "scored": 4}, None],
            }
        ],
        "models": [
            {"model": "m", "harness": "h / 1", "reasoning": "high", "unfinished": False}
        ],
    }
    node = document
    for step in path:
        node = node[step]
    node[field] = 1
    with pytest.raises(ValidationError, match=field):
        PublicAnalysis(**document)
