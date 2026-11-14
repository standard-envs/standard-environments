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


async def test_deleting_a_listing_removes_its_parts(session, users) -> None:
    """Unlisting needs one delete: the documents leave with the row."""
    listing = await _listing(session, users["contributor"])
    session.add(_part(listing.listing_id))
    await session.flush()
    listing_id = listing.listing_id
    await session.execute(
        sa.delete(PublicBenchmark).where(PublicBenchmark.listing_id == listing_id)
    )
    assert await _parts(session, listing_id) == []


async def test_any_number_of_benchmarks_can_be_listed(session, users) -> None:
    """Each listing keeps its own documents, so the list can hold any number."""
    first = await _listing(session, users["contributor"])
    second = await _listing(session, users["contributor"])
    session.add_all([_part(first.listing_id), _part(second.listing_id)])
    await session.flush()
    assert await _parts(session, first.listing_id) == ["leaderboard"]
    assert await _parts(session, second.listing_id) == ["leaderboard"]


async def test_deleting_the_benchmark_removes_its_listing_and_parts(
    session, users
) -> None:
    """A deleted benchmark leaves nothing on the public site."""
    listing = await _listing(session, users["contributor"])
    session.add(_part(listing.listing_id))
    await session.flush()
    listing_id, benchmark_id = listing.listing_id, listing.benchmark_id
    await session.execute(
        sa.delete(CustomBenchmark).where(CustomBenchmark.benchmark_id == benchmark_id)
    )
    assert await _parts(session, listing_id) == []
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(PublicBenchmark)
            .where(PublicBenchmark.listing_id == listing_id)
        )
        == 0
    )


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


async def test_the_listed_setups_flag_writes_the_status_part(session, users) -> None:
    """A flip reaches the public document with nobody reading the stored page."""
    listing = await _listing(session, users["contributor"])
    session.add(
        PublicBenchmarkPart(
            listing_id=listing.listing_id,
            part="status",
            digest="flag",
            content={"updating": False},
        )
    )
    # Before the page row, whose insert trigger writes this part, so flush order holds.
    await session.flush()
    await _stored_page(session, listing.settings_id, listing.benchmark_id)
    await _flip(session, listing.settings_id, True)
    flags = {"updating": True, "stale": False}
    assert await _status(session, listing.listing_id) == flags
    await _flip(session, listing.settings_id, False)
    flags = {"updating": False, "stale": False}
    assert await _status(session, listing.listing_id) == flags


async def test_a_failed_projection_marks_the_status_part_stale(session, users) -> None:
    """Codex, PR 1529: a failed score update reaches the public document, as the app's
    stale warning does, with nobody reading the stored page."""
    listing = await _listing(session, users["contributor"])
    await _stored_page(session, listing.settings_id, listing.benchmark_id)
    await session.execute(
        sa.update(AnalyzeModelStats)
        .where(AnalyzeModelStats.settings_id == listing.settings_id)
        .values(scores_stale=True)
    )
    stale = {"updating": False, "stale": True}
    assert await _status(session, listing.listing_id) == stale


async def test_another_setups_flag_writes_nothing(session, users) -> None:
    """Only the listed setup's page moves the public document."""
    listing = await _listing(session, users["contributor"])
    session.add(
        PublicBenchmarkPart(
            listing_id=listing.listing_id,
            part="status",
            digest="flag",
            content={"updating": False},
        )
    )
    other = await _benchmark(session, users["contributor"])
    settings = await _setup(session, other)
    await _stored_page(session, settings.id, other.benchmark_id)
    await _flip(session, settings.id, True)
    assert await _status(session, listing.listing_id) == {"updating": False}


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
