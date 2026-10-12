"""The suite's database session behaves as production's: no flush before a query."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import CustomBenchmark
from ge_api.testing import as_user

OWNER = "dev-contributor"
BODY = {
    "name": "Session check",
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


async def test_an_edit_is_not_what_a_query_reads_until_it_is_flushed(
    client, session, users
) -> None:
    """Production's sessions do not autoflush, so a route that reads back its own
    unflushed write gets the old row; the suite's session shows the same."""
    created = await client.post("/custom-benchmarks", json=BODY, headers=as_user(OWNER))
    benchmark = await session.get(CustomBenchmark, UUID(created.json()["benchmark_id"]))
    assert benchmark is not None
    stored = sa.select(CustomBenchmark.name).where(
        CustomBenchmark.benchmark_id == benchmark.benchmark_id
    )

    benchmark.name = "Renamed"
    before = await session.scalar(stored)
    await session.flush()

    assert before == "Session check"
    assert await session.scalar(stored) == "Renamed"


async def test_a_request_starts_on_what_the_test_has_written(
    client, session, users
) -> None:
    """A request begins on a fresh session in production, with earlier work
    committed, so the suite writes a test's pending edits before the route runs."""
    created = await client.post("/custom-benchmarks", json=BODY, headers=as_user(OWNER))
    benchmark = await session.get(CustomBenchmark, UUID(created.json()["benchmark_id"]))
    assert benchmark is not None

    benchmark.archived_at = datetime.now(UTC)
    listed = await client.get("/custom-benchmarks", headers=as_user(OWNER))

    assert listed.json()["items"] == []
