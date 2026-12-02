"""Helpers for tests of stored run list rows."""

from __future__ import annotations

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


async def _stored(session) -> tuple[dict[UUID, Any], dict[UUID, list[RunListPart]]]:
    """Every run stored, then each stored row and its parts by run."""
    every = list(await session.scalars(sa.select(JobSubmission.job_id)))
    await stored.store_runs(session, every)
    rows = {row.job_id: row.row for row in await session.scalars(sa.select(RunListRow))}
    parts: dict[UUID, list[RunListPart]] = {}
    for part in await session.scalars(sa.select(RunListPart)):
        parts.setdefault(part.job_id, []).append(part)
    return rows, parts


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
