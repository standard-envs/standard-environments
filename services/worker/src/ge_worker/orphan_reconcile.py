"""Release orphaned Temporal workflow rows whose runs no longer exist."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import JobSubmission
from ge_api.services.gateway_cleanup import start_gateway_cleanup
from ge_api.services.gateway_cleanup_gate import has_pending_gateway_cleanup
from ge_api.services.run_group_retries import automatic_retry_due
from ge_core.ports.runner import RunStatus

if TYPE_CHECKING:
    from ge_worker.service import JobService

logger = logging.getLogger(__name__)

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


async def release_orphan(
    service: JobService,
    workflow_running: Callable[[UUID], Awaitable[bool]],
    row: tuple[UUID, str | None],
) -> bool:
    """Release a row only if its observed workflow is no longer running."""
    job_id, run_id = row
    if await workflow_running(job_id):
        return False
    if not await service.release_orphaned_job(job_id, run_id):
        return False
    logger.warning("job %s had no running workflow; released", job_id)
    return True


async def reconcile_orphans(
    service: JobService,
    release_row: Callable[[tuple[UUID, str | None]], Awaitable[bool]],
    *,
    fan_out: Callable[
        [
            Sequence[sa.Row[tuple[UUID, str | None, RunStatus]]],
            Callable[..., Awaitable[bool]],
        ],
        Awaitable[int],
    ],
    page_limit: int,
) -> int:
    """Release this deployment's rows whose workflow is gone, a page at a time;
    another deployment's workflows live on a server this one cannot see."""
    released = terminal_seen = terminal_released = 0
    after: UUID | None = None
    # A dead process may have lost its cleanup ask; ask again when a row still waits.
    # Review (STA-766, a release this tick should ask too) shown invalid: releasing an
    # orphan only clears workflow_run_id, so it frees no key the gate's read missed.
    if await _cleanup_pending(service):
        start_gateway_cleanup()

    async def release(row: sa.Row[tuple[UUID, str | None, RunStatus]]) -> bool:
        """Count terminal retry rows separately from other orphan releases."""
        nonlocal terminal_released
        job_id, run_id, status = row
        found = await release_row((job_id, run_id))
        if found and status is RunStatus.FAILED:
            terminal_released += 1
        return found

    # Review finding ("no per-pass work bound") shown invalid: Code rule 12 forbids
    # un-incidented per-pass caps; keyset limit(_PASS_LIMIT) chunks deployment-owned
    # rows like wake_due without leaving backlog past page 1 stuck permanently.
    while True:
        async with service.sessionmaker() as session:
            owned = (
                await session.execute(
                    sa.select(
                        JobSubmission.job_id,
                        JobSubmission.workflow_run_id,
                        JobSubmission.status,
                    )
                    .where(
                        JobSubmission.deployment == service.deployment,
                        JobSubmission.orchestration == "temporal",
                        JobSubmission.workflow_run_id.is_not(None),
                        sa.or_(
                            JobSubmission.status.in_(_ACTIVE), automatic_retry_due()
                        ),
                        *(() if after is None else (JobSubmission.job_id > after,)),
                    )
                    .order_by(JobSubmission.job_id)
                    .limit(page_limit)
                )
            ).all()
        if not owned:
            break
        terminal_seen += sum(row.status is RunStatus.FAILED for row in owned)
        released += await fan_out(owned, release)
        if len(owned) < page_limit:
            break
        after = owned[-1][0]
    if released or terminal_seen:
        logger.info(
            "orphan reconcile complete deployment=%s released=%s "
            "terminal_retry_seen=%s terminal_retry_released=%s",
            service.deployment,
            released,
            terminal_seen,
            terminal_released,
        )
    return released


async def _cleanup_pending(service: JobService) -> bool:
    """Whether a cleanup pass would find a row; a failed read still asks."""
    lifecycle = service._services.gateway_route_lifecycle
    try:
        async with service.sessionmaker() as session:
            return await has_pending_gateway_cleanup(
                session,
                service.deployment,
                None if lifecycle is None else lifecycle.gateway_id,
            )
    except Exception as exc:  # noqa: BLE001 -- a missed ask strands the row
        logger.warning("gateway cleanup gate failed: %s", type(exc).__name__)
        return True


__all__ = ["reconcile_orphans", "release_orphan"]
