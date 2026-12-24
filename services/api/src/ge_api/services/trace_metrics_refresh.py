"""The worker's start pass over saved trace metrics that went stale."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.score_drain import leave_to_drain
from ge_api.services.trace_metrics import (
    refresh_stale,
    save_trial_metrics,
    trials_missing_metrics,
)
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


async def refresh_stale_metrics(
    sessions: async_sessionmaker[AsyncSession],
    *,
    storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    original_storage: ObjectStorage | None = None,
) -> Counter[str]:
    """The worker's start-up pass: re-read every saved trace that is stale or from an
    older extractor; an unsaved trace is left to cold reads, not retried per start."""

    async def stale(session: AsyncSession) -> list[UUID]:
        """The saved traces this pass re-reads."""
        return await trials_missing_metrics(session, stored_only=True)

    async def save(
        session: AsyncSession, trial_id: UUID, **stores: Any
    ) -> dict[str, Any] | None:
        """Save one stale trace; a read that stores nothing leaves it listed at the
        next start, so it is named here with its run and the tree read."""

        def unsaved(run: UUID, tree: str) -> None:
            """Name the trial whose read stored nothing."""
            logger.info(
                "trace metrics refresh unsaved trial=%s run=%s tree=%s",
                trial_id,
                run,
                tree,
            )

        # 2026-12-23: projecting in each save's commit took 85% of the pass's time, 64 s
        # at the median; the drain projects a family once for all its saved trials.
        leave_to_drain(session)
        return await save_trial_metrics(session, trial_id, unsaved=unsaved, **stores)

    return await refresh_stale(
        sessions,
        label="trace metrics",
        find=stale,
        saver=save,
        storage=storage,
        lane_output_storage=lane_output_storage,
        original_storage=original_storage,
    )
