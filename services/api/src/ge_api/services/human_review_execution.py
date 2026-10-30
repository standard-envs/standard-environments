"""Bounded raw-input accounting and executor lifetime for admitted review cohorts."""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import PurePosixPath
from threading import Lock

from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, _Entry, _open_entry

MAX_COHORT_BYTES = 128 * 1024 * 1024


def _resource_limit(code: str, message: str) -> ValueError:
    """Import the public artifact refusal only when the cohort exhausts its budget."""
    from ge_api.services.human_review_artifacts import ReviewArtifactError

    return ReviewArtifactError(code, message)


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
                raise _resource_limit(
                    "cohort_resource_limit", "Review cohort exceeds 128 MiB input limit"
                )
            self.remaining -= size


preparation_budget: ContextVar[PreparationBudget | None] = ContextVar(
    "human_review_preparation_budget", default=None
)


async def prepare_in_thread[T](
    prepare: Callable[[], T], close: Callable[[], Awaitable[None]]
) -> T:
    """Drain executor work before closing retained storage after cancellation."""
    task = asyncio.create_task(asyncio.to_thread(prepare))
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
    finally:
        await close()


def require_review_members(
    resolved: ResolvedTrialArtifacts,
    root: PurePosixPath,
    names: tuple[PurePosixPath, ...],
) -> None:
    """Check required entry metadata before reading any bulk content."""
    from ge_api.services.human_review_artifacts import (
        MAX_FILE_BYTES,
        MAX_TOTAL_BYTES,
        ReviewArtifactError,
    )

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
            if opened.size > MAX_FILE_BYTES:
                raise ReviewArtifactError(
                    "resource_limit", "Review file exceeds 16 MiB limit"
                )
            total += opened.size
    if total > MAX_TOTAL_BYTES:
        raise ReviewArtifactError(
            "resource_limit", "Review exceeds 64 MiB evidence limit"
        )
