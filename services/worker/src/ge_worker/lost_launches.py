"""Finds the execution a launch started after its response, and so its handle, was lost
(STA-456), from the open compute usage attempt the launch recorded first."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose

logger = logging.getLogger(__name__)


class _Launches(Protocol):
    """The part of `LaneJobs` that finds a launch whose response was lost."""

    async def launched(self, attempt_key: str, since: datetime) -> str | None:
        """The execution launched under *attempt_key*; *since* is the attempt's start,
        which no lane filters by (STA-505)."""
        ...


async def launched_execution(
    sessions: async_sessionmaker[AsyncSession],
    jobs: _Launches,
    *,
    subject_kind: str,
    subject_id: str,
    attempt_key: str | None = None,
) -> str:
    """The execution the lane finds for the subject's open attempts, newest first; ""
    when none is found or the lookup fails (STA-456: a finish that lost its handle)."""
    query = (
        sa.select(ComputeUsageAttempt)
        .where(
            ComputeUsageAttempt.subject_kind == subject_kind,
            ComputeUsageAttempt.subject_id == subject_id,
            ~sa.exists().where(
                ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id
            ),
        )
        .order_by(ComputeUsageAttempt.started_at.desc())
    )
    if attempt_key is not None:
        query = query.where(ComputeUsageAttempt.attempt_key == attempt_key)
    try:
        async with sessions() as session:
            attempts = (await session.scalars(query)).all()
        for attempt in attempts:
            # Review (PR 3581): the attempt's recorded region is not passed. Both lanes'
            # `get` and `cancel` refuse an execution outside this deployment's region
            # (`_execution`, `owns`), so a name found in a former region could not be
            # stopped either; a region move strands that lane's executions as before.
            try:
                if name := await jobs.launched(attempt.attempt_key, attempt.started_at):
                    return name
            except Exception:  # noqa: BLE001 -- one lane's refusal leaves the rest to ask
                logger.warning(
                    "lost-launch lookup failed for %s %s (attempt %s)",
                    subject_kind,
                    subject_id,
                    attempt.attempt_key,
                    exc_info=True,
                )
    # Review (PR 3581): a failed lookup is not retried. Raising would hold every finish,
    # and its secret, behind a lane that refuses the listing; answering "" runs finish
    # exactly as it ran before STA-456.
    except Exception:  # noqa: BLE001 -- a failed lookup leaves finish as it was before
        logger.warning(
            "lost-launch lookup failed for %s %s",
            subject_kind,
            subject_id,
            exc_info=True,
        )
    return ""


__all__ = ["launched_execution"]
