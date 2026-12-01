"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

# Review finding (split the 1,060-line module) not taken: the owner ruled it a nit on
# 2026-11-15, and 148 test modules on `main` are over 1,000 lines.
from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _benchmark, _group
from custom_benchmark_rounds_api_support import _trial as _graded_trial

from ge_api.db.tables import (
    JobSubmission,
    RunListAsk,
    RunListPart,
    RunListRow,
    Trial,
)
from ge_api.services import run_list_rows as stored
from ge_api.services.run_visibility import viewer_run_keys
from ge_api.services.runs import (
    RunFilters,
    list_runs,
    run_read,
    viewer_owns,
)

#: Tables the calculator reads that ask for nothing, each with the reason; none today.
NO_ASK: dict[str, str] = {}
#: Evidence tables whose guard refuses every update, and the refusals' SQLSTATEs.
IMMUTABLE_TABLES = [
    "human_review_samples",
    "human_review_presentations",
    "human_review_candidates",
    "human_review_decisions",
]
#: Tables whose seeds read child rows a delete cascades away and an insert precedes:
#: their insert names no run, and each child's own insert asks.
CHILD_SEEDED_TABLES = [
    "custom_benchmarks",
    "run_groups",
    "run_group_tasks",
    "run_group_attempt_slots",
]
IMMUTABLE, POINTED_AT = "23514", ("23503", "23001")
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261114_run_list_rows.py"
)
MARK_MIGRATION = MIGRATION.with_name("20261123_stamp_generated_origin.py")
BENCHMARK_MIGRATION = MIGRATION.with_name("20261129_open_benchmark_key.py")


#: Rows written per asked table over 18 days in production (sample of 2026-11-15);
#: every other asked table wrote under 12,000.
PRODUCTION_WRITES = {
    "tasks": 594_774,
    "job_submissions": 479_707,
    "job_outcomes": 268_620,
    "trial_grades": 194_387,
    "dataset_pipeline_definitions": 143_620,
    "canonical_dataset_tasks": 113_280,
    "trials": 37_181,
    "trial_rewards": 25_051,
    "job_env": 20_484,
    "jobs": 12_941,
}


async def _stored(session) -> tuple[dict[UUID, Any], dict[UUID, list[RunListPart]]]:
    """Every run stored, then each stored row and its parts by run."""
    every = list(await session.scalars(sa.select(JobSubmission.job_id)))
    await stored.store_runs(session, every)
    rows = {row.job_id: row.row for row in await session.scalars(sa.select(RunListRow))}
    parts: dict[UUID, list[RunListPart]] = {}
    for part in await session.scalars(sa.select(RunListPart)):
        parts.setdefault(part.job_id, []).append(part)
    return rows, parts


async def _both_reads(session, principal, job_id: UUID) -> tuple[dict, dict]:
    """*job_id* as REST reads it for *principal*, and as its stored row and the parts
    that principal's keys unlock assemble."""
    listed, _total = await list_runs(
        session,
        principal,
        RunFilters(include_purged=principal is not None),
        limit=500,
        offset=0,
    )
    row = next(row for row in listed if row.job.job_id == job_id)
    rows, parts = await _stored(session)
    keys = set(await viewer_run_keys(session, principal))
    held = parts.get(job_id, [])
    bodies = [p.body for p in held if p.part != "owner_part" and p.key in keys]
    if viewer_owns(row.job, principal):
        bodies += [p.body for p in held if p.part == "owner_part"]
    expected = run_read(row, principal).model_dump(mode="json")
    assembled = stored.assemble_run(rows[job_id], bodies)
    # The one per-viewer field never stored; the reader computes it per request.
    assembled["can_retry_agent"] = expected["can_retry_agent"]
    return expected, assembled


async def _runs(session, count: int) -> list[tuple[JobSubmission, Trial]]:
    """*count* listed runs of one task, each with a graded trial."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    runs = [await _graded_trial(session, group, tasks[0]) for _ in range(count)]
    await session.flush()
    return runs


async def _asked(session) -> set[UUID]:
    """The runs asked for since the last clear, then clear them."""
    asked = set(await session.scalars(sa.select(RunListAsk.job_id)))
    await session.execute(sa.delete(RunListAsk))
    return asked
