"""Bounded raw-input accounting and executor lifetime for admitted review cohorts."""

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import PurePosixPath
from threading import Lock

from ge_api.services.human_review_contract import MAX_COHORT_BYTES as MAX_COHORT_BYTES
from ge_api.services.human_review_contract import (
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    ReviewArtifactError,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, _Entry, _open_entry


class PreparationBudget:
    """Account for raw input bytes across an admitted cohort, including failures."""

    def __init__(self) -> None:
        """Share a synchronized ledger with every executor thread in the cohort."""
        self.remaining = MAX_COHORT_BYTES
        self.lock = Lock()

    def consume(self, size: int) -> None:
        """Reserve declared bytes before issuing a content read."""
        with self.lock:
            if size > self.remaining:
                raise ReviewArtifactError(
                    "cohort_resource_limit", "Review cohort exceeds 128 MiB input limit"
                )
            self.remaining -= size


preparation_budget: ContextVar[PreparationBudget | None] = ContextVar(
    "human_review_preparation_budget", default=None
)


async def complete_owned_work[T](task: asyncio.Task[T]) -> T:
    """Drain owned work before cancellation can release its retained resources."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            task.exception()
        raise


async def prepare_in_thread[T](prepare: Callable[[], T]) -> T:
    """Drain executor work before propagating request cancellation to its owner."""
    return await complete_owned_work(asyncio.create_task(asyncio.to_thread(prepare)))


def require_review_members(
    resolved: ResolvedTrialArtifacts,
    root: PurePosixPath,
    names: tuple[PurePosixPath, ...],
    *,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> None:
    """Check required entry metadata before reading any bulk content."""
    total = 0
    for name in names:
        path = root / name
        opened = _open_entry(
            _Entry(
                "review-evidence",
                "output-file",
                resolved.trial_dir,
                tuple(path.parts[:-1]),
                path.name,
                resolved.tree,
            )
        )
        if opened is None:
            raise ReviewArtifactError(
                "missing_artifacts", "Required review evidence is unavailable"
            )
        with opened:
            if opened.size > max_file_bytes:
                raise ReviewArtifactError(
                    "resource_limit", "Review file exceeds 16 MiB limit"
                )
            total += opened.size
    if total > max_total_bytes:
        raise ReviewArtifactError(
            "resource_limit", "Review exceeds 64 MiB evidence limit"
        )
